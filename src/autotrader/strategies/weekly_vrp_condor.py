"""Weekly Positional VRP Iron Condor (NRML, 4-leg defined risk).

Enters once per weekly expiry cycle ONLY when:
1. Strong positive Volatility Risk Premium (`VIX - RV10 >= min_vrp`)
2. Calm, non-trending underlying (`abs(close - SMA_20) / SMA_20 <= max_trend_dist_pct`)
3. Safe VIX band (`min_vix <= VIX <= max_vix`)

Uses protective outer wings, 55% profit target, 1.5x credit stop-loss, and expiry-day exit.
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
from autotrader.risk.regime import VIXRegimeFilter
from autotrader.strategies.base import (
    BaseOptionsStrategy,
    make_client_tag,
    parse_hhmm,
    protective_limit_price,
)


class WeeklyVRPCondorStrategy(BaseOptionsStrategy):
    name = "weekly_vrp_condor"
    holds_overnight = True
    description = (
        "Defined-risk weekly positional (NRML) Iron Condor filtered by Volatility Risk "
        "Premium (VIX - RV10) and range-bound regime around the 20-day SMA."
    )

    def __init__(self, **kwargs: Any) -> None:
        kwargs["product"] = ProductType.NRML
        super().__init__(**kwargs)
        self.short_delta = float(self.params.get("short_delta", 0.16))
        self.wing_width_points = float(self.params.get("wing_width_points", 200.0))
        self.min_vrp = float(self.params.get("min_vrp", 0.02))
        self.min_vix = float(self.params.get("min_vix", 0.10))
        self.max_vix = float(self.params.get("max_vix", 0.24))
        self.max_trend_dist_pct = float(self.params.get("max_trend_dist_pct", 0.025))
        self.min_dte_days = float(self.params.get("min_dte_days", 2.5))
        self.max_dte_days = float(self.params.get("max_dte_days", 7.5))
        self.target_profit_pct = float(self.params.get("target_profit_pct", 0.55))
        self.stop_loss_multiple = float(self.params.get("stop_loss_multiple", 1.5))
        self.trend_sma_days = int(self.params.get("trend_sma_days", 20))
        self.rv_lookback_days = int(self.params.get("rv_lookback_days", 10))
        self.expiry_exit_time = parse_hhmm(str(self.params.get("expiry_exit_time", "14:15")))
        self.exit_before_weekend = bool(self.params.get("exit_before_weekend", True))
        self.weekend_exit_time = parse_hhmm(str(self.params.get("weekend_exit_time", "14:15")))
        # Pre-expiry mode enters ~1 trading day before expiry (0.7..1.6 DTE):
        # Mon morning for NIFTY (Tue expiry), Wed morning for SENSEX (Thu expiry) — zero weekend gap risk.
        self.pre_expiry_only = bool(self.params.get("pre_expiry_only", True))

        self._vix_filter = VIXRegimeFilter(
            min_vix=self.min_vix,
            max_vix=self.max_vix,
            max_vix_spike_ratio=float(self.params.get("max_vix_spike_ratio", 1.15)),
        )
        self.prefer_round_strikes = bool(self.params.get("prefer_round_strikes", True))
        self.round_step = float(self.params.get("round_step", 100.0))
        self.leg_sl_pct = float(self.params.get("leg_sl_pct", 0.0))  # Optional leg-wise SL (e.g. 0.50 = +50%)
        self._daily_ohlc: list[Any] = []
        self._last_day: date | None = None
        self._cur_day_ohlc: list[float] | None = None
        self._traded_slots: set[tuple[date, str]] = set()

    def reset_session(self) -> None:
        pass

    def warmup(self, daily_bars: list[UnderlyingBar]) -> None:
        from autotrader.pricing.volatility import DailyOHLC

        for b in daily_bars:
            d = b.timestamp.date()
            if b.iv > 0:
                self._vix_filter.update(d, b.iv)
            self._daily_ohlc.append(DailyOHLC(open=b.open, high=b.high, low=b.low, close=b.close))
            self._last_day = d
        if len(self._daily_ohlc) > 120:
            self._daily_ohlc = self._daily_ohlc[-120:]
        self._cur_day_ohlc = None

    def on_entry_filled(self, structure: OpenStructure) -> None:
        slot = str(structure.metadata.get("slot", "MAIN"))
        self._traded_slots.add((structure.expiry, slot))

    def export_state(self) -> dict[str, Any]:
        return {
            "traded_slots": [[e.isoformat(), s] for e, s in sorted(self._traded_slots)][-30:],
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        for item in state.get("traded_slots", []):
            if isinstance(item, list) and len(item) == 2:
                try:
                    self._traded_slots.add((date.fromisoformat(str(item[0])), str(item[1])))
                except ValueError:
                    continue

    def _update_daily_history(self, bar: UnderlyingBar) -> None:
        from autotrader.pricing.volatility import DailyOHLC

        bar_day = bar.timestamp.date()
        self._vix_filter.update(bar_day, bar.iv)
        if self._last_day is not None and bar_day != self._last_day and self._cur_day_ohlc is not None:
            o, h, l_px, c = self._cur_day_ohlc
            self._daily_ohlc.append(DailyOHLC(open=o, high=h, low=l_px, close=c))
            if len(self._daily_ohlc) > 120:
                self._daily_ohlc = self._daily_ohlc[-120:]
            self._cur_day_ohlc = [bar.open, bar.high, bar.low, bar.close]
        elif self._cur_day_ohlc is None:
            self._cur_day_ohlc = [bar.open, bar.high, bar.low, bar.close]
        else:
            self._cur_day_ohlc[1] = max(self._cur_day_ohlc[1], bar.high)
            self._cur_day_ohlc[2] = min(self._cur_day_ohlc[2], bar.low)
            self._cur_day_ohlc[3] = bar.close
        self._last_day = bar_day

    def _realized_vol(self) -> float | None:
        from autotrader.pricing.volatility import yang_zhang_rv

        return yang_zhang_rv(self._daily_ohlc, lookback=self.rv_lookback_days)

    def _sma(self, period: int) -> float | None:
        if len(self._daily_ohlc) < period:
            return None
        return sum(b.close for b in self._daily_ohlc[-period:]) / period

    def evaluate(
        self,
        bar: UnderlyingBar,
        chain: OptionChain,
        open_structures: list[OpenStructure],
    ) -> list[MultiLegIntent]:
        self._update_daily_history(bar)
        intents: list[MultiLegIntent] = []

        t_hhmm = chain.timestamp.time().replace(second=0, microsecond=0)
        weekday = chain.timestamp.weekday()  # 0=Mon .. 4=Fri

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
            elif self.leg_sl_pct > 0:
                # Active leg-wise SL: if either short leg spikes by >= leg_sl_pct, flatten & protect
                for leg in structure.legs:
                    if leg.side == Side.SELL and leg.remaining_quantity > 0:
                        if leg.current_price >= leg.entry_price * (1.0 + self.leg_sl_pct):
                            intents.append(
                                self.build_exit_intent(
                                    structure,
                                    chain,
                                    f"LEG_SL_HIT ({leg.contract.tradingsymbol} {leg.entry_price:.1f}->{leg.current_price:.1f})",
                                )
                            )
                            break

        if my_open:
            return intents
        # Never enter fresh short options on Friday if exit_before_weekend is enabled
        if self.exit_before_weekend and weekday == 4:
            return intents
        if not self.in_entry_window(chain.timestamp):
            return intents

        dte = chain.dte_days()
        if self.pre_expiry_only:
            if not (0.7 <= dte <= 1.6):
                return intents
            slot_label = "PRE_EXP"
        else:
            is_pre_exp = 0.7 <= dte <= 1.6
            if not (is_pre_exp or (self.min_dte_days <= dte <= self.max_dte_days)):
                return intents
            slot_label = "PRE_EXP" if is_pre_exp else "MAIN"
        slot_key = (chain.expiry, slot_label)

        if slot_key in self._traded_slots:
            return intents
        if not self._vix_filter.check_short_vol_entry(bar.iv).allowed:
            return intents

        rv = self._realized_vol()
        sma = self._sma(self.trend_sma_days)
        if rv is None or sma is None:
            return intents

        weekly_iv = chain.atm_iv()
        iv_for_vrp = weekly_iv if weekly_iv > 0.03 else bar.iv
        vrp = iv_for_vrp - rv
        if vrp < self.min_vrp:
            return intents
        if abs(bar.close - sma) / sma > self.max_trend_dist_pct:
            return intents

        short_ce = chain.find_by_delta(
            OptionType.CE,
            self.short_delta,
            min_ltp=10.0,
            prefer_round_strikes=self.prefer_round_strikes,
            round_step=self.round_step,
        )
        short_pe = chain.find_by_delta(
            OptionType.PE,
            self.short_delta,
            min_ltp=10.0,
            prefer_round_strikes=self.prefer_round_strikes,
            round_step=self.round_step,
        )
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
        if net_credit_per_unit < max(18.0, max_w * 0.14):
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
                client_tag=make_client_tag("WICHC"),
            ),
            OrderLeg(
                contract=long_pe.contract,
                side=Side.BUY,
                quantity=qty,
                role=LegRole.HEDGE,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(long_pe, Side.BUY, self.limit_buffer_pct),
                client_tag=make_client_tag("WICHP"),
            ),
            OrderLeg(
                contract=short_ce.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_ce, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("WICSC"),
            ),
            OrderLeg(
                contract=short_pe.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_pe, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("WICSP"),
            ),
        ]

        intents.append(
            MultiLegIntent(
                intent_id=f"wvrpic-{uuid.uuid4().hex[:10]}",
                strategy_name=self.name,
                action=IntentAction.ENTRY,
                legs=legs,
                max_defined_loss_inr=round(max_loss_inr, 2),
                target_pnl_inr=round(target_pnl_inr, 2),
                stop_loss_inr=round(stop_loss_inr, 2),
                reason=(
                    f"Weekly VRP Condor (TrueVRP={vrp*100:+.1f}%, B76_IV={iv_for_vrp*100:.1f}%, DTE={dte:.1f}d) "
                    f"short {int(short_pe.contract.strike)}PE/{int(short_ce.contract.strike)}CE "
                    f"(credit ~{net_credit_per_unit:.1f}/unit)"
                ),
                timestamp=chain.timestamp,
                metadata={
                    "slot": slot_label,
                    "vrp": round(vrp, 4),
                    "net_credit_per_unit": round(net_credit_per_unit, 2),
                },
            )
        )
        return intents
