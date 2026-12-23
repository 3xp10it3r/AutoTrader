"""Trend-Pullback Vertical Debit Spread (NRML, 2-leg positive convexity, capped risk).

Exploits cheap/tight short-dated NSE weekly implied volatility:
1. Confirms directional trend on daily closes (`EMA_8 > EMA_21` and `close > SMA_20` for
   uptrend; reversed for downtrend if `allow_bear_puts = true`).
2. Requires affordable implied volatility (`bar.iv <= max_vix`).
3. Enters on trend-aligned momentum continuation (`bar.close > bar.open` and `bar.close > vwap`
   after mild pullback or fresh trend bar), buying an ATM vertical debit spread (2 legs).
4. Capped loss strictly at debit paid; positive convexity benefits from fast directional moves.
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


class TrendPullbackDebitStrategy(BaseOptionsStrategy):
    name = "trend_pullback_debit"
    holds_overnight = True
    description = (
        "Defined-risk 2-leg vertical debit spread (Bull Call / Bear Put) on EMA(8/21)+SMA(20) "
        "trend resumption when weekly IV is cheap. Positive convexity with loss capped at debit."
    )

    def __init__(self, **kwargs: Any) -> None:
        kwargs["product"] = ProductType.NRML
        super().__init__(**kwargs)
        self.ema_fast_days = int(self.params.get("ema_fast_days", 8))
        self.ema_slow_days = int(self.params.get("ema_slow_days", 21))
        self.spread_width_points = float(self.params.get("spread_width_points", 200.0))
        self.max_vix = float(self.params.get("max_vix", 0.19))
        self.min_dte_days = float(self.params.get("min_dte_days", 1.8))
        self.max_dte_days = float(self.params.get("max_dte_days", 8.5))
        self.target_profit_pct = float(self.params.get("target_profit_pct", 0.70))
        self.stop_loss_pct = float(self.params.get("stop_loss_pct", 0.42))
        self.allow_bear_puts = bool(self.params.get("allow_bear_puts", True))
        self.require_pullback = bool(self.params.get("require_pullback", True))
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

        dte = chain.dte_days()
        if not (self.min_dte_days <= dte <= self.max_dte_days):
            return intents
        if bar.iv > self.max_vix:
            return intents
        if len(self._daily_closes) < max(self.ema_slow_days, 20):
            return intents

        ema_f = self._ema(self.ema_fast_days)
        ema_s = self._ema(self.ema_slow_days)
        sma20 = sum(self._daily_closes[-20:]) / 20.0
        if ema_f is None or ema_s is None:
            return intents

        prev_close = self._daily_closes[-1]
        prev2_close = self._daily_closes[-2]

        # Bullish trend + either mild dip resumption or clean trend bar above VWAP
        bull_trend = ema_f > ema_s and bar.close > sma20
        bear_trend = self.allow_bear_puts and ema_f < ema_s and bar.close < sma20

        if self.require_pullback:
            bull_trigger = bull_trend and (prev_close <= prev2_close * 1.002) and bar.close > bar.open and (bar.vwap <= 0 or bar.close >= bar.vwap)
            bear_trigger = bear_trend and (prev_close >= prev2_close * 0.998) and bar.close < bar.open and (bar.vwap <= 0 or bar.close <= bar.vwap)
        else:
            bull_trigger = bull_trend and bar.close > bar.open and (bar.vwap <= 0 or bar.close >= bar.vwap)
            bear_trigger = bear_trend and bar.close < bar.open and (bar.vwap <= 0 or bar.close <= bar.vwap)

        if not bull_trigger and not bear_trigger:
            return intents

        atm = chain.nearest_strike(chain.spot_price)
        if bull_trigger:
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
        if net_debit <= 20.0 or net_debit >= width * 0.62:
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
                client_tag=make_client_tag("TPDLNG"),
            ),
            OrderLeg(
                contract=short_q.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_q, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("TPDSHT"),
            ),
        ]

        self._traded_expiries.add(chain.expiry)
        intents.append(
            MultiLegIntent(
                intent_id=f"tpd-{uuid.uuid4().hex[:12]}",
                strategy_name=self.name,
                action=IntentAction.ENTRY,
                legs=legs,
                max_defined_loss_inr=round(max_loss_inr, 2),
                target_pnl_inr=round(target_pnl_inr, 2),
                stop_loss_inr=round(stop_loss_inr, 2),
                reason=(
                    f"Trend Pullback {label} (VIX={bar.iv*100:.1f}%, DTE={dte:.1f}d) "
                    f"BUY {int(long_q.contract.strike)}{opt_type.value} / SELL {int(short_q.contract.strike)}{opt_type.value} "
                    f"(debit ~{net_debit:.1f}/unit)"
                ),
                timestamp=chain.timestamp,
                metadata={"direction": label, "net_debit_per_unit": round(net_debit, 2)},
            )
        )
        return intents
