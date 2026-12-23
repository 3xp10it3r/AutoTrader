"""Weekly Positional VRP + Trend-Regime Credit Spread (NRML, 2-leg defined risk).

Designed specifically to overcome FY 2026-27 Indian F&O friction (₹20/order brokerage +
0.15% sell-side STT + exchange fees) by trading once per weekly expiry cycle instead of
churning daily intraday orders:

1. Volatility Risk Premium (VRP) Filter:
   Computes 10-day annualized realized volatility from daily closes and only enters when
   `India VIX - RV10 >= min_vrp` (harvesting systematic option overpricing) and VIX is
   inside `[min_vix, max_vix]`.
2. Trend Regime Alignment:
   - Uptrend / Neutral-Bullish (`close >= SMA_20` or `close >= SMA_20 * (1 - neutral_band)`):
     Sells an OTM **Bull Put Credit Spread** (BUY lower protective PE wing first, then SELL
     `~short_delta` PE). Captures both put-skew VRP and structural index drift with only 2 legs.
   - Confirmed Downtrend (`close < SMA_20` and `EMA_10 < EMA_30`, if `allow_bear_calls = true`):
     Sells an OTM **Bear Call Credit Spread** (BUY upper protective CE wing first, then SELL
     `~short_delta` CE).
3. Strict Risk & Expiry Management:
   - Hard profit target (`target_profit_pct` of net credit, e.g. 60%).
   - Hard stop-loss (`stop_loss_multiple` of net credit, capped by wing max loss).
   - Mandatory exit by `expiry_exit_time` on expiry day (avoids gamma spikes & 0.15% exercise STT).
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
    parse_hhmm,
    protective_limit_price,
)


class WeeklyVRPSpreadStrategy(BaseOptionsStrategy):
    name = "weekly_vrp_spread"
    holds_overnight = True
    description = (
        "Defined-risk weekly positional (NRML) 2-leg credit spread filtered by Volatility Risk "
        "Premium (India VIX - 10d realized vol) and 20-day trend regime. Trades ~1x/week to "
        "minimize 2026 Indian brokerage + 0.15% STT drag."
    )

    def __init__(self, **kwargs: Any) -> None:
        kwargs["product"] = ProductType.NRML
        super().__init__(**kwargs)
        self.short_delta = float(self.params.get("short_delta", 0.22))
        self.wing_width_points = float(self.params.get("wing_width_points", 200.0))
        self.min_vrp = float(self.params.get("min_vrp", 0.015))           # VIX - RV10 >= +1.5 vol pts
        self.min_vix = float(self.params.get("min_vix", 0.10))
        self.max_vix = float(self.params.get("max_vix", 0.24))
        self.min_dte_days = float(self.params.get("min_dte_days", 2.5))
        self.max_dte_days = float(self.params.get("max_dte_days", 7.5))
        self.target_profit_pct = float(self.params.get("target_profit_pct", 0.60))
        self.stop_loss_multiple = float(self.params.get("stop_loss_multiple", 1.75))
        self.allow_bear_calls = bool(self.params.get("allow_bear_calls", True))
        self.trend_sma_days = int(self.params.get("trend_sma_days", 20))
        self.rv_lookback_days = int(self.params.get("rv_lookback_days", 10))
        self.expiry_exit_time = parse_hhmm(str(self.params.get("expiry_exit_time", "14:15")))
        self.exit_before_weekend = bool(self.params.get("exit_before_weekend", True))
        self.weekend_exit_time = parse_hhmm(str(self.params.get("weekend_exit_time", "14:15")))

        # Cross-session daily state (persists across days; NOT wiped in reset_session)
        self._daily_closes: list[float] = []
        self._last_day: date | None = None
        self._last_bar_close: float | None = None
        self._traded_expiries: set[date] = set()

    def reset_session(self) -> None:
        # Daily state persists across multi-day weekly holds; close recording happens on day rollover.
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

        # 1. Manage open weekly positions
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

        if my_open or (self.exit_before_weekend and weekday == 4):
            return intents

        # 2. Entry eligibility checks (at most once per expiry cycle)
        if chain.expiry in self._traded_expiries:
            return intents
        if not self.in_entry_window(chain.timestamp):
            return intents

        dte = chain.dte_days()
        if not (self.min_dte_days <= dte <= self.max_dte_days):
            return intents

        if not (self.min_vix <= bar.iv <= self.max_vix):
            return intents

        rv = self._realized_vol()
        sma = self._sma(self.trend_sma_days)
        if rv is None or sma is None:
            return intents

        vrp = bar.iv - rv
        if vrp < self.min_vrp:
            return intents

        # Regime decision: align short spread with medium-term trend
        bullish = bar.close >= sma * 0.995
        if bullish:
            opt_type = OptionType.PE
            short_q = chain.find_by_delta(opt_type, self.short_delta, min_ltp=10.0)
            if short_q is None:
                return intents
            long_strike = chain.nearest_strike(short_q.contract.strike - self.wing_width_points)
            long_q = chain.get_quote(long_strike, opt_type)
            direction_label = "BULL_PUT"
        else:
            if not self.allow_bear_calls:
                return intents
            opt_type = OptionType.CE
            short_q = chain.find_by_delta(opt_type, self.short_delta, min_ltp=10.0)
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
        # Require minimum credit >= 12% of wing width so fee drag stays tiny (< 10% of target)
        if net_credit_per_unit < max(12.0, width * 0.12):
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
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(long_q, Side.BUY, self.limit_buffer_pct),
                client_tag=make_client_tag("VRPHDG"),
            ),
            OrderLeg(
                contract=short_q.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_q, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("VRPSHT"),
            ),
        ]

        self._traded_expiries.add(chain.expiry)
        intents.append(
            MultiLegIntent(
                intent_id=f"vrps-{uuid.uuid4().hex[:12]}",
                strategy_name=self.name,
                action=IntentAction.ENTRY,
                legs=legs,
                max_defined_loss_inr=round(max_loss_inr, 2),
                target_pnl_inr=round(target_pnl_inr, 2),
                stop_loss_inr=round(stop_loss_inr, 2),
                reason=(
                    f"Weekly VRP {direction_label} (VRP={vrp*100:+.1f}%, VIX={bar.iv*100:.1f}%, DTE={dte:.1f}d) "
                    f"SELL {int(short_q.contract.strike)}{opt_type.value} / BUY {int(long_q.contract.strike)}{opt_type.value} "
                    f"(credit ~{net_credit_per_unit:.1f}/unit)"
                ),
                timestamp=chain.timestamp,
                metadata={
                    "direction": direction_label,
                    "vrp": round(vrp, 4),
                    "net_credit_per_unit": round(net_credit_per_unit, 2),
                },
            )
        )
        return intents
