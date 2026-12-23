"""Production Zerodha Kite Connect v3 Broker Adapter (SEBI April 2026 compliant).

Key compliance & reliability upgrades:
- Direct Kite Connect v3 HTTPS endpoints with mandatory `market_protection` on MARKET/SL-M orders.
- Static egress IP verification before sending order endpoints (SEBI April 2026 mandate).
- Multi-expiry option chain fetching (near + next weekly + any open structure expiries) priced
  with **Black-76 off the synthetic forward** + live `NSE:INDIA VIX` quote.
- Pre-trade **`POST /margins/basket`** check and cash-vs-collateral 50:50 breakdown.
- Automatic **exchange quantity-freeze slicing** (NIFTY 1800, SENSEX 1000, BANKNIFTY 600).
- **Broker-side resting `SL-L` disaster stop** helper (`place_protective_sl`) on short legs so
  positions remain protected on the exchange matching engine even if the VPS loses connectivity.
- Historical daily OHLCV + India VIX warmup helper (`get_historical_daily_bars`) so positional
  strategies never starve after daily 06:00 IST OAuth token resets.
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from autotrader.broker.base import BrokerAdapter, BrokerError
from autotrader.config import AppConfig
from autotrader.data.instruments import (
    load_kite_instruments_csv,
    quantity_freeze_limit,
    select_multi_expiry_contracts,
)
from autotrader.models import (
    OptionChain,
    OptionContract,
    OptionQuote,
    OptionType,
    OrderFill,
    OrderLeg,
    OrderStatus,
    OrderType,
    PositionLeg,
    Side,
    UnderlyingBar,
)
from autotrader.pricing.black_scholes import (
    DEFAULT_RISK_FREE_RATE,
    black76_implied_volatility,
    black76_price_and_greeks,
    infer_synthetic_forward,
)
from autotrader.pricing.costs import calculate_option_order_cost

KITE_API_BASE = "https://api.kite.trade"
KITE_LOGIN_BASE = "https://kite.zerodha.com/connect/login"
IST = ZoneInfo("Asia/Kolkata")

SPOT_SYMBOL_MAP: dict[str, str] = {
    "NIFTY": "NSE:NIFTY 50",
    "BANKNIFTY": "NSE:NIFTY BANK",
    "SENSEX": "BSE:SENSEX",
}
VIX_SYMBOL = "NSE:INDIA VIX"

# Well-known Zerodha Kite index instrument tokens (used for historical daily warmup)
INDEX_TOKEN_MAP: dict[str, int] = {
    "NIFTY": 256265,
    "BANKNIFTY": 260105,
    "SENSEX": 265,
    "INDIAVIX": 264969,
}


def build_kite_login_url(api_key: str) -> str:
    if not api_key:
        raise BrokerError("KITE_API_KEY is required to build login URL.")
    return f"{KITE_LOGIN_BASE}?v=3&api_key={urllib.parse.quote(api_key)}"


def exchange_kite_request_token(
    api_key: str,
    api_secret: str,
    request_token: str,
    timeout: int = 15,
) -> dict[str, Any]:
    """Exchange daily Kite OAuth `request_token` for `access_token` using SHA-256 checksum."""
    if not (api_key and api_secret and request_token):
        raise BrokerError("api_key, api_secret, and request_token are all required.")
    checksum = hashlib.sha256(f"{api_key}{request_token}{api_secret}".encode("utf-8")).hexdigest()
    body = urllib.parse.urlencode(
        {"api_key": api_key, "request_token": request_token, "checksum": checksum}
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{KITE_API_BASE}/session/token",
        data=body,
        headers={
            "X-Kite-Version": "3",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise BrokerError(f"Kite token exchange HTTP {exc.code}: {err_body}") from exc
    except urllib.error.URLError as exc:
        raise BrokerError(f"Kite token exchange network error: {exc}") from exc

    if payload.get("status") != "success":
        raise BrokerError(f"Kite token exchange failed: {payload}")
    return dict(payload.get("data", {}))


def get_public_egress_ip(timeout: int = 8) -> str:
    """Detect current outbound public IP to verify against Zerodha's SEBI static IP whitelist."""
    req = urllib.request.Request("https://api.ipify.org?format=json", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return str(data.get("ip", "")).strip()
    except Exception as exc:  # noqa: BLE001
        raise BrokerError(f"Unable to verify public egress IP: {exc}") from exc


def slice_quantity_for_freeze(quantity: int, lot_size: int, freeze_limit: int) -> list[int]:
    """Split `quantity` into exchange-compliant slices <= `freeze_limit`, each a multiple of `lot_size`."""
    if quantity <= 0:
        return []
    lot = max(1, int(lot_size))
    max_slice = max(lot, (int(freeze_limit) // lot) * lot)
    if quantity <= max_slice:
        return [quantity]
    slices: list[int] = []
    remaining = quantity
    while remaining > 0:
        chunk = min(remaining, max_slice)
        slices.append(chunk)
        remaining -= chunk
    return slices


class KiteLiveBroker(BrokerAdapter):
    """Zerodha Kite Connect v3 live options broker adapter."""

    def __init__(self, cfg: AppConfig, verify_ip_on_init: bool = True, timeout: int = 12) -> None:
        self.cfg = cfg
        self.api_key = cfg.kite.api_key
        self.access_token = cfg.kite.access_token
        self.timeout = timeout
        self._contracts_cache: list[OptionContract] = []
        self._ip_verified = False
        self.last_vix: float = 0.14

        if not self.api_key or not self.access_token:
            raise BrokerError("KITE_API_KEY and KITE_ACCESS_TOKEN are required for KiteLiveBroker.")

        if verify_ip_on_init and cfg.kite.expected_static_ip:
            self.verify_static_ip()

    def verify_static_ip(self) -> str:
        expected = self.cfg.kite.expected_static_ip.strip()
        if not expected:
            raise BrokerError(
                "AUTOTRADER_EXPECTED_STATIC_IP is empty (SEBI requires a whitelisted static IP)."
            )
        actual = get_public_egress_ip()
        if actual != expected:
            raise BrokerError(
                f"Static IP mismatch! Egress IP is {actual}, expected whitelisted {expected}. "
                "Order endpoints will be rejected by Zerodha under SEBI April 2026 rules."
            )
        self._ip_verified = True
        return actual

    def _headers(self) -> dict[str, str]:
        return {
            "X-Kite-Version": "3",
            "Authorization": f"token {self.api_key}:{self.access_token}",
        }

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        query: list[tuple[str, str]] | None = None,
        json_body: Any | None = None,
    ) -> Any:
        url = f"{KITE_API_BASE}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        headers = self._headers()
        data: bytes | None = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif params is not None:
            data = urllib.parse.urlencode(params).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise BrokerError(f"Kite API {method} {path} HTTP {exc.code}: {err_body}") from exc
        except urllib.error.URLError as exc:
            raise BrokerError(f"Kite API {method} {path} network error: {exc}") from exc

        payload = json.loads(raw)
        if payload.get("status") != "success":
            raise BrokerError(f"Kite API error on {path}: {payload}")
        return payload.get("data")

    def refresh_instruments(self) -> list[OptionContract]:
        """Download daily Kite `/instruments/{exchange}` CSV for accurate lot sizes & expiries."""
        exchange = self.cfg.market.exchange.upper()
        req = urllib.request.Request(
            f"{KITE_API_BASE}/instruments/{exchange}",
            headers=self._headers(),
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                csv_text = resp.read().decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            raise BrokerError(f"Failed to download Kite instruments for {exchange}: {exc}") from exc

        cache_path = self.cfg.general.instruments_cache_path
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(csv_text, encoding="utf-8")
        self._contracts_cache = load_kite_instruments_csv(
            cache_path,
            underlying=self.cfg.market.underlying,
            exchange=exchange,
        )
        return self._contracts_cache

    def _ensure_contracts(self) -> list[OptionContract]:
        if self._contracts_cache:
            return self._contracts_cache
        cache_path = self.cfg.general.instruments_cache_path
        if cache_path.exists():
            self._contracts_cache = load_kite_instruments_csv(
                cache_path,
                underlying=self.cfg.market.underlying,
                exchange=self.cfg.market.exchange,
            )
            if self._contracts_cache:
                return self._contracts_cache
        return self.refresh_instruments()

    def _place_single_order(
        self,
        leg: OrderLeg,
        quantity: int,
        client_tag: str,
        market_protection_pct: int,
    ) -> OrderFill:
        params: dict[str, Any] = {
            "exchange": leg.contract.exchange,
            "tradingsymbol": leg.contract.tradingsymbol,
            "transaction_type": leg.side.value,
            "quantity": quantity,
            "product": leg.product.value,
            "order_type": leg.order_type.value,
            "validity": "DAY",
        }
        if client_tag:
            params["tag"] = client_tag[:20]
        if leg.order_type in (OrderType.LIMIT, OrderType.SL):
            params["price"] = leg.limit_price
        if leg.order_type == OrderType.SL and leg.trigger_price > 0:
            params["trigger_price"] = leg.trigger_price
        if leg.order_type == OrderType.MARKET:
            if market_protection_pct == 0:
                raise BrokerError("SEBI/Zerodha rejects MARKET orders with market_protection=0.")
            params["market_protection"] = market_protection_pct

        data = self._request("POST", "/orders/regular", params=params)
        order_id = str(data["order_id"])
        return self.get_order_status(order_id)

    def place_order(self, leg: OrderLeg, market_protection_pct: int = -1) -> OrderFill:
        """Place order with static-IP guard, SEBI market protection, and freeze-qty auto-slicing."""
        if self.cfg.kite.expected_static_ip and not self._ip_verified:
            self.verify_static_ip()

        freeze = quantity_freeze_limit(leg.contract.underlying)
        slices = slice_quantity_for_freeze(leg.quantity, leg.contract.lot_size, freeze)
        if len(slices) <= 1:
            return self._place_single_order(leg, leg.quantity, leg.client_tag, market_protection_pct)

        fills: list[OrderFill] = []
        for idx, chunk_qty in enumerate(slices):
            tag = f"{leg.client_tag[:17]}S{idx}" if leg.client_tag else ""
            fills.append(self._place_single_order(leg, chunk_qty, tag, market_protection_pct))

        total_filled = sum(f.filled_quantity for f in fills)
        weighted_px = (
            sum(f.average_price * f.filled_quantity for f in fills) / total_filled
            if total_filled > 0
            else 0.0
        )
        total_charges = round(sum(f.charges_inr for f in fills), 2)
        all_complete = all(f.status == OrderStatus.COMPLETE for f in fills)
        any_rejected = any(f.status == OrderStatus.REJECTED for f in fills)
        agg_status = (
            OrderStatus.COMPLETE
            if all_complete
            else (OrderStatus.REJECTED if any_rejected and total_filled == 0 else OrderStatus.PARTIAL)
        )
        return OrderFill(
            order_id=fills[-1].order_id,
            client_tag=leg.client_tag,
            tradingsymbol=leg.contract.tradingsymbol,
            exchange=leg.contract.exchange,
            side=leg.side,
            quantity=leg.quantity,
            filled_quantity=total_filled,
            average_price=round(weighted_px, 4),
            status=agg_status,
            charges_inr=total_charges,
            timestamp=datetime.now(IST),
            message=f"Sliced across {len(fills)} freeze-compliant orders",
        )

    def place_protective_sl(
        self,
        pos_leg: PositionLeg,
        trigger_multiple: float = 2.5,
        limit_slip_pct: float = 5.0,
    ) -> str:
        """Place a broker-side resting exchange `SL-L` disaster buyback order for a short leg.

        Protects the account at the exchange matching engine even if the VPS loses connectivity.
        """
        if pos_leg.side != Side.SELL or pos_leg.remaining_quantity <= 0:
            return ""
        if self.cfg.kite.expected_static_ip and not self._ip_verified:
            self.verify_static_ip()

        trig = pos_leg.contract.round_to_tick(max(pos_leg.entry_price * trigger_multiple, pos_leg.entry_price + 15.0))
        lim = pos_leg.contract.round_to_tick(trig * (1.0 + limit_slip_pct / 100.0))
        params: dict[str, Any] = {
            "exchange": pos_leg.contract.exchange,
            "tradingsymbol": pos_leg.contract.tradingsymbol,
            "transaction_type": Side.BUY.value,
            "quantity": pos_leg.remaining_quantity,
            "product": pos_leg.product.value,
            "order_type": OrderType.SL.value,
            "trigger_price": trig,
            "price": lim,
            "validity": "DAY",
            "tag": f"DSL{pos_leg.order_id[-8:]}",
        }
        data = self._request("POST", "/orders/regular", params=params)
        return str(data["order_id"])

    def get_order_status(self, order_id: str) -> OrderFill:
        history = self._request("GET", f"/orders/{urllib.parse.quote(order_id)}")
        if not history:
            raise BrokerError(f"No order history returned for {order_id}")
        latest = history[-1]
        raw_status = str(latest.get("status", "PENDING")).upper()
        status_map = {
            "COMPLETE": OrderStatus.COMPLETE,
            "REJECTED": OrderStatus.REJECTED,
            "CANCELLED": OrderStatus.CANCELLED,
            "OPEN": OrderStatus.OPEN,
        }
        status = status_map.get(raw_status, OrderStatus.PENDING)
        filled_qty = int(latest.get("filled_quantity", 0))
        qty = int(latest.get("quantity", 0))
        if status == OrderStatus.OPEN and 0 < filled_qty < qty:
            status = OrderStatus.PARTIAL

        avg_px = float(latest.get("average_price", 0.0) or 0.0)
        side = Side(str(latest.get("transaction_type", "BUY")).upper())
        exchange = str(latest.get("exchange", self.cfg.market.exchange)).upper()
        charges = (
            calculate_option_order_cost(avg_px, filled_qty, side, exchange).total
            if status == OrderStatus.COMPLETE and filled_qty > 0
            else 0.0
        )
        return OrderFill(
            order_id=order_id,
            client_tag=str(latest.get("tag") or ""),
            tradingsymbol=str(latest.get("tradingsymbol") or ""),
            exchange=exchange,
            side=side,
            quantity=qty,
            filled_quantity=filled_qty,
            average_price=avg_px,
            status=status,
            charges_inr=charges,
            timestamp=datetime.now(IST),
            message=str(latest.get("status_message") or raw_status),
        )

    def cancel_order(self, order_id: str) -> bool:
        try:
            self._request("DELETE", f"/orders/regular/{urllib.parse.quote(order_id)}")
            return True
        except BrokerError:
            return False

    def get_net_positions(self) -> dict[str, int]:
        data = self._request("GET", "/portfolio/positions")
        net: dict[str, int] = {}
        for row in data.get("net", []):
            qty = int(row.get("quantity", 0))
            if qty != 0:
                net[str(row["tradingsymbol"])] = qty
        return net

    def get_available_margin(self) -> float:
        data = self._request("GET", "/user/margins/equity")
        avail = data.get("available", {})
        return float(avail.get("live_balance", avail.get("cash", 0.0)))

    def get_margin_breakdown(self) -> dict[str, float]:
        """Return cash vs pledged collateral margin breakdown (for SEBI 50:50 overnight check)."""
        data = self._request("GET", "/user/margins/equity")
        avail = data.get("available", {})
        utilised = data.get("utilised", {})
        cash = float(avail.get("cash", 0.0) or 0.0)
        collateral = float(avail.get("collateral", 0.0) or 0.0)
        live_bal = float(avail.get("live_balance", cash) or 0.0)
        used = float(utilised.get("debits", 0.0) or 0.0)
        return {
            "cash_inr": round(cash, 2),
            "collateral_inr": round(collateral, 2),
            "live_balance_inr": round(live_bal, 2),
            "utilised_inr": round(used, 2),
            "total_available_inr": round(live_bal + collateral, 2),
        }

    def check_basket_margin(self, legs: list[OrderLeg]) -> dict[str, Any]:
        """Query Kite `POST /margins/basket` for exact combined SPAN + Exposure + expiry ELM."""
        body = [
            {
                "exchange": leg.contract.exchange,
                "tradingsymbol": leg.contract.tradingsymbol,
                "transaction_type": leg.side.value,
                "variety": "regular",
                "product": leg.product.value,
                "order_type": leg.order_type.value,
                "quantity": leg.quantity,
                "price": leg.limit_price,
            }
            for leg in legs
        ]
        res = self._request(
            "POST",
            "/margins/basket",
            query=[("consider_positions", "true")],
            json_body=body,
        )
        initial_req = float((res.get("initial") or {}).get("total", 0.0) or 0.0)
        final_req = float((res.get("final") or {}).get("total", 0.0) or 0.0)
        margin_info = self.get_margin_breakdown()
        avail = margin_info["total_available_inr"]
        return {
            "sufficient": avail >= initial_req,
            "initial_margin_required_inr": round(initial_req, 2),
            "final_margin_required_inr": round(final_req, 2),
            "available_margin_inr": avail,
            "cash_inr": margin_info["cash_inr"],
            "collateral_inr": margin_info["collateral_inr"],
        }

    def get_historical_daily_bars(self, days: int = 60) -> list[UnderlyingBar]:
        """Fetch recent daily OHLCV + India VIX candles from Kite for daemon startup warmup."""
        sym = self.cfg.market.underlying.upper()
        spot_token = INDEX_TOKEN_MAP.get(sym, 256265)
        vix_token = INDEX_TOKEN_MAP["INDIAVIX"]
        to_dt = date.today()
        from_dt = to_dt - timedelta(days=max(90, days * 2))

        spot_data = self._request(
            "GET",
            f"/instruments/historical/{spot_token}/day",
            query=[("from", from_dt.isoformat()), ("to", to_dt.isoformat())],
        )
        vix_by_day: dict[date, float] = {}
        try:
            vix_data = self._request(
                "GET",
                f"/instruments/historical/{vix_token}/day",
                query=[("from", from_dt.isoformat()), ("to", to_dt.isoformat())],
            )
            for row in vix_data.get("candles", []):
                dt_v = datetime.fromisoformat(str(row[0]))
                vix_by_day[dt_v.date()] = float(row[4]) / 100.0
        except BrokerError:
            pass

        bars: list[UnderlyingBar] = []
        last_vix = 0.14
        for row in spot_data.get("candles", []):
            dt = datetime.fromisoformat(str(row[0]))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST)
            vix_val = vix_by_day.get(dt.date(), last_vix)
            last_vix = vix_val
            bars.append(
                UnderlyingBar(
                    timestamp=dt,
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=float(row[4]),
                    volume=float(row[5] if len(row) > 5 else 100_000.0),
                    vwap=float(row[4]),
                    iv=round(vix_val, 4),
                )
            )
        return bars[-days:]

    def get_option_chain(
        self,
        required_expiries: set[date] | None = None,
        num_expiries: int = 2,
    ) -> OptionChain:
        """Fetch live spot + India VIX + multi-expiry option quotes priced via Black-76 forward."""
        contracts = self._ensure_contracts()
        now = datetime.now(IST)
        by_exp = select_multi_expiry_contracts(
            contracts,
            now.date(),
            count=max(1, num_expiries),
            min_dte_days=0,
            required_expiries=required_expiries,
        )
        if not by_exp:
            raise BrokerError(f"No active option expiry found for {self.cfg.market.underlying}.")

        spot_sym = SPOT_SYMBOL_MAP.get(self.cfg.market.underlying.upper(), "NSE:NIFTY 50")
        ltp_data = self._request("GET", "/quote/ltp", query=[("i", spot_sym), ("i", VIX_SYMBOL)])
        spot_price = float(ltp_data[spot_sym]["last_price"])
        if VIX_SYMBOL in ltp_data and float(ltp_data[VIX_SYMBOL].get("last_price", 0.0) or 0.0) > 0:
            self.last_vix = round(float(ltp_data[VIX_SYMBOL]["last_price"]) / 100.0, 4)

        step = self.cfg.market.strike_step
        max_dist = step * 15
        nearby_by_exp: dict[date, list[OptionContract]] = {}
        all_query: list[tuple[str, str]] = []
        for exp, exp_contracts in by_exp.items():
            near = [c for c in exp_contracts if abs(c.strike - spot_price) <= max_dist]
            nearby_by_exp[exp] = near
            for c in near:
                all_query.append(("i", f"{c.exchange}:{c.tradingsymbol}"))

        # Kite `/quote` accepts up to 500 instruments per call; chunk cleanly if needed
        raw_quotes: dict[str, Any] = {}
        for i in range(0, len(all_query), 400):
            batch = all_query[i : i + 400]
            raw_quotes.update(self._request("GET", "/quote", query=batch) or {})

        built_chains: dict[date, OptionChain] = {}
        for exp, near_contracts in sorted(nearby_by_exp.items()):
            expiry_dt = datetime(exp.year, exp.month, exp.day, 15, 30, tzinfo=IST)
            t_years = max(
                1.0 / (365.0 * 24.0 * 60.0),
                (expiry_dt - now).total_seconds() / (365.0 * 86400.0),
            )
            parity_map: dict[tuple[float, OptionType], float] = {}
            parsed_raw: list[tuple[OptionContract, float, float, float, float, float, int, int]] = []
            for c in near_contracts:
                q = raw_quotes.get(f"{c.exchange}:{c.tradingsymbol}")
                if not q:
                    continue
                ltp = float(q.get("last_price", 0.0) or 0.0)
                depth = q.get("depth", {})
                buys = depth.get("buy") or []
                sells = depth.get("sell") or []
                bid = float(buys[0].get("price", 0.0)) if buys else ltp
                ask = float(sells[0].get("price", 0.0)) if sells else ltp
                mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else ltp
                ohlc = q.get("ohlc") or {}
                hi = float(ohlc.get("high", ltp) or ltp)
                lo = float(ohlc.get("low", ltp) or ltp)
                oi = int(q.get("oi", 0) or 0)
                vol = int(q.get("volume", 0) or 0)
                if mid > 0.5:
                    parity_map[(c.strike, c.option_type)] = mid
                parsed_raw.append((c, ltp, bid, ask, hi, lo, oi, vol))

            forward = infer_synthetic_forward(
                parity_map,
                spot_fallback=spot_price,
                time_to_expiry_years=t_years,
                risk_free_rate=DEFAULT_RISK_FREE_RATE,
            )
            quotes: dict[tuple[float, OptionType], OptionQuote] = {}
            for c, ltp, bid, ask, hi, lo, oi, vol in parsed_raw:
                mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else ltp
                iv = (
                    black76_implied_volatility(
                        mid, forward, c.strike, t_years, c.option_type, DEFAULT_RISK_FREE_RATE
                    )
                    if mid > 0
                    else 0.15
                )
                b76 = black76_price_and_greeks(
                    forward, c.strike, t_years, max(iv, 0.04), c.option_type, DEFAULT_RISK_FREE_RATE
                )
                quotes[(c.strike, c.option_type)] = OptionQuote(
                    contract=c,
                    ltp=ltp,
                    bid=bid,
                    ask=ask,
                    iv=round(iv, 4),
                    delta=round(b76.delta, 4),
                    gamma=round(b76.gamma, 6),
                    theta=round(b76.theta_per_day, 4),
                    vega=round(b76.vega_per_pct, 4),
                    oi=oi,
                    volume=vol,
                    timestamp=now,
                    high=hi,
                    low=lo,
                )
            if quotes:
                built_chains[exp] = OptionChain(
                    underlying=self.cfg.market.underlying.upper(),
                    spot_price=spot_price,
                    expiry=exp,
                    timestamp=now,
                    quotes=quotes,
                    forward_price=forward,
                )

        if not built_chains:
            raise BrokerError("Kite `/quote` returned zero option quotes.")
        exps_sorted = sorted(built_chains)
        primary = built_chains[exps_sorted[0]]
        primary.secondary_chains = {e: built_chains[e] for e in exps_sorted[1:]}
        return primary

    def health_check(self) -> dict[str, Any]:
        profile = self._request("GET", "/user/profile")
        return {
            "ok": True,
            "broker": "KiteLiveBroker",
            "user_id": profile.get("user_id"),
            "user_name": profile.get("user_name"),
            "static_ip_verified": self._ip_verified,
            "last_vix": self.last_vix,
        }
