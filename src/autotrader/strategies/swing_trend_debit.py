"""Multi-Day Swing Trend Vertical Debit Spread (NRML, positive convexity, capped risk).

Complements short-volatility VRP strategies by buying vertical spreads when:
1. Implied volatility is affordable (`min_vix <= India VIX <= max_vix`, e.g., <= 18%).
2. Clean multi-day trend alignment on daily closes:
   - Bullish breakout: `close > max(recent high_lookback closes)` AND `EMA_fast > EMA_slow`
     -> BUY ATM Call + SELL ATM+`spread_width_points` Call (Bull Call Spread).
   - Bearish breakdown (if `allow_bear_puts = true`): `close < min(recent low_lookback closes)`
     AND `EMA_fast < EMA_slow` -> BUY ATM Put + SELL ATM-`spread_width_points` Put.
3. Strictly capped loss at net debit paid (no overnight gap blow-up beyond debit!) with
   `target_profit_pct` profit take, `stop_loss_pct` stop, and expiry-day pre-close exit.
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
from autotrader.strategies.base import (
    BaseOptionsStrategy,
    make_client_tag,
    parse_hhmm,
    protective_limit_price,
)


class SwingTrendDebitStrategy(BaseOptionsStrategy):
    name = "swing_trend_debit"
    holds_overnight = True
    description = (
        "Defined-risk multi-day (NRML) vertical debit spread on daily breakout + EMA trend "
        "alignment when India VIX is affordable. Positive convexity with loss strictly capped at debit."
    )

    def __init__(self, **kwargs: Any) -> None:
        kwargs["product"] = ProductType.NRML
        super().__init__(**kwargs)
        self.breakout_days = int(self.params.get("breakout_days", 10))
        self.ema_fast_days = int(self.params.get("ema_fast_days", 10))
        self.ema_slow_days = int(self.params.get("ema_slow_days", 25))
        self.spread_width_points = float(self.params.get("spread_width_points", 200.0))
        self.max_vix = float(self.params.get("max_vix", 0.19))
        self.min_dte_days = float(self.params.get("min_dte_days", 2.5))
        self.target_profit_pct = float(self.params.get("target_profit_pct", 0.65))
        self.stop_loss_pct = float(self.params.get("stop_loss_pct", 0.45))
        self.allow_bear_puts = bool(self.params.get("allow_bear_puts", True))
        self.expiry_exit_time = parse_hhmm(str(self.params.get("expiry_exit_time", "14:15")))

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

    def _ema(self, period: int) -> float | None:
        if len(self._daily_closes) < period:
            return None
        k = 2.0 / (period + 1)
        val = sum(self._daily_closes[:period]) / period
        for px in self._daily_closes[period:]:
            val = px * k + val * (1.0 - k)
        return val

    def evaluate(
        self,
        bar: UnderlyingBar,
        chain: OptionChain,
        open_structures: list[OpenStructure],
    ) -> list[MultiLegIntent]:
        self._update_daily_history(bar)
        intents: list[MultiLegIntent] = []

        t_hhmm = chain.timestamp.time().replace(second=0, microsecond=0)
        my_open = [s for s in open_structures if s.strategy_name == self.name]
        for structure in my_open:
            mtm = structure.mark_to_market(chain)
            is_expiry_day = chain.timestamp.date() >= structure.expiry
            if is_expiry_day and t_hhmm >= self.expiry_exit_time:
                intents.append(self.build_exit_intent(structure, chain, "EXPIRY_DAY_EXIT"))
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
        if chain.dte_days() < self.min_dte_days or bar.iv > self.max_vix:
            return intents
        if len(self._daily_closes) < max(self.breakout_days, self.ema_slow_days):
            return intents

        ema_fast = self._ema(self.ema_fast_days)
        ema_slow = self._ema(self.ema_slow_days)
        if ema_fast is None or ema_slow is None:
            return intents

        recent = self._daily_closes[-self.breakout_days:]
        bullish = bar.close > max(recent) and ema_fast > ema_slow
        bearish = self.allow_bear_puts and bar.close < min(recent) and ema_fast < ema_slow
        if not bullish and not bearish:
            return intents

        atm = chain.nearest_strike(chain.spot_price)
        if bullish:
            opt_type = OptionType.CE
            long_q = chain.get_quote(atm, opt_type)
            short_q = chain.get_quote(chain.nearest_strike(atm + self.spread_width_points), opt_type)
            label = "BULL_CALL"
        else:
            opt_type = OptionType.PE
            long_q = chain.get_quote(atm, opt_type)
            short_q = chain.get_quote(chain.nearest_strike(atm - self.spread_width_points), opt_type)
            label = "BEAR_PUT"

        if long_q is None or short_q is None:
            return intents
        width = abs(short_q.contract.strike - long_q.contract.strike)
        if width <= 0:
            return intents

        net_debit = long_q.ask - short_q.bid
        if net_debit <= 15.0 or net_debit >= width * 0.65:
            return intents

        qty = self.lots * long_q.contract.lot_size
        max_loss_inr = net_debit * qty
        max_profit_inr = max(1.0, (width - net_debit) * qty)
        target_pnl_inr = max_profit_inr * self.target_profit_pct
        stop_loss_inr = max_loss_inr * self.stop_loss_pct

        legs = [
            OrderLeg(
                contract=long_q.contract,
                side=Side.BUY,
                quantity=qty,
                role=LegRole.HEDGE,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(long_q, Side.BUY, self.limit_buffer_pct),
                client_tag=make_client_tag("SWDLNG"),
            ),
            OrderLeg(
                contract=short_q.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_q, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("SWDSHT"),
            ),
        ]

        self._traded_expiries.add(chain.expiry)
        intents.append(
            MultiLegIntent(
                intent_id=f"swd-{uuid.uuid4().hex[:12]}",
                strategy_name=self.name,
                action=IntentAction.ENTRY,
                legs=legs,
                max_defined_loss_inr=round(max_loss_inr, 2),
                target_pnl_inr=round(target_pnl_inr, 2),
                stop_loss_inr=round(stop_loss_inr, 2),
                reason=(
                    f"Swing {label} breakout (VIX={bar.iv*100:.1f}%) "
                    f"BUY {int(long_q.contract.strike)}{opt_type.value} / SELL {int(short_q.contract.strike)}{opt_type.value} "
                    f"(debit ~{net_debit:.1f}/unit)"
                ),
                timestamp=chain.timestamp,
                metadata={"direction": label, "net_debit_per_unit": round(net_debit, 2)},
            )
        )
        return intents
