"""Post-Pullback Stabilization & IV-Crush Bull Put Credit Spread (NRML, 2-leg defined risk).

Targets one of the clearest structural effects in Indian index options:
1. After a short-term pullback (`RSI(3) <= rsi_entry_threshold` or 2-3 day dip below 5-day SMA)
   inside a non-crash macro structure (`close >= SMA_50 * min_sma50_ratio`), put skew inflates.
2. Waits for intraday stabilization (`bar.close > bar.open` and `bar.close >= bar.vwap`).
3. Sells a 2-leg defined-risk OTM **Bull Put Credit Spread** (protective BUY wing first,
   then SELL ~0.25 delta PE) to capture delta rebound + put IV crush + theta with half the
   brokerage of a 4-leg condor.
4. Enforces VIX regime gate, optional pre-weekend exit, hard target, and hard stop-loss.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from autotrader.models import (
    IntentAction,
    LegRole,
    MultiLegIntent,
    OpenStructure,
    OptionChain,
    OptionType,
    OrderLeg,
    OrderType,
    ProductType,
    Side,
    UnderlyingBar,
)
from autotrader.risk.regime import VIXRegimeFilter
from autotrader.strategies.base import (
    BaseOptionsStrategy,
    make_client_tag,
    parse_hhmm,
    protective_limit_price,
)


class VIXCrushPutSpreadStrategy(BaseOptionsStrategy):
    name = "vix_crush_put_spread"
    holds_overnight = True
    description = (
        "Defined-risk 2-leg Bull Put Credit Spread entered on post-pullback stabilization "
        "(oversold short-term RSI + elevated put skew), gated by VIX regime and macro support."
    )

    def __init__(self, **kwargs: Any) -> None:
        kwargs["product"] = ProductType.NRML
        super().__init__(**kwargs)
        self.short_delta = float(self.params.get("short_delta", 0.25))
        self.wing_width_points = float(self.params.get("wing_width_points", 200.0))
        self.rsi_period = int(self.params.get("rsi_period", 3))
        self.rsi_threshold = float(self.params.get("rsi_threshold", 30.0))
        self.min_sma50_ratio = float(self.params.get("min_sma50_ratio", 0.96))
        self.min_vix = float(self.params.get("min_vix", 0.11))
        self.max_vix = float(self.params.get("max_vix", 0.25))
        self.min_dte_days = float(self.params.get("min_dte_days", 1.5))
        self.max_dte_days = float(self.params.get("max_dte_days", 9.0))
        self.target_profit_pct = float(self.params.get("target_profit_pct", 0.60))
        self.stop_loss_multiple = float(self.params.get("stop_loss_multiple", 1.5))
        self.exit_before_weekend = bool(self.params.get("exit_before_weekend", True))
        self.expiry_exit_time = parse_hhmm(str(self.params.get("expiry_exit_time", "14:15")))
        self.weekend_exit_time = parse_hhmm(str(self.params.get("weekend_exit_time", "14:15")))

        self._vix_filter = VIXRegimeFilter(
            min_vix=self.min_vix,
            max_vix=self.max_vix,
            max_vix_spike_ratio=float(self.params.get("max_vix_spike_ratio", 1.20)),
        )
        self._daily_closes: list[float] = []
        self._last_day: date | None = None
        self._last_bar_close: float | None = None
        self._traded_expiries: set[date] = set()

    def reset_session(self) -> None:
        pass

    def warmup(self, daily_bars: list[UnderlyingBar]) -> None:
        for b in daily_bars:
            d = b.timestamp.date()
            if b.iv > 0:
                self._vix_filter.update(d, b.iv)
            self._daily_closes.append(b.close)
            self._last_day = d
        if len(self._daily_closes) > 120:
            self._daily_closes = self._daily_closes[-120:]
        self._last_bar_close = None

    def on_entry_filled(self, structure: OpenStructure) -> None:
        self._traded_expiries.add(structure.expiry)

    def export_state(self) -> dict[str, Any]:
        return {"traded_expiries": [e.isoformat() for e in sorted(self._traded_expiries)][-20:]}

    def restore_state(self, state: dict[str, Any]) -> None:
        for raw in state.get("traded_expiries", []):
            try:
                self._traded_expiries.add(date.fromisoformat(str(raw)))
            except ValueError:
                continue

    def _update_daily_history(self, bar: UnderlyingBar) -> None:
        bar_day = bar.timestamp.date()
        self._vix_filter.update(bar_day, bar.iv)
        if self._last_day is not None and bar_day != self._last_day and self._last_bar_close is not None:
            self._daily_closes.append(self._last_bar_close)
            if len(self._daily_closes) > 120:
                self._daily_closes = self._daily_closes[-120:]
        self._last_day = bar_day
        self._last_bar_close = bar.close

    def _rsi(self, period: int) -> float | None:
        if len(self._daily_closes) < period + 1:
            return None
        diffs = [
            self._daily_closes[i] - self._daily_closes[i - 1]
            for i in range(len(self._daily_closes) - period, len(self._daily_closes))
        ]
        gains = sum(d for d in diffs if d > 0) / period
        losses = sum(-d for d in diffs if d < 0) / period
        if losses <= 1e-9:
            return 100.0
        rs = gains / losses
        return 100.0 - (100.0 / (1.0 + rs))

    def _sma(self, period: int) -> float | None:
        if len(self._daily_closes) < period:
            return None
        return sum(self._daily_closes[-period:]) / period

    def evaluate(
        self,
        bar: UnderlyingBar,
        chain: OptionChain,
        open_structures: list[OpenStructure],
    ) -> list[MultiLegIntent]:
        self._update_daily_history(bar)
        intents: list[MultiLegIntent] = []

        t_hhmm = chain.timestamp.time().replace(second=0, microsecond=0)
        weekday = chain.timestamp.weekday()

        # 1. Manage open position
        my_open = [s for s in open_structures if s.strategy_name == self.name]
        for structure in my_open:
            mtm = structure.mark_to_market(chain)
            is_expiry_day = chain.timestamp.date() >= structure.expiry
            if is_expiry_day and t_hhmm >= self.expiry_exit_time:
                intents.append(self.build_exit_intent(structure, chain, "EXPIRY_DAY_EXIT"))
            elif self.exit_before_weekend and weekday == 4 and t_hhmm >= self.weekend_exit_time:
                intents.append(self.build_exit_intent(structure, chain, "PRE_WEEKEND_EXIT"))
            elif structure.target_pnl_inr > 0 and mtm >= structure.target_pnl_inr:
                intents.append(
                    self.build_exit_intent(structure, chain, f"TARGET_HIT (MTM={mtm:.1f})")
                )
            elif structure.stop_loss_inr > 0 and mtm <= -structure.stop_loss_inr:
                intents.append(
                    self.build_exit_intent(structure, chain, f"STOP_LOSS_HIT (MTM={mtm:.1f})")
                )

        if my_open or chain.expiry in self._traded_expiries:
            return intents
        if self.exit_before_weekend and weekday == 4:
            return intents
        if not self.in_entry_window(chain.timestamp):
            return intents

        dte = chain.dte_days()
        if not (self.min_dte_days <= dte <= self.max_dte_days):
            return intents

        vix_check = self._vix_filter.check_short_vol_entry(bar.iv)
        if not vix_check.allowed:
            return intents

        rsi = self._rsi(self.rsi_period)
        sma50 = self._sma(50) or self._sma(20)
        if rsi is None or sma50 is None:
            return intents

        # Oversold pullback inside healthy macro support + intraday stabilization bar
        oversold = rsi <= self.rsi_threshold
        macro_ok = bar.close >= sma50 * self.min_sma50_ratio
        stabilizing = bar.close > bar.open and (bar.vwap <= 0 or bar.close >= bar.vwap)
        if not (oversold and macro_ok and stabilizing):
            return intents

        short_q = chain.find_by_delta(
            OptionType.PE, self.short_delta, min_ltp=12.0, prefer_round_strikes=True
        )
        if short_q is None:
            return intents
        long_strike = chain.nearest_strike(short_q.contract.strike - self.wing_width_points)
        long_q = chain.get_quote(long_strike, OptionType.PE)
        if long_q is None:
            return intents

        width = short_q.contract.strike - long_q.contract.strike
        if width <= 0:
            return intents

        net_credit = short_q.bid - long_q.ask
        if net_credit < max(14.0, width * 0.12):
            return intents

        qty = self.lots * short_q.contract.lot_size
        max_loss_inr = max(1.0, (width - net_credit) * qty)
        total_credit = net_credit * qty
        target_pnl_inr = total_credit * self.target_profit_pct
        stop_loss_inr = min(max_loss_inr, total_credit * self.stop_loss_multiple)

        legs = [
            OrderLeg(
                contract=long_q.contract,
                side=Side.BUY,
                quantity=qty,
                role=LegRole.HEDGE,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(long_q, Side.BUY, self.limit_buffer_pct),
                client_tag=make_client_tag("VCHDG"),
            ),
            OrderLeg(
                contract=short_q.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_q, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("VCSHT"),
            ),
        ]

        intents.append(
            MultiLegIntent(
                intent_id=f"vcps-{uuid.uuid4().hex[:10]}",
                strategy_name=self.name,
                action=IntentAction.ENTRY,
                legs=legs,
                max_defined_loss_inr=round(max_loss_inr, 2),
                target_pnl_inr=round(target_pnl_inr, 2),
                stop_loss_inr=round(stop_loss_inr, 2),
                reason=(
                    f"VIX-Crush Bull Put (RSI={rsi:.1f}, VIX={bar.iv*100:.1f}%, DTE={dte:.1f}d) "
                    f"SELL {int(short_q.contract.strike)}PE / BUY {int(long_q.contract.strike)}PE "
                    f"(credit ~{net_credit:.1f}/unit)"
                ),
                timestamp=chain.timestamp,
                metadata={"rsi": round(rsi, 2), "net_credit_per_unit": round(net_credit, 2)},
            )
        )
        return intents
