"""Historical market data fetchers for real NIFTY 50 / SENSEX + India VIX and Kite Connect v3.

Provides two sources:
1. Public Yahoo Finance fetcher (`^NSEI`, `^BSESN`, `^INDIAVIX`) — requires zero API keys,
   supports up to 60 days of 5m/15m intraday bars and up to 730 days (~2 years) of 60m bars.
2. Official Zerodha Kite Connect v3 `/instruments/historical/{token}/{interval}` fetcher —
   automatically chunks date ranges to respect Kite's per-request span limits.
"""

from __future__ import annotations

import csv
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from autotrader.broker.base import BrokerError
from autotrader.broker.kite import KITE_API_BASE
from autotrader.config import AppConfig

IST = ZoneInfo("Asia/Kolkata")

YAHOO_SYMBOLS: dict[str, str] = {
    "NIFTY": "^NSEI",
    "SENSEX": "^BSESN",
    "BANKNIFTY": "^NSEBANK",
    "INDIAVIX": "^INDIAVIX",
}


def _fetch_yahoo_chart(symbol: str, interval: str, range_str: str, timeout: int = 15) -> dict[str, Any]:
    encoded = urllib.parse.quote(symbol, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range={range_str}&interval={interval}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AutoTrader/0.1",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Yahoo chart HTTP {exc.code} for {symbol}: {body[:200]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Yahoo chart network error for {symbol}: {exc}") from exc

    chart = payload.get("chart") or {}
    if chart.get("error"):
        raise RuntimeError(f"Yahoo chart API error for {symbol}: {chart['error']}")
    results = chart.get("result") or []
    if not results:
        raise RuntimeError(f"No chart data returned for {symbol}")
    return results[0]


