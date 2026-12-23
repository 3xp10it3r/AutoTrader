"""Production Zerodha Kite Connect v3 REST Broker Adapter (SEBI April 2026 compliant).

Key compliance & reliability properties:
- Uses direct Kite Connect v3 HTTPS endpoints so mandatory `market_protection` is always sent
  correctly (avoiding PyPI SDK lag on `place_order(..., market_protection=...)`).
- Defaults to protective LIMIT orders; enforces non-zero `market_protection` on any MARKET/SL-M order.
- Verifies egress public IP matches `AUTOTRADER_EXPECTED_STATIC_IP` before sending order endpoints
  (SEBI static IP whitelisting mandate effective April 1, 2026).
- Dynamically fetches `/instruments/{exchange}` for authoritative lot sizes & expiry dates.
- Provides daily OAuth login URL & SHA-256 request_token exchange helpers (tokens expire ~06:00 IST).
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from autotrader.broker.base import BrokerAdapter, BrokerError
from autotrader.config import AppConfig
from autotrader.data.instruments import load_kite_instruments_csv, select_expiry_contracts
from autotrader.models import (
    OptionChain,
    OptionContract,
    OptionQuote,
    OrderFill,
    OrderLeg,
    OrderStatus,
    OrderType,
    Side,
)
from autotrader.pricing.black_scholes import bs_price_and_greeks, implied_volatility
from autotrader.pricing.costs import calculate_option_order_cost

KITE_API_BASE = "https://api.kite.trade"
KITE_LOGIN_BASE = "https://kite.zerodha.com/connect/login"
IST = ZoneInfo("Asia/Kolkata")

SPOT_SYMBOL_MAP: dict[str, str] = {
    "NIFTY": "NSE:NIFTY 50",
    "BANKNIFTY": "NSE:NIFTY BANK",
    "SENSEX": "BSE:SENSEX",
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


class KiteLiveBroker(BrokerAdapter):
    """Zerodha Kite Connect v3 live options broker adapter."""

    def __init__(self, cfg: AppConfig, verify_ip_on_init: bool = True, timeout: int = 12) -> None:
        self.cfg = cfg
        self.api_key = cfg.kite.api_key
        self.access_token = cfg.kite.access_token
        self.timeout = timeout
        self._contracts_cache: list[OptionContract] = []
        self._ip_verified = False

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
    ) -> Any:
        url = f"{KITE_API_BASE}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        headers = self._headers()
        data: bytes | None = None
        if params is not None:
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

    def place_order(self, leg: OrderLeg, market_protection_pct: int = -1) -> OrderFill:
        if self.cfg.kite.expected_static_ip and not self._ip_verified:
            self.verify_static_ip()

        params: dict[str, Any] = {
            "exchange": leg.contract.exchange,
            "tradingsymbol": leg.contract.tradingsymbol,
            "transaction_type": leg.side.value,
            "quantity": leg.quantity,
            "product": leg.product.value,
            "order_type": leg.order_type.value,
            "validity": "DAY",
        }
        if leg.client_tag:
            params["tag"] = leg.client_tag[:20]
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

    def get_option_chain(self) -> OptionChain:
        """Fetch live spot + nearby option quotes from Kite `/quote` and compute Greeks."""
        contracts = self._ensure_contracts()
        now = datetime.now(IST)
        expiry, exp_contracts = select_expiry_contracts(contracts, now.date(), min_dte_days=0)
        if expiry is None or not exp_contracts:
            raise BrokerError(f"No active option expiry found for {self.cfg.market.underlying}.")

        spot_sym = SPOT_SYMBOL_MAP.get(self.cfg.market.underlying.upper(), "NSE:NIFTY 50")
        spot_data = self._request("GET", "/quote/ltp", query=[("i", spot_sym)])
        spot_price = float(spot_data[spot_sym]["last_price"])

        # Filter to strikes within +/- 15 steps of ATM to keep quote payload lean
        step = self.cfg.market.strike_step
        max_dist = step * 15
        nearby = [c for c in exp_contracts if abs(c.strike - spot_price) <= max_dist]
        query = [("i", f"{c.exchange}:{c.tradingsymbol}") for c in nearby]
        raw_quotes = self._request("GET", "/quote", query=query) if query else {}

        expiry_dt = datetime(expiry.year, expiry.month, expiry.day, 15, 30, tzinfo=IST)
        t_years = max(1.0 / (365.0 * 24.0 * 60.0), (expiry_dt - now).total_seconds() / (365.0 * 86400.0))

        quotes: dict[tuple[float, Any], OptionQuote] = {}
        for c in nearby:
            key = f"{c.exchange}:{c.tradingsymbol}"
            q = raw_quotes.get(key)
            if not q:
                continue
            ltp = float(q.get("last_price", 0.0) or 0.0)
            depth = q.get("depth", {})
            buys = depth.get("buy") or []
            sells = depth.get("sell") or []
            bid = float(buys[0].get("price", 0.0)) if buys else ltp
            ask = float(sells[0].get("price", 0.0)) if sells else ltp
            mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else ltp
            iv = implied_volatility(mid, spot_price, c.strike, t_years, c.option_type) if mid > 0 else 0.15
            bs = bs_price_and_greeks(spot_price, c.strike, t_years, max(iv, 0.05), c.option_type)
            quotes[(c.strike, c.option_type)] = OptionQuote(
                contract=c,
                ltp=ltp,
                bid=bid,
                ask=ask,
                iv=round(iv, 4),
                delta=round(bs.delta, 4),
                gamma=round(bs.gamma, 6),
                theta=round(bs.theta_per_day, 4),
                vega=round(bs.vega_per_pct, 4),
                oi=int(q.get("oi", 0) or 0),
                volume=int(q.get("volume", 0) or 0),
                timestamp=now,
            )

        return OptionChain(
            underlying=self.cfg.market.underlying.upper(),
            spot_price=spot_price,
            expiry=expiry,
            timestamp=now,
            quotes=quotes,
        )

    def health_check(self) -> dict[str, Any]:
        profile = self._request("GET", "/user/profile")
        return {
            "ok": True,
            "broker": "KiteLiveBroker",
            "user_id": profile.get("user_id"),
            "user_name": profile.get("user_name"),
            "static_ip_verified": self._ip_verified,
        }
