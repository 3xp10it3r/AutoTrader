"""Baseline Strategy 2: Opening Range Breakout (ORB) Vertical Debit Spread.

Directional momentum template with strictly capped risk:
- Measures the Opening Range (first `orb_minutes` after 09:15 IST)
- On confirmed breakout above ORB high + buffer (with close > VWAP): opens Bull Call Debit Spread
- On confirmed breakdown below ORB low - buffer (with close < VWAP): opens Bear Put Debit Spread
- Buying a vertical spread reduces theta drag & IV crush compared to naked option buying.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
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


class ORBDebitSpreadStrategy(BaseOptionsStrategy):
    name = "orb_debit_spread"
    description = (
        "Defined-risk Opening Range Breakout (ORB) vertical debit spread: enters Bull Call "
        "or Bear Put spread on VWAP-confirmed ORB breakout with capped debit loss."
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.orb_minutes = int(self.params.get("orb_minutes", 15))
        self.spread_width_points = float(self.params.get("spread_width_points", 150.0))
        self.stop_loss_pct = float(self.params.get("stop_loss_pct", 0.35))
        self.target_profit_pct = float(self.params.get("target_profit_pct", 0.65))
        self.min_breakout_buffer_pct = float(self.params.get("min_breakout_buffer_pct", 0.08))
        self._orb_high: float = 0.0
        self._orb_low: float = float("inf")
        self._session_open_ts: datetime | None = None
        self._entered_today = False

    def reset_session(self) -> None:
        self._orb_high = 0.0
        self._orb_low = float("inf")
        self._session_open_ts = None
        self._entered_today = False

    def evaluate(
        self,
        bar: UnderlyingBar,
        chain: OptionChain,
        open_structures: list[OpenStructure],
    ) -> list[MultiLegIntent]:
        intents: list[MultiLegIntent] = []

        if self._session_open_ts is None:
            self._session_open_ts = bar.timestamp

        orb_end = self._session_open_ts + timedelta(minutes=self.orb_minutes)
        if bar.timestamp < orb_end:
            self._orb_high = max(self._orb_high, bar.high)
            self._orb_low = min(self._orb_low, bar.low)
            return intents

        # 1. Manage open positions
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

        if my_open or self._entered_today or self._orb_high <= 0 or self._orb_low == float("inf"):
            return intents
        if not self.in_entry_window(chain.timestamp):
            return intents

        buf = self.min_breakout_buffer_pct / 100.0
        bullish = bar.close > self._orb_high * (1.0 + buf) and (bar.vwap <= 0 or bar.close > bar.vwap)
        bearish = bar.close < self._orb_low * (1.0 - buf) and (bar.vwap <= 0 or bar.close < bar.vwap)
        if not bullish and not bearish:
            return intents

        atm = chain.nearest_strike(chain.spot_price)
        if bullish:
            opt_type = OptionType.CE
            long_q = chain.get_quote(atm, opt_type)
            short_strike = chain.nearest_strike(atm + self.spread_width_points)
            short_q = chain.get_quote(short_strike, opt_type)
            direction_label = "BULL_CALL"
        else:
            opt_type = OptionType.PE
            long_q = chain.get_quote(atm, opt_type)
            short_strike = chain.nearest_strike(atm - self.spread_width_points)
            short_q = chain.get_quote(short_strike, opt_type)
            direction_label = "BEAR_PUT"

        if long_q is None or short_q is None:
            return intents
        width = abs(short_q.contract.strike - long_q.contract.strike)
        if width <= 0:
            return intents

        net_debit_per_unit = long_q.ask - short_q.bid
        if net_debit_per_unit <= 5.0 or net_debit_per_unit >= width * 0.85:
            return intents

        qty = self.lots * long_q.contract.lot_size
        max_loss_inr = net_debit_per_unit * qty
        max_profit_inr = max(1.0, (width - net_debit_per_unit) * qty)
        target_pnl_inr = max_profit_inr * self.target_profit_pct
        stop_loss_inr = max_loss_inr * self.stop_loss_pct

        legs = [
            OrderLeg(
                contract=long_q.contract,
                side=Side.BUY,
                quantity=qty,
                role=LegRole.HEDGE,  # Executed first so the short cap leg always has hedge benefit
                product=self.product,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(long_q, Side.BUY, self.limit_buffer_pct),
                client_tag=make_client_tag("ORBLNG"),
            ),
            OrderLeg(
                contract=short_q.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=self.product,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_q, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("ORBSHT"),
            ),
        ]

        self._entered_today = True
        intents.append(
            MultiLegIntent(
                intent_id=f"orb-{uuid.uuid4().hex[:12]}",
                strategy_name=self.name,
                action=IntentAction.ENTRY,
                legs=legs,
                max_defined_loss_inr=round(max_loss_inr, 2),
                target_pnl_inr=round(target_pnl_inr, 2),
                stop_loss_inr=round(stop_loss_inr, 2),
                reason=(
                    f"ORB {direction_label} spread BUY {int(long_q.contract.strike)}{opt_type.value} "
                    f"/ SELL {int(short_q.contract.strike)}{opt_type.value} "
                    f"(debit ~{net_debit_per_unit:.1f}/unit)"
                ),
                timestamp=chain.timestamp,
                metadata={"direction": direction_label, "net_debit_per_unit": round(net_debit_per_unit, 2)},
            )
        )
        return intents
