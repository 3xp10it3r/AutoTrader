"""Event-driven KiteTicker WebSocket adapter and intraday OHLCV candle aggregator.

Features:
- Thread-safe live tick cache (LTP, top-of-book bid/ask, OI, volume, high/low).
- Real intraday OHLCV + cumulative VWAP candle builder (`IntradayCandleAggregator`) so live
  strategies receive genuine OHLC candles instead of flat point snapshots.
- Optional `kiteconnect.KiteTicker` backend with exponential reconnect and order postbacks;
  degrades cleanly to REST polling when `kiteconnect` is unavailable or socket drops.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from autotrader.models import UnderlyingBar

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class TickSnapshot:
    instrument_token: int
    last_price: float
    bid: float
    ask: float
    oi: int
    volume: int
    high: float
    low: float
    timestamp: datetime


class IntradayCandleAggregator:
    """Aggregates real-time price/volume ticks into true OHLCV + cumulative VWAP bars."""

    def __init__(self, bar_minutes: int = 5) -> None:
        self.bar_minutes = max(1, int(bar_minutes))
        self._bucket_start: datetime | None = None
        self._open: float = 0.0
        self._high: float = 0.0
        self._low: float = 0.0
        self._close: float = 0.0
        self._bar_vol: float = 0.0
        self._cum_pv: float = 0.0
        self._cum_vol: float = 0.0
        self._day_str: str = ""

    def reset(self) -> None:
        self._bucket_start = None
        self._cum_pv = 0.0
        self._cum_vol = 0.0
        self._day_str = ""

    def update(self, price: float, volume: float, ts: datetime, vix: float = 0.14) -> UnderlyingBar:
        """Ingest a tick and return the current (running) true OHLCV + VWAP UnderlyingBar."""
        dt = ts.astimezone(IST) if ts.tzinfo else ts.replace(tzinfo=IST)
        day_s = dt.date().isoformat()
        if day_s != self._day_str:
            self._day_str = day_s
            self._cum_pv = 0.0
            self._cum_vol = 0.0
            self._bucket_start = None

        bucket_min = (dt.minute // self.bar_minutes) * self.bar_minutes
        bucket_ts = dt.replace(minute=bucket_min, second=0, microsecond=0)

        vol_inc = max(1.0, float(volume))
        self._cum_pv += price * vol_inc
        self._cum_vol += vol_inc

        if self._bucket_start != bucket_ts:
            self._bucket_start = bucket_ts
            self._open = price
            self._high = price
            self._low = price
            self._close = price
            self._bar_vol = vol_inc
        else:
            self._high = max(self._high, price)
            self._low = min(self._low, price)
            self._close = price
            self._bar_vol += vol_inc

        vwap = round(self._cum_pv / max(1.0, self._cum_vol), 2)
        return UnderlyingBar(
            timestamp=dt,
            open=round(self._open, 2),
            high=round(self._high, 2),
            low=round(self._low, 2),
            close=round(self._close, 2),
            volume=self._bar_vol,
            vwap=vwap,
            iv=vix,
        )


class KiteTickerStream:
    """Thread-safe wrapper around Zerodha KiteTicker WebSocket with graceful REST fallback."""

    def __init__(
        self,
        api_key: str,
        access_token: str,
        on_order_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.api_key = api_key
        self.access_token = access_token
        self._on_order_update = on_order_update
        self._lock = threading.Lock()
        self._ticks: dict[int, TickSnapshot] = {}
        self._subscribed: set[int] = set()
        self._connected = False
        self._kws: Any = None

    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    def latest_tick(self, instrument_token: int) -> TickSnapshot | None:
        with self._lock:
            return self._ticks.get(int(instrument_token))

    def all_ticks(self) -> dict[int, TickSnapshot]:
        with self._lock:
            return dict(self._ticks)

    def ingest_ticks(self, raw_ticks: list[dict[str, Any]], now: datetime | None = None) -> None:
        """Process a batch of raw KiteTicker full-mode tick dicts (usable in live & unit tests)."""
        ts = now or datetime.now(IST)
        with self._lock:
            for t in raw_ticks:
                token = int(t.get("instrument_token", 0) or 0)
                if token <= 0:
                    continue
                ltp = float(t.get("last_price", 0.0) or 0.0)
                depth = t.get("depth") or {}
                buys = depth.get("buy") or []
                sells = depth.get("sell") or []
                bid = float(buys[0].get("price", 0.0)) if buys else ltp
                ask = float(sells[0].get("price", 0.0)) if sells else ltp
                ohlc = t.get("ohlc") or {}
                hi = float(ohlc.get("high", ltp) or ltp)
                lo = float(ohlc.get("low", ltp) or ltp)
                self._ticks[token] = TickSnapshot(
                    instrument_token=token,
                    last_price=ltp,
                    bid=bid,
                    ask=ask,
                    oi=int(t.get("oi", 0) or 0),
                    volume=int(t.get("volume_traded", t.get("volume", 0)) or 0),
                    high=hi,
                    low=lo,
                    timestamp=ts,
                )

    def subscribe(self, tokens: list[int]) -> None:
        clean = [int(t) for t in tokens if int(t) > 0]
        if not clean:
            return
        with self._lock:
            new_tokens = [t for t in clean if t not in self._subscribed]
            self._subscribed.update(clean)
            kws = self._kws
            connected = self._connected
        if kws is not None and connected and new_tokens:
            try:
                kws.subscribe(new_tokens)
                kws.set_mode(kws.MODE_FULL, new_tokens)
            except Exception:  # noqa: BLE001
                pass

    def start(self, initial_tokens: list[int] | None = None) -> bool:
        """Start background WebSocket thread if `kiteconnect` is installed. Returns True if launched."""
        if initial_tokens:
            with self._lock:
                self._subscribed.update(int(t) for t in initial_tokens if int(t) > 0)
        try:
            from kiteconnect import KiteTicker  # type: ignore[import-not-found]
        except ImportError:
            return False

        kws = KiteTicker(self.api_key, self.access_token, reconnect=True, reconnect_max_tries=50)

        def _on_ticks(_ws: Any, ticks: list[dict[str, Any]]) -> None:
            self.ingest_ticks(ticks)

        def _on_connect(ws: Any, _response: Any) -> None:
            with self._lock:
                self._connected = True
                toks = list(self._subscribed)
            if toks:
                ws.subscribe(toks)
                ws.set_mode(ws.MODE_FULL, toks)

        def _on_close(_ws: Any, _code: Any, _reason: Any) -> None:
            with self._lock:
                self._connected = False

        def _on_order(_ws: Any, data: dict[str, Any]) -> None:
            if self._on_order_update is not None:
                try:
                    self._on_order_update(data)
                except Exception:  # noqa: BLE001
                    pass

        kws.on_ticks = _on_ticks
        kws.on_connect = _on_connect
        kws.on_close = _on_close
        kws.on_order_update = _on_order
        self._kws = kws
        kws.connect(threaded=True)
        return True

    def stop(self) -> None:
        with self._lock:
            kws = self._kws
            self._connected = False
            self._kws = None
        if kws is not None:
            try:
                kws.close()
            except Exception:  # noqa: BLE001
                pass
