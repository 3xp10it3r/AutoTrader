"""Baseline Strategy 3: Trend-Filtered VWAP Pullback Credit Spread.

Combines directional bias (EMA fast/slow + VWAP) with theta decay:
- Uptrend (`ema_fast > ema_slow` and `close > vwap`): sells OTM Bull Put Credit Spread
- Downtrend (`ema_fast < ema_slow` and `close < vwap`): sells OTM Bear Call Credit Spread
- Always hedged with a protective wing (`LegRole.HEDGE`) and closes on trend reversal or SL/target.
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


class VWAPCreditSpreadStrategy(BaseOptionsStrategy):
    name = "vwap_credit_spread"
    description = (
        "Defined-risk trend-aligned credit spread: uses fast/slow EMA + VWAP filter to sell "
        "a hedged Bull Put or Bear Call credit spread with automatic trend-flip exit."
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.ema_fast_period = int(self.params.get("ema_fast", 9))
        self.ema_slow_period = int(self.params.get("ema_slow", 21))
        self.short_delta = float(self.params.get("short_delta", 0.22))
        self.wing_width_points = float(self.params.get("wing_width_points", 200.0))
        self.stop_loss_multiple = float(self.params.get("stop_loss_multiple", 1.5))
        self.target_profit_pct = float(self.params.get("target_profit_pct", 0.50))
        self._ema_fast: float | None = None
        self._ema_slow: float | None = None
        self._bars_seen = 0
        self._entries_today = 0

    def reset_session(self) -> None:
        self._ema_fast = None
        self._ema_slow = None
        self._bars_seen = 0
        self._entries_today = 0

    def _update_emas(self, close: float) -> None:
        self._bars_seen += 1
        if self._ema_fast is None or self._ema_slow is None:
            self._ema_fast = close
            self._ema_slow = close
            return
        k_fast = 2.0 / (self.ema_fast_period + 1)
        k_slow = 2.0 / (self.ema_slow_period + 1)
        self._ema_fast = close * k_fast + self._ema_fast * (1.0 - k_fast)
        self._ema_slow = close * k_slow + self._ema_slow * (1.0 - k_slow)

    def evaluate(
        self,
        bar: UnderlyingBar,
        chain: OptionChain,
        open_structures: list[OpenStructure],
    ) -> list[MultiLegIntent]:
        self._update_emas(bar.close)
        intents: list[MultiLegIntent] = []

        assert self._ema_fast is not None and self._ema_slow is not None
        uptrend = self._ema_fast > self._ema_slow and (bar.vwap <= 0 or bar.close > bar.vwap)
        downtrend = self._ema_fast < self._ema_slow and (bar.vwap <= 0 or bar.close < bar.vwap)

        # 1. Manage open positions
        my_open = [s for s in open_structures if s.strategy_name == self.name]
        for structure in my_open:
            mtm = structure.mark_to_market(chain)
            direction = structure.metadata.get("direction")
            trend_flipped = (direction == "BULL_PUT" and downtrend) or (
                direction == "BEAR_CALL" and uptrend
            )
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
            elif trend_flipped:
                intents.append(
                    self.build_exit_intent(structure, chain, f"TREND_FLIP (MTM={mtm:.1f})")
                )

        if my_open or self._entries_today >= 2 or self._bars_seen < 6:
            return intents
        if not self.in_entry_window(chain.timestamp):
            return intents
        if not uptrend and not downtrend:
            return intents

        if uptrend:
            opt_type = OptionType.PE
            short_q = chain.find_by_delta(opt_type, self.short_delta, min_ltp=6.0)
            if short_q is None:
                return intents
            long_strike = chain.nearest_strike(short_q.contract.strike - self.wing_width_points)
            long_q = chain.get_quote(long_strike, opt_type)
            direction_label = "BULL_PUT"
        else:
            opt_type = OptionType.CE
            short_q = chain.find_by_delta(opt_type, self.short_delta, min_ltp=6.0)
            if short_q is None:
                return intents
            long_strike = chain.nearest_strike(short_q.contract.strike + self.wing_width_points)
            long_q = chain.get_quote(long_strike, opt_type)
            direction_label = "BEAR_CALL"

        if long_q is None:
            return intents
        width = abs(short_q.contract.strike - long_q.contract.strike)
        if width <= 0:
            return intents

        net_credit_per_unit = short_q.bid - long_q.ask
        if net_credit_per_unit <= 3.0:
            return intents

        qty = self.lots * short_q.contract.lot_size
        max_loss_inr = max(1.0, (width - net_credit_per_unit) * qty)
        total_credit_inr = net_credit_per_unit * qty
        target_pnl_inr = total_credit_inr * self.target_profit_pct
        stop_loss_inr = min(max_loss_inr, total_credit_inr * self.stop_loss_multiple)

        legs = [
            OrderLeg(
                contract=long_q.contract,
                side=Side.BUY,
                quantity=qty,
                role=LegRole.HEDGE,
                product=self.product,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(long_q, Side.BUY, self.limit_buffer_pct),
                client_tag=make_client_tag("VWPHDG"),
            ),
            OrderLeg(
                contract=short_q.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=self.product,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_q, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("VWPSHT"),
            ),
        ]

        self._entries_today += 1
        intents.append(
            MultiLegIntent(
                intent_id=f"vwp-{uuid.uuid4().hex[:12]}",
                strategy_name=self.name,
                action=IntentAction.ENTRY,
                legs=legs,
                max_defined_loss_inr=round(max_loss_inr, 2),
                target_pnl_inr=round(target_pnl_inr, 2),
                stop_loss_inr=round(stop_loss_inr, 2),
                reason=(
                    f"VWAP {direction_label} SELL {int(short_q.contract.strike)}{opt_type.value} "
                    f"/ BUY {int(long_q.contract.strike)}{opt_type.value} "
                    f"(credit ~{net_credit_per_unit:.1f}/unit)"
                ),
                timestamp=chain.timestamp,
                metadata={"direction": direction_label, "net_credit_per_unit": round(net_credit_per_unit, 2)},
            )
        )
        return intents
