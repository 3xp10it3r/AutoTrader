"""Hard deterministic RiskManager enforced before every order reaches a broker.

The LLM / Antigravity control plane CANNOT bypass these checks.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time

from autotrader.config import AppConfig
from autotrader.models import (
    IntentAction,
    MultiLegIntent,
    OpenStructure,
    OptionChain,
    OrderType,
)
from autotrader.risk.regime import EventBlackoutCalendar
from autotrader.strategies.base import parse_hhmm


@dataclass(frozen=True)
class RiskCheckResult:
    allowed: bool
    violations: list[str] = field(default_factory=list)


class SlidingWindowRateLimiter:
    """Enforces SEBI retail algo rate limits (< 10 orders/sec without exchange registration)."""

    def __init__(self, max_per_second: int = 5, max_per_minute: int = 120) -> None:
        self.max_per_second = max(1, min(9, int(max_per_second)))
        self.max_per_minute = max(1, min(400, int(max_per_minute)))
        self._timestamps: deque[float] = deque()

    def can_place(self, order_count: int, now_ts: float) -> tuple[bool, str]:
        self._prune(now_ts)
        in_last_sec = sum(1 for t in self._timestamps if now_ts - t < 1.0)
        if in_last_sec + order_count > self.max_per_second:
            return (
                False,
                f"Rate limit exceeded: {in_last_sec + order_count} orders/sec > cap {self.max_per_second}",
            )
        if len(self._timestamps) + order_count > self.max_per_minute:
            return (
                False,
                f"Rate limit exceeded: {len(self._timestamps) + order_count} orders/min > cap {self.max_per_minute}",
            )
        return True, ""

    def record(self, order_count: int, now_ts: float) -> None:
        self._prune(now_ts)
        for _ in range(order_count):
            self._timestamps.append(now_ts)

    def _prune(self, now_ts: float) -> None:
        while self._timestamps and now_ts - self._timestamps[0] >= 60.0:
            self._timestamps.popleft()


class RiskManager:
    """Deterministic pre-trade risk controller for multi-leg Indian options."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.market_open: time = parse_hhmm(cfg.market.market_open)
        self.entry_cutoff: time = parse_hhmm(cfg.market.entry_cutoff)
        self.market_close: time = parse_hhmm(cfg.market.market_close)
        self.rate_limiter = SlidingWindowRateLimiter(
            max_per_second=cfg.risk.max_orders_per_second,
            max_per_minute=cfg.risk.max_orders_per_minute,
        )
        self.event_calendar = EventBlackoutCalendar(
            extra_dates=cfg.risk.blackout_dates,
            buffer_days_before=cfg.risk.event_blackout_buffer_days,
        )

    def evaluate_intent(
        self,
        intent: MultiLegIntent,
        chain: OptionChain | None,
        open_structures: list[OpenStructure],
        daily_realized_pnl: float,
        trades_today: int,
        kill_switch_active: bool,
        now: datetime | None = None,
    ) -> RiskCheckResult:
        """Validate a MultiLegIntent against all risk and SEBI compliance rules."""
        ts = now or intent.timestamp
        violations: list[str] = []

        if not intent.legs:
            return RiskCheckResult(allowed=False, violations=["Intent has zero order legs."])

        # Check rate limit for both entries and exits (SEBI 10 OPS hard cap)
        ok_rate, rate_msg = self.rate_limiter.can_place(len(intent.legs), ts.timestamp())
        if not ok_rate:
            violations.append(rate_msg)

        # Reject unprotected MARKET orders (SEBI April 2026 rule)
        if self.cfg.risk.market_protection_pct == 0:
            for leg in intent.legs:
                if leg.order_type == OrderType.MARKET:
                    violations.append(
                        f"Unprotected MARKET order blocked for {leg.contract.tradingsymbol}."
                    )

        # EXITS are always prioritized so positions can be safely flattened even under kill switch
        if intent.action == IntentAction.EXIT:
            return RiskCheckResult(allowed=len(violations) == 0, violations=violations)

        # --- ENTRY-ONLY GUARDRAILS ---
        if kill_switch_active:
            violations.append("KILL SWITCH IS ACTIVE — all new entries blocked.")

        if self.cfg.risk.enable_event_blackout:
            ev_check = self.event_calendar.check_date(ts.date())
            if not ev_check.allowed:
                violations.append(ev_check.reason)

        t_hhmm = ts.time().replace(second=0, microsecond=0)
        if not (self.market_open <= t_hhmm <= self.entry_cutoff):
            violations.append(
                f"Entry outside allowed window ({self.cfg.market.market_open}-{self.cfg.market.entry_cutoff} IST)."
            )

        if self.cfg.risk.require_defined_risk and not intent.is_defined_risk():
            violations.append(
                "Naked / undefined-risk option entry rejected (`require_defined_risk = true`)."
            )

        # Daily loss circuit breaker (realized + current unrealized MTM)
        unrealized = sum(
            s.mark_to_market(chain) if chain is not None else 0.0 for s in open_structures
        )
        total_day_pnl = daily_realized_pnl + unrealized
        max_daily_loss = self.cfg.effective_max_daily_loss()
        if total_day_pnl <= -max_daily_loss:
            violations.append(
                f"Daily loss limit breached: PnL {total_day_pnl:.2f} <= -{max_daily_loss:.2f} INR."
            )

        if len(open_structures) >= self.cfg.risk.max_open_positions:
            violations.append(
                f"Max open positions reached ({len(open_structures)}/{self.cfg.risk.max_open_positions})."
            )

        if trades_today >= self.cfg.risk.max_trades_per_day:
            violations.append(
                f"Max trades per day reached ({trades_today}/{self.cfg.risk.max_trades_per_day})."
            )

        max_tail_wing = self.cfg.effective_max_tail_wing_loss()
        if intent.max_defined_loss_inr > max_tail_wing:
            violations.append(
                f"Defined max loss {intent.max_defined_loss_inr:.2f} INR exceeds tail-wing cap {max_tail_wing:.2f} INR."
            )

        max_sl_per_trade = self.cfg.effective_max_stop_loss_per_trade()
        if intent.stop_loss_inr > 0 and intent.stop_loss_inr > max_sl_per_trade:
            violations.append(
                f"Strategy stop-loss {intent.stop_loss_inr:.2f} INR exceeds per-trade SL cap {max_sl_per_trade:.2f} INR."
            )

        for leg in intent.legs:
            if leg.quantity <= 0 or leg.quantity % leg.contract.lot_size != 0:
                violations.append(
                    f"Invalid quantity {leg.quantity} for lot size {leg.contract.lot_size} on {leg.contract.tradingsymbol}."
                )
            lots = leg.quantity // max(1, leg.contract.lot_size)
            if lots > self.cfg.risk.max_lots_per_trade:
                violations.append(
                    f"Leg {leg.contract.tradingsymbol} requests {lots} lots > max {self.cfg.risk.max_lots_per_trade}."
                )
            if leg.estimated_notional > self.cfg.risk.max_order_value_inr:
                violations.append(
                    f"Leg {leg.contract.tradingsymbol} notional {leg.estimated_notional:.2f} > cap {self.cfg.risk.max_order_value_inr:.2f}."
                )
            if leg.order_type == OrderType.LIMIT and leg.limit_price <= 0:
                violations.append(f"LIMIT leg {leg.contract.tradingsymbol} missing positive limit_price.")

            if chain is not None:
                quote = chain.get_quote_for_contract(leg.contract)
                if quote is None:
                    violations.append(f"No live quote found for {leg.contract.tradingsymbol}.")
                else:
                    abs_spread = max(0.0, quote.ask - quote.bid) if (quote.bid > 0 and quote.ask > 0) else 0.0
                    if quote.spread_pct > self.cfg.risk.max_bid_ask_spread_pct and abs_spread > 0.50:
                        violations.append(
                            f"Illiquid contract {leg.contract.tradingsymbol}: spread {quote.spread_pct:.2f}% (INR {abs_spread:.2f}) > {self.cfg.risk.max_bid_ask_spread_pct:.2f}%."
                        )

        return RiskCheckResult(allowed=len(violations) == 0, violations=violations)

    def record_submitted(self, order_count: int, now: datetime) -> None:
        self.rate_limiter.record(order_count, now.timestamp())
