"""Baseline Strategy 1: Defined-Risk Intraday Iron Condor.

Non-directional theta-harvesting template:
- Sells an OTM Call (~0.16 delta) and OTM Put (~0.16 delta)
- Buys protective OTM Call & Put wings `wing_width_points` further out
- Enforces combined stop-loss, profit target, and pre-close time exit
"""

from __future__ import annotations

import uuid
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
    Side,
    UnderlyingBar,
)
from autotrader.strategies.base import (
    BaseOptionsStrategy,
    make_client_tag,
    protective_limit_price,
)


class IronCondorStrategy(BaseOptionsStrategy):
    name = "iron_condor"
    description = (
        "Defined-risk non-directional Iron Condor: short delta-targeted OTM strangle "
        "hedged with protective outer wings, combined SL, target profit, and 15:12 IST square-off."
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.short_delta = float(self.params.get("short_delta", 0.16))
        self.wing_width_points = float(self.params.get("wing_width_points", 250.0))
        self.stop_loss_multiple = float(self.params.get("stop_loss_multiple", 1.6))
        self.target_profit_pct = float(self.params.get("target_profit_pct", 0.45))
        self.min_dte_days = float(self.params.get("min_dte_days", 0.2))
        self.max_iv_entry = float(self.params.get("max_iv_entry", 0.35))
        self._entered_today = False

    def reset_session(self) -> None:
        self._entered_today = False

    def evaluate(
        self,
        bar: UnderlyingBar,
        chain: OptionChain,
        open_structures: list[OpenStructure],
    ) -> list[MultiLegIntent]:
        intents: list[MultiLegIntent] = []

        # 1. Manage open positions first
        my_open = [s for s in open_structures if s.strategy_name == self.name]
        for structure in my_open:
            mtm = structure.mark_to_market(chain)
            if self.should_time_square_off(chain.timestamp):
                intents.append(self.build_exit_intent(structure, chain, "TIME_SQUARE_OFF"))
            elif structure.target_pnl_inr > 0 and mtm >= structure.target_pnl_inr:
                intents.append(
                    self.build_exit_intent(structure, chain, f"TARGET_HIT (MTM={mtm:.1f})")
                )
            elif structure.stop_loss_inr > 0 and mtm <= -structure.stop_loss_inr:
                intents.append(
                    self.build_exit_intent(structure, chain, f"STOP_LOSS_HIT (MTM={mtm:.1f})")
                )

        if my_open or self._entered_today:
            return intents

        # 2. Entry checks
        if not self.in_entry_window(chain.timestamp):
            return intents
        if chain.dte_days() < self.min_dte_days:
            return intents
        if bar.iv > self.max_iv_entry:
            return intents

        short_ce = chain.find_by_delta(OptionType.CE, self.short_delta, min_ltp=5.0)
        short_pe = chain.find_by_delta(OptionType.PE, self.short_delta, min_ltp=5.0)
        if short_ce is None or short_pe is None:
            return intents
        if short_ce.contract.strike <= short_pe.contract.strike:
            return intents

        long_ce_strike = chain.nearest_strike(short_ce.contract.strike + self.wing_width_points)
        long_pe_strike = chain.nearest_strike(short_pe.contract.strike - self.wing_width_points)
        long_ce = chain.get_quote(long_ce_strike, OptionType.CE)
        long_pe = chain.get_quote(long_pe_strike, OptionType.PE)
        if long_ce is None or long_pe is None:
            return intents

        ce_width = long_ce.contract.strike - short_ce.contract.strike
        pe_width = short_pe.contract.strike - long_pe.contract.strike
        if ce_width <= 0 or pe_width <= 0:
            return intents

        qty = self.lots * short_ce.contract.lot_size
        net_credit_per_unit = (short_ce.bid + short_pe.bid) - (long_ce.ask + long_pe.ask)
        if net_credit_per_unit <= 2.0:
            return intents

        max_wing_width = max(ce_width, pe_width)
        max_loss_inr = max(1.0, (max_wing_width - net_credit_per_unit) * qty)
        total_credit_inr = net_credit_per_unit * qty
        target_pnl_inr = total_credit_inr * self.target_profit_pct
        stop_loss_inr = min(max_loss_inr, total_credit_inr * self.stop_loss_multiple)

        legs = [
            OrderLeg(
                contract=long_ce.contract,
                side=Side.BUY,
                quantity=qty,
                role=LegRole.HEDGE,
                product=self.product,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(long_ce, Side.BUY, self.limit_buffer_pct),
                client_tag=make_client_tag("ICHCE"),
            ),
            OrderLeg(
                contract=long_pe.contract,
                side=Side.BUY,
                quantity=qty,
                role=LegRole.HEDGE,
                product=self.product,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(long_pe, Side.BUY, self.limit_buffer_pct),
                client_tag=make_client_tag("ICHPE"),
            ),
            OrderLeg(
                contract=short_ce.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=self.product,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_ce, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("ICSCE"),
            ),
            OrderLeg(
                contract=short_pe.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=self.product,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_pe, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("ICSPE"),
            ),
        ]

        self._entered_today = True
        intents.append(
            MultiLegIntent(
                intent_id=f"ic-{uuid.uuid4().hex[:12]}",
                strategy_name=self.name,
                action=IntentAction.ENTRY,
                legs=legs,
                max_defined_loss_inr=round(max_loss_inr, 2),
                target_pnl_inr=round(target_pnl_inr, 2),
                stop_loss_inr=round(stop_loss_inr, 2),
                reason=(
                    f"Iron Condor short {int(short_pe.contract.strike)}PE/{int(short_ce.contract.strike)}CE "
                    f"hedged {int(long_pe.contract.strike)}PE/{int(long_ce.contract.strike)}CE "
                    f"(net credit ~{net_credit_per_unit:.1f}/unit)"
                ),
                timestamp=chain.timestamp,
                metadata={"net_credit_per_unit": round(net_credit_per_unit, 2)},
            )
        )
        return intents