def fetch_public_history(
    underlying: str = "NIFTY",
    interval: str = "60m",
    range_str: str = "730d",
    out_csv: str | Path = "data/nifty_60m.csv",
    default_iv: float = 0.14,
) -> dict[str, Any]:
    """Download real underlying index + India VIX candles and write a normalized CSV.

    Output CSV columns: `timestamp,open,high,low,close,volume,vwap,iv`
    """
    sym = YAHOO_SYMBOLS.get(underlying.upper())
    if not sym:
        raise ValueError(f"Unsupported public underlying '{underlying}'. Choose from: {list(YAHOO_SYMBOLS)}")

    spot_res = _fetch_yahoo_chart(sym, interval=interval, range_str=range_str)
    vix_map: dict[int, float] = {}
    vix_daily_map: dict[date, float] = {}
    try:
        vix_res = _fetch_yahoo_chart(YAHOO_SYMBOLS["INDIAVIX"], interval=interval, range_str=range_str)
        vix_ts = vix_res.get("timestamp") or []
        vix_closes = (vix_res.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
        for ts_sec, v in zip(vix_ts, vix_closes):
            if v is not None and v > 0:
                iv_dec = max(0.06, min(0.85, float(v) / 100.0))
                vix_map[int(ts_sec)] = iv_dec
                dt_ist = datetime.fromtimestamp(int(ts_sec), tz=IST)
                vix_daily_map[dt_ist.date()] = iv_dec
    except Exception:  # noqa: BLE001
        pass

    timestamps = spot_res.get("timestamp") or []
    quote = (spot_res.get("indicators", {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []

    rows: list[dict[str, Any]] = []
    last_iv = default_iv
    cur_day: date | None = None
    cum_pv = 0.0
    cum_vol = 0.0

    for i, ts_sec in enumerate(timestamps):
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        l_px = lows[i] if i < len(lows) else None
        c = closes[i] if i < len(closes) else None
        if o is None or h is None or l_px is None or c is None:
            continue
        if float(c) <= 0:
            continue

        dt_ist = datetime.fromtimestamp(int(ts_sec), tz=IST)
        # Keep regular NSE/BSE cash/F&O session hours (09:15 - 15:30 IST) for intraday intervals
        if interval not in ("1d", "1wk", "1mo"):
            hhmm = dt_ist.hour * 60 + dt_ist.minute
            if hhmm < 9 * 60 + 15 or hhmm > 15 * 60 + 30:
                continue

        if cur_day != dt_ist.date():
            cur_day = dt_ist.date()
            cum_pv = 0.0
            cum_vol = 0.0

        vol = float(volumes[i]) if (i < len(volumes) and volumes[i] is not None and volumes[i] > 0) else 100_000.0
        typical = (float(h) + float(l_px) + float(c)) / 3.0
        cum_pv += typical * vol
        cum_vol += vol
        vwap = cum_pv / cum_vol

        iv = vix_map.get(int(ts_sec)) or vix_daily_map.get(dt_ist.date()) or last_iv
        last_iv = iv

        rows.append(
            {
                "timestamp": dt_ist.isoformat(),
                "open": round(float(o), 2),
                "high": round(float(h), 2),
                "low": round(float(l_px), 2),
                "close": round(float(c), 2),
                "volume": round(vol, 2),
                "vwap": round(vwap, 2),
                "iv": round(iv, 4),
            }
        )

    out_path = Path(out_csv)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["timestamp", "open", "high", "low", "close", "volume", "vwap", "iv"],
        )
        writer.writeheader()
        writer.writerows(rows)

    unique_days = sorted({datetime.fromisoformat(r["timestamp"]).date().isoformat() for r in rows})
    return {
        "underlying": underlying.upper(),
        "source": "yahoo_public",
        "interval": interval,
        "range": range_str,
        "csv_path": str(out_path),
        "bars": len(rows),
        "trading_days": len(unique_days),
        "start_date": unique_days[0] if unique_days else "",
        "end_date": unique_days[-1] if unique_days else "",
        "vix_aligned": bool(vix_map or vix_daily_map),
    }


def fetch_kite_history(
    cfg: AppConfig,
    instrument_token: int,
    from_date: date,
    to_date: date,
    interval: str = "5minute",
    out_csv: str | Path = "data/kite_history.csv",
    default_iv: float = 0.14,
) -> dict[str, Any]:
    """Download official historical OHLCV candles from Zerodha Kite Connect v3 API.

    Requires paid Kite Connect API subscription + daily access token.
    Automatically splits requests into safe 55-day chunks to stay within Kite limits.
    """
    if not cfg.kite.api_key or not cfg.kite.access_token:
        raise BrokerError("KITE_API_KEY and KITE_ACCESS_TOKEN are required for Kite historical fetch.")

    headers = {
        "X-Kite-Version": "3",
        "Authorization": f"token {cfg.kite.api_key}:{cfg.kite.access_token}",
    }
    chunk_days = 55 if "minute" in interval else 365
    all_rows: list[dict[str, Any]] = []
    seen_ts: set[str] = set()

    cursor = from_date
    while cursor <= to_date:
        chunk_end = min(to_date, cursor + timedelta(days=chunk_days))
        query = urllib.parse.urlencode(
            {
                "from": f"{cursor.isoformat()} 09:15:00",
                "to": f"{chunk_end.isoformat()} 15:30:00",
                "oi": "1",
            }
        )
        url = f"{KITE_API_BASE}/instruments/historical/{int(instrument_token)}/{interval}?{query}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise BrokerError(f"Kite historical HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise BrokerError(f"Kite historical network error: {exc}") from exc

        if payload.get("status") != "success":
            raise BrokerError(f"Kite historical error: {payload}")

        candles = (payload.get("data") or {}).get("candles") or []
        for c in candles:
            ts_str = str(c[0])
            if ts_str in seen_ts:
                continue
            seen_ts.add(ts_str)
            o, h, l_px, cl = float(c[1]), float(c[2]), float(c[3]), float(c[4])
            vol = float(c[5]) if len(c) > 5 else 0.0
            all_rows.append(
                {
                    "timestamp": ts_str,
                    "open": round(o, 2),
                    "high": round(h, 2),
                    "low": round(l_px, 2),
                    "close": round(cl, 2),
                    "volume": round(vol, 2),
                    "vwap": 0.0,
                    "iv": default_iv,
                }
            )
        cursor = chunk_end + timedelta(days=1)

    all_rows.sort(key=lambda r: r["timestamp"])
    out_path = Path(out_csv)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["timestamp", "open", "high", "low", "close", "volume", "vwap", "iv"],
        )
        writer.writeheader()
        writer.writerows(all_rows)

    return {
        "source": "kite_connect_v3",
        "instrument_token": instrument_token,
        "interval": interval,
        "csv_path": str(out_path),
        "bars": len(all_rows),
        "from_date": from_date.isoformat(),
        "to_date": to_date.isoformat(),
    }
