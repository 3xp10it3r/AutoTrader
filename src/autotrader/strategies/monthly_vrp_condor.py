"""Monthly Positional (18-35 DTE, 7-DTE exit) VRP Iron Condor (NRML, defined risk).

Classic low-gamma institutional theta/VRP harvesting design:
- Enters monthly expiry contracts with 18-35 DTE when `VIX - RV10 >= min_vrp` and
  `min_vix <= VIX <= max_vix`.
- Places short wings at ~0.16 delta hedged by outer protective wings (`wing_width_points`).
- Exits cleanly at:
    1) Profit target (`target_profit_pct` of net credit, default 50%),
    2) Combined stop-loss (`stop_loss_multiple` of net credit, default 1.5x), OR
    3) Mandatory `exit_dte_days` (default 7 DTE) — NEVER holds short options into expiry-week gamma.
- Only ~10-12 trades/year, slashing 2026 Indian brokerage + 0.15% STT drag by ~5x vs weekly trading.
"""

from __future__ import annotations

import math
import statistics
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
from autotrader.strategies.base import (
    BaseOptionsStrategy,
    make_client_tag,
    protective_limit_price,
)


class MonthlyVRPCondorStrategy(BaseOptionsStrategy):
    name = "monthly_vrp_condor"
    holds_overnight = True
    expiry_cycle = "monthly"
    description = (
        "Defined-risk monthly (18-35 DTE, exit by 7 DTE) VRP Iron Condor: low gamma, "
        "~1 trade/month to minimize 2026 Indian brokerage + 0.15% STT friction."
    )

    def __init__(self, **kwargs: Any) -> None:
        kwargs["product"] = ProductType.NRML
        super().__init__(**kwargs)
        self.short_delta = float(self.params.get("short_delta", 0.16))
        self.wing_width_points = float(self.params.get("wing_width_points", 200.0))
        self.min_vrp = float(self.params.get("min_vrp", 0.01))
        self.min_vix = float(self.params.get("min_vix", 0.10))
        self.max_vix = float(self.params.get("max_vix", 0.26))
        self.min_dte_days = float(self.params.get("min_dte_days", 18.0))
        self.max_dte_days = float(self.params.get("max_dte_days", 38.0))
        self.exit_dte_days = float(self.params.get("exit_dte_days", 7.0))
        self.target_profit_pct = float(self.params.get("target_profit_pct", 0.50))
        self.stop_loss_multiple = float(self.params.get("stop_loss_multiple", 1.5))
        self.rv_lookback_days = int(self.params.get("rv_lookback_days", 10))

        self._daily_closes: list[float] = []
        self._last_day: date | None = None
        self._last_bar_close: float | None = None
        self._traded_expiries: set[date] = set()

    def reset_session(self) -> None:
        pass

    def _update_daily_history(self, bar: UnderlyingBar) -> None:
        bar_day = bar.timestamp.date()
        if self._last_day is not None and bar_day != self._last_day and self._last_bar_close is not None:
            self._daily_closes.append(self._last_bar_close)
            if len(self._daily_closes) > 120:
                self._daily_closes = self._daily_closes[-120:]
        self._last_day = bar_day
        self._last_bar_close = bar.close

    def _realized_vol(self) -> float | None:
        n = self.rv_lookback_days
        if len(self._daily_closes) < n + 1:
            return None
        window = self._daily_closes[-(n + 1):]
        log_rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window)) if window[i - 1] > 0]
        if len(log_rets) < 2:
            return None
        return statistics.pstdev(log_rets) * math.sqrt(252.0)

    def evaluate(
        self,
        bar: UnderlyingBar,
        chain: OptionChain,
        open_structures: list[OpenStructure],
    ) -> list[MultiLegIntent]:
        self._update_daily_history(bar)
        intents: list[MultiLegIntent] = []

        dte = chain.dte_days()
        my_open = [s for s in open_structures if s.strategy_name == self.name]
        for structure in my_open:
            mtm = structure.mark_to_market(chain)
            if dte <= self.exit_dte_days:
                intents.append(self.build_exit_intent(structure, chain, f"DTE_EXIT (DTE={dte:.1f}d)"))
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
        if not self.in_entry_window(chain.timestamp):
            return intents
        if not (self.min_dte_days <= dte <= self.max_dte_days):
            return intents
        if not (self.min_vix <= bar.iv <= self.max_vix):
            return intents

        rv = self._realized_vol()
        if rv is None:
            return intents
        vrp = bar.iv - rv
        if vrp < self.min_vrp:
            return intents

        short_ce = chain.find_by_delta(OptionType.CE, self.short_delta, min_ltp=15.0)
        short_pe = chain.find_by_delta(OptionType.PE, self.short_delta, min_ltp=15.0)
        if short_ce is None or short_pe is None or short_ce.contract.strike <= short_pe.contract.strike:
            return intents

        long_ce_strike = chain.nearest_strike(short_ce.contract.strike + self.wing_width_points)
        long_pe_strike = chain.nearest_strike(short_pe.contract.strike - self.wing_width_points)
        long_ce = chain.get_quote(long_ce_strike, OptionType.CE)
        long_pe = chain.get_quote(long_pe_strike, OptionType.PE)
        if long_ce is None or long_pe is None:
            return intents

        ce_w = long_ce.contract.strike - short_ce.contract.strike
        pe_w = short_pe.contract.strike - long_pe.contract.strike
        if ce_w <= 0 or pe_w <= 0:
            return intents

        net_credit_per_unit = (short_ce.bid + short_pe.bid) - (long_ce.ask + long_pe.ask)
        max_w = max(ce_w, pe_w)
        if net_credit_per_unit < max(25.0, max_w * 0.14):
            return intents

        qty = self.lots * short_ce.contract.lot_size
        max_loss_inr = max(1.0, (max_w - net_credit_per_unit) * qty)
        total_credit_inr = net_credit_per_unit * qty
        target_pnl_inr = total_credit_inr * self.target_profit_pct
        stop_loss_inr = min(max_loss_inr, total_credit_inr * self.stop_loss_multiple)

        legs = [
            OrderLeg(
                contract=long_ce.contract,
                side=Side.BUY,
                quantity=qty,
                role=LegRole.HEDGE,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(long_ce, Side.BUY, self.limit_buffer_pct),
                client_tag=make_client_tag("MICHC"),
            ),
            OrderLeg(
                contract=long_pe.contract,
                side=Side.BUY,
                quantity=qty,
                role=LegRole.HEDGE,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(long_pe, Side.BUY, self.limit_buffer_pct),
                client_tag=make_client_tag("MICHP"),
            ),
            OrderLeg(
                contract=short_ce.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_ce, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("MICSC"),
            ),
            OrderLeg(
                contract=short_pe.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_pe, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("MICSP"),
            ),
        ]

        self._traded_expiries.add(chain.expiry)
        intents.append(
            MultiLegIntent(
                intent_id=f"mvrpic-{uuid.uuid4().hex[:10]}",
                strategy_name=self.name,
                action=IntentAction.ENTRY,
                legs=legs,
                max_defined_loss_inr=round(max_loss_inr, 2),
                target_pnl_inr=round(target_pnl_inr, 2),
                stop_loss_inr=round(stop_loss_inr, 2),
                reason=(
                    f"Monthly VRP Condor (VRP={vrp*100:+.1f}%, VIX={bar.iv*100:.1f}%, DTE={dte:.1f}d) "
                    f"short {int(short_pe.contract.strike)}PE/{int(short_ce.contract.strike)}CE "
                    f"(credit ~{net_credit_per_unit:.1f}/unit)"
                ),
                timestamp=chain.timestamp,
                metadata={"vrp": round(vrp, 4), "net_credit_per_unit": round(net_credit_per_unit, 2)},
            )
        )
        return intents
