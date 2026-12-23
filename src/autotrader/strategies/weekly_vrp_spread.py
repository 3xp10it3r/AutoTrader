"""Weekly Positional VRP + Trend-Regime Credit Spread v2 (NRML, 2-leg defined risk).

Upgrades from audit & 2026 NIFTY research:
1. **Yang-Zhang (2000) OHLC Realized Volatility** instead of Close-to-Close RV (eliminating the
   13.7%–16.5% VRP sign-flip error).
2. **True Weekly VRP**: measures `Real Weekly Black-76 ATM IV - Yang-Zhang RV10` (instead of
   30-day India VIX minus C2C RV, which created a 3.92 vol-pt hallucination in 2026H1).
3. **VIXRegimeFilter** wired directly (gates compressed VIX, panic VIX, and VIX spike velocity).
4. **Expiry-Weekday-Agnostic DTE Slots**: fixes the Sep 2025 NIFTY Thursday->Tuesday expiry break
   by supporting both mid-week (`2.5–7.5` DTE) and zero-weekend-gap pre-expiry (`0.7–2.2` DTE) slots.
5. **Round-Strike Liquidity Selection**: snaps short/long strikes to liquid 100/500-multiple strikes
   (carrying 83% of NSE OI) instead of thin 50-pt half-strikes.
6. **Active Trailing Profit Lock + OI Wall Guard** and **confirmed-fill state recording** (`on_entry_filled`)
   with `warmup()` / `export_state()` / `restore_state()` so daily Kite restarts never starve entries.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from autotrader.data.oi_analytics import analyze_option_chain_oi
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
from autotrader.pricing.volatility import DailyOHLC, blended_vol_forecast, yang_zhang_rv
from autotrader.risk.regime import VIXRegimeFilter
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
        "Defined-risk weekly positional (NRML) 2-leg credit spread v3 gated by Blended "
        "VIX/EWMA VRP, %-of-spot wide protective wing (2.0%), T-1 NSE Participant OI veto, "
        "round-strike liquidity, and active trailing profit lock."
    )

    def __init__(self, **kwargs: Any) -> None:
        kwargs["product"] = ProductType.NRML
        super().__init__(**kwargs)
        self.short_delta = float(self.params.get("short_delta", 0.22))
        self.wing_width_pct = float(self.params.get("wing_width_pct", 0.020))
        self.wing_width_points = float(self.params.get("wing_width_points", 500.0))
        self.min_vrp = float(self.params.get("min_vrp", 0.010))
        self.use_blended_rv = bool(self.params.get("use_blended_rv", True))
        self.vix_blend_weight = float(self.params.get("vix_blend_weight", 0.50))
        self.use_participant_oi_veto = bool(self.params.get("use_participant_oi_veto", True))
        self.fii_pcr_z_veto = float(self.params.get("fii_pcr_z_veto", 1.5))
        self.cli_opt_z_veto = float(self.params.get("cli_opt_z_veto", 1.5))
        self.min_vix = float(self.params.get("min_vix", 0.10))
        self.max_vix = float(self.params.get("max_vix", 0.24))
        self.max_vix_spike_ratio = float(self.params.get("max_vix_spike_ratio", 1.15))
        self.min_dte_days = float(self.params.get("min_dte_days", 2.5))
        self.max_dte_days = float(self.params.get("max_dte_days", 7.5))
        self.allow_pre_expiry_slot = bool(self.params.get("allow_pre_expiry_slot", False))
        self.pre_expiry_min_dte = float(self.params.get("pre_expiry_min_dte", 0.7))
        self.pre_expiry_max_dte = float(self.params.get("pre_expiry_max_dte", 2.2))
        self.target_profit_pct = float(self.params.get("target_profit_pct", 0.80))
        self.stop_loss_multiple = float(self.params.get("stop_loss_multiple", 1.0))
        self.allow_bear_calls = bool(self.params.get("allow_bear_calls", True))
        self.trend_sma_days = int(self.params.get("trend_sma_days", 20))
        self.rv_lookback_days = int(self.params.get("rv_lookback_days", 10))
        self.prefer_round_strikes = bool(self.params.get("prefer_round_strikes", True))
        self.round_step = float(self.params.get("round_step", 100.0))
        self.use_oi_wall_filter = bool(self.params.get("use_oi_wall_filter", False))
        self.trailing_activate_pct = float(self.params.get("trailing_activate_pct", 0.55))
        self.trailing_lock_ratio = float(self.params.get("trailing_lock_ratio", 0.50))
        self.expiry_exit_time = parse_hhmm(str(self.params.get("expiry_exit_time", "14:15")))
        self.exit_before_weekend = bool(self.params.get("exit_before_weekend", True))
        self.weekend_exit_time = parse_hhmm(str(self.params.get("weekend_exit_time", "14:15")))

        self._vix_filter = VIXRegimeFilter(
            min_vix=self.min_vix,
            max_vix=self.max_vix,
            max_vix_spike_ratio=self.max_vix_spike_ratio,
        )
        # Cross-session daily OHLC history (populated by warmup() or session rollover)
        self._daily_ohlc: list[DailyOHLC] = []
        self._last_day: date | None = None
        self._cur_day_ohlc: list[float] | None = None  # [open, high, low, close]
        self._traded_slots: set[tuple[date, str]] = set()

    def reset_session(self) -> None:
        pass

    def warmup(self, daily_bars: list[UnderlyingBar]) -> None:
        """Seed daily OHLC + VIX history on daemon startup (prevents cold-start starvation)."""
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
            "traded_slots": [[exp.isoformat(), slot] for exp, slot in sorted(self._traded_slots)][-30:],
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        for item in state.get("traded_slots", []):
            if isinstance(item, list) and len(item) == 2:
                try:
                    self._traded_slots.add((date.fromisoformat(str(item[0])), str(item[1])))
                except ValueError:
                    continue

    def _update_daily_history(self, bar: UnderlyingBar) -> None:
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

    def _realized_vol(self, vix_decimal: float = 0.0) -> float | None:
        if self.use_blended_rv:
            return blended_vol_forecast(
                vix_decimal, self._daily_ohlc, vix_weight=self.vix_blend_weight
            )
        return yang_zhang_rv(self._daily_ohlc, lookback=self.rv_lookback_days)

    def _sma(self, period: int) -> float | None:
        if len(self._daily_ohlc) < period:
            return None
        return sum(b.close for b in self._daily_ohlc[-period:]) / period

    def _manage_open_structure(
        self,
        structure: OpenStructure,
        chain: OptionChain,
    ) -> MultiLegIntent | None:
        t_hhmm = chain.timestamp.time().replace(second=0, microsecond=0)
        weekday = chain.timestamp.weekday()
        mtm = structure.mark_to_market(chain)
        worst_mtm = structure.worst_intrabar_mtm(chain)
        is_expiry_day = chain.timestamp.date() >= structure.expiry

        # Track peak MTM for active trailing profit lock
        prev_peak = float(structure.metadata.get("peak_mtm_inr", 0.0))
        if mtm > prev_peak:
            structure.metadata["peak_mtm_inr"] = round(mtm, 2)
            prev_peak = mtm

        if is_expiry_day and t_hhmm >= self.expiry_exit_time:
            return self.build_exit_intent(structure, chain, "EXPIRY_DAY_EXIT")
        if self.exit_before_weekend and weekday == 4 and t_hhmm >= self.weekend_exit_time:
            return self.build_exit_intent(structure, chain, "PRE_WEEKEND_EXIT")
        if structure.stop_loss_inr > 0 and worst_mtm <= -structure.stop_loss_inr:
            return self.build_exit_intent(structure, chain, f"STOP_LOSS_HIT (worst={worst_mtm:.1f})")
        if structure.target_pnl_inr > 0 and mtm >= structure.target_pnl_inr:
            return self.build_exit_intent(structure, chain, f"TARGET_HIT (MTM={mtm:.1f})")

        # Active trailing profit lock: once MTM reaches activate threshold, protect locked profit floor
        if (
            self.trailing_activate_pct > 0
            and structure.target_pnl_inr > 0
            and prev_peak >= structure.target_pnl_inr * self.trailing_activate_pct
        ):
            lock_floor = prev_peak * self.trailing_lock_ratio
            if mtm <= lock_floor:
                return self.build_exit_intent(
                    structure,
                    chain,
                    f"TRAILING_PROFIT_LOCK (MTM={mtm:.1f}, peak={prev_peak:.1f})",
                )
        return None

    def evaluate(
        self,
        bar: UnderlyingBar,
        chain: OptionChain,
        open_structures: list[OpenStructure],
    ) -> list[MultiLegIntent]:
        self._update_daily_history(bar)
        intents: list[MultiLegIntent] = []

        weekday = chain.timestamp.weekday()
        ts_day = chain.timestamp.date()

        # 1. Manage open weekly positions
        my_open = [s for s in open_structures if s.strategy_name == self.name]
        for structure in my_open:
            exit_intent = self._manage_open_structure(structure, chain)
            if exit_intent is not None:
                intents.append(exit_intent)

        if my_open or (self.exit_before_weekend and weekday == 4):
            return intents

        if not self.in_entry_window(chain.timestamp):
            return intents

        # 2. Expiry-weekday-agnostic DTE slot classification
        dte = chain.dte_days()
        if self.min_dte_days <= dte <= self.max_dte_days:
            slot = "MAIN"
        elif self.allow_pre_expiry_slot and self.pre_expiry_min_dte <= dte <= self.pre_expiry_max_dte:
            slot = "PRE_EXP"
        else:
            return intents

        if (chain.expiry, slot) in self._traded_slots:
            return intents

        # 3. VIX regime + velocity filter & T-1 Official NSE Participant OI crash veto
        if not self._vix_filter.check_short_vol_entry(bar.iv).allowed:
            return intents

        if self.use_participant_oi_veto and self._participant_oi_feed is not None:
            allowed, _ = self._participant_oi_feed.check_vol_explosion_veto(
                ts_day,
                fii_pcr_z_cap=self.fii_pcr_z_veto,
                cli_opt_z_cap=self.cli_opt_z_veto,
            )
            if not allowed:
                return intents

        rv = self._realized_vol(bar.iv)
        sma = self._sma(self.trend_sma_days)
        if rv is None or sma is None:
            return intents

        # 4. Weekly VRP = Real Weekly Black-76 ATM IV - Blended VIX/EWMA (or YZ10)
        weekly_iv = chain.atm_iv()
        iv_for_vrp = weekly_iv if weekly_iv > 0.03 else bar.iv
        vrp = iv_for_vrp - rv
        if vrp < self.min_vrp:
            return intents

        # 5. Trend regime + %-of-spot wide protective wing + optional OI wall confirmation
        bullish = bar.close >= sma * 0.995
        oi_info = analyze_option_chain_oi(chain) if self.use_oi_wall_filter else None
        step = self.round_step if self.round_step > 0 else 100.0
        wing_pts = (
            max(step, round((bar.close * self.wing_width_pct) / step) * step)
            if self.wing_width_pct > 0
            else self.wing_width_points
        )

        if bullish:
            opt_type = OptionType.PE
            short_q = chain.find_by_delta(
                opt_type,
                self.short_delta,
                min_ltp=10.0,
                prefer_round_strikes=self.prefer_round_strikes,
                round_step=step,
            )
            if short_q is None:
                return intents
            if (
                oi_info is not None
                and oi_info.put_oi_wall is not None
                and short_q.contract.strike > oi_info.put_oi_wall + step
            ):
                wall_q = chain.get_quote(oi_info.put_oi_wall, OptionType.PE)
                if wall_q is not None and wall_q.ltp >= 10.0:
                    short_q = wall_q
            raw_long = short_q.contract.strike - wing_pts
            if self.prefer_round_strikes and step > 0:
                raw_long = round(raw_long / step) * step
            long_strike = chain.nearest_strike(raw_long)
            long_q = chain.get_quote(long_strike, opt_type)
            direction_label = "BULL_PUT"
        else:
            if not self.allow_bear_calls:
                return intents
            opt_type = OptionType.CE
            short_q = chain.find_by_delta(
                opt_type,
                self.short_delta,
                min_ltp=10.0,
                prefer_round_strikes=self.prefer_round_strikes,
                round_step=step,
            )
            if short_q is None:
                return intents
            if (
                oi_info is not None
                and oi_info.call_oi_wall is not None
                and short_q.contract.strike < oi_info.call_oi_wall - step
            ):
                wall_q = chain.get_quote(oi_info.call_oi_wall, OptionType.CE)
                if wall_q is not None and wall_q.ltp >= 10.0:
                    short_q = wall_q
            raw_long = short_q.contract.strike + wing_pts
            if self.prefer_round_strikes and step > 0:
                raw_long = round(raw_long / step) * step
            long_strike = chain.nearest_strike(raw_long)
            long_q = chain.get_quote(long_strike, opt_type)
            direction_label = "BEAR_CALL"

        if long_q is None:
            return intents
        width = abs(short_q.contract.strike - long_q.contract.strike)
        if width <= 0:
            return intents

        net_credit_per_unit = short_q.bid - long_q.ask
        min_credit = max(12.0, bar.close * 0.0005)
        if net_credit_per_unit < min_credit:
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

        rv_lbl = "BlendedRV" if self.use_blended_rv else "YZ_RV"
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
                    f"Weekly VRP v3 {direction_label} [{slot}] "
                    f"(VRP={vrp*100:+.1f}%, B76_IV={iv_for_vrp*100:.1f}%, {rv_lbl}={rv*100:.1f}%, DTE={dte:.1f}d) "
                    f"SELL {int(short_q.contract.strike)}{opt_type.value} / BUY {int(long_q.contract.strike)}{opt_type.value} "
                    f"(credit ~{net_credit_per_unit:.1f}/u)"
                ),
                timestamp=chain.timestamp,
                metadata={
                    "direction": direction_label,
                    "slot": slot,
                    "vrp": round(vrp, 4),
                    "rv_est": round(rv, 4),
                    "weekly_iv": round(iv_for_vrp, 4),
                    "wing_width": width,
                    "net_credit_per_unit": round(net_credit_per_unit, 2),
                },
            )
        )
        return intents
