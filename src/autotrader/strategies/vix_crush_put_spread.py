"""Pillai (Jun 2026) High-VIX / Pullback Stabilization Wide-Wing Bull Put Spread (NRML, 2-leg).

Validated Sleeve 2 (NIFTY + BSE SENSEX Dual-Index) from deep research:
1. Captures Pillai (Jun 2026) High-VIX weekly reversal bias (`VIX >= 15.5%` up to `28%`) OR
   short-term 3-day pullback (`ret_3d <= -1.5%` with `VIX >= 12%`) when put skew inflates.
2. Enforces strict **causal stabilization & crash-knife veto**:
   - No active vol explosion: `VIX <= 1.12 * SMA5(VIX)`
   - Macro support intact: `Spot >= SMA50 * 0.95`
   - T-1 Official NSE Participant OI calm: `fii_pcr_z <= 1.5`
   - Intraday green stabilization candle (`bar.close > bar.open`)
3. Uses `% of spot` wide protective wing (`2.0%` = ~500pt NIFTY / ~1500pt SENSEX) so we do
   NOT buy back the richest 0.10-delta near-week tail skew (+4.21 vol pts).
4. Orthogonal to VRP credit spreads (`+0.02` weekly MTM correlation) and slippage-resilient.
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


class VIXCrushPutSpreadStrategy(BaseOptionsStrategy):
    name = "vix_crush_put_spread"
    holds_overnight = True
    description = (
        "Pillai (Jun 2026) High-VIX / Pullback Stabilization 2-leg Bull Put Credit Spread "
        "(2.0% spot-normalized wide wing, VIX stabilization & T-1 FII OI crash veto)."
    )

    def __init__(self, **kwargs: Any) -> None:
        kwargs["product"] = ProductType.NRML
        super().__init__(**kwargs)
        self.short_delta = float(self.params.get("short_delta", 0.25))
        self.wing_width_pct = float(self.params.get("wing_width_pct", 0.020))
        self.wing_width_points = float(self.params.get("wing_width_points", 500.0))
        self.high_vix_threshold = float(self.params.get("high_vix_threshold", 0.155))
        self.pullback_3d_threshold = float(self.params.get("pullback_3d_threshold", -0.015))
        self.min_pullback_vix = float(self.params.get("min_pullback_vix", 0.12))
        self.max_vix = float(self.params.get("max_vix", 0.28))
        self.max_vix_spike_5d_ratio = float(self.params.get("max_vix_spike_5d_ratio", 1.12))
        self.min_sma50_ratio = float(self.params.get("min_sma50_ratio", 0.95))
        self.use_participant_oi_veto = bool(self.params.get("use_participant_oi_veto", True))
        self.fii_pcr_z_veto = float(self.params.get("fii_pcr_z_veto", 1.5))
        self.require_green_bar = bool(self.params.get("require_green_bar", True))
        self.min_dte_days = float(self.params.get("min_dte_days", 2.0))
        self.max_dte_days = float(self.params.get("max_dte_days", 7.5))
        self.target_profit_pct = float(self.params.get("target_profit_pct", 0.65))
        self.stop_loss_multiple = float(self.params.get("stop_loss_multiple", 1.25))
        self.round_step = float(self.params.get("round_step", 100.0))
        self.exit_before_weekend = bool(self.params.get("exit_before_weekend", True))
        self.expiry_exit_time = parse_hhmm(str(self.params.get("expiry_exit_time", "14:15")))
        self.weekend_exit_time = parse_hhmm(str(self.params.get("weekend_exit_time", "14:15")))
        self.pillai_entry_start = parse_hhmm(str(self.params.get("pillai_entry_start", "10:00")))

        self._daily_closes: list[float] = []
        self._daily_vix: list[float] = []
        self._last_day: date | None = None
        self._last_bar_close: float | None = None
        self._last_bar_vix: float | None = None
        self._traded_expiries: set[date] = set()

    def reset_session(self) -> None:
        pass

    def warmup(self, daily_bars: list[UnderlyingBar]) -> None:
        for b in daily_bars:
            d = b.timestamp.date()
            self._daily_closes.append(b.close)
            if b.iv > 0:
                self._daily_vix.append(b.iv)
            self._last_day = d
        if len(self._daily_closes) > 120:
            self._daily_closes = self._daily_closes[-120:]
        if len(self._daily_vix) > 60:
            self._daily_vix = self._daily_vix[-60:]
        self._last_bar_close = None
        self._last_bar_vix = None

    def on_entry_filled(self, structure: OpenStructure) -> None:
        self._traded_expiries.add(structure.expiry)

    def export_state(self) -> dict[str, Any]:
        return {"traded_expiries": [e.isoformat() for e in sorted(self._traded_expiries)][-25:]}

    def restore_state(self, state: dict[str, Any]) -> None:
        for raw in state.get("traded_expiries", []):
            try:
                self._traded_expiries.add(date.fromisoformat(str(raw)))
            except ValueError:
                continue

    def _update_daily_history(self, bar: UnderlyingBar) -> None:
        bar_day = bar.timestamp.date()
        if self._last_day is not None and bar_day != self._last_day and self._last_bar_close is not None:
            self._daily_closes.append(self._last_bar_close)
            if len(self._daily_closes) > 120:
                self._daily_closes = self._daily_closes[-120:]
            if self._last_bar_vix is not None and self._last_bar_vix > 0:
                self._daily_vix.append(self._last_bar_vix)
                if len(self._daily_vix) > 60:
                    self._daily_vix = self._daily_vix[-60:]
        self._last_day = bar_day
        self._last_bar_close = bar.close
        if bar.iv > 0:
            self._last_bar_vix = bar.iv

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
        ts_day = chain.timestamp.date()
        weekday = chain.timestamp.weekday()

        # 1. Manage open position (correlated intrabar SL + target + expiry/weekend exit)
        my_open = [s for s in open_structures if s.strategy_name == self.name]
        for structure in my_open:
            mtm = structure.mark_to_market(chain)
            worst_mtm = structure.worst_intrabar_mtm(chain)
            is_expiry_day = ts_day >= structure.expiry
            if is_expiry_day and t_hhmm >= self.expiry_exit_time:
                intents.append(self.build_exit_intent(structure, chain, "EXPIRY_DAY_EXIT"))
            elif self.exit_before_weekend and weekday == 4 and t_hhmm >= self.weekend_exit_time:
                intents.append(self.build_exit_intent(structure, chain, "PRE_WEEKEND_EXIT"))
            elif structure.stop_loss_inr > 0 and worst_mtm <= -structure.stop_loss_inr:
                intents.append(
                    self.build_exit_intent(structure, chain, f"STOP_LOSS_HIT (worst={worst_mtm:.1f})")
                )
            elif structure.target_pnl_inr > 0 and mtm >= structure.target_pnl_inr:
                intents.append(
                    self.build_exit_intent(structure, chain, f"TARGET_HIT (MTM={mtm:.1f})")
                )

        if my_open or chain.expiry in self._traded_expiries:
            return intents
        if self.exit_before_weekend and weekday == 4:
            return intents
        if not self.in_entry_window(chain.timestamp) or t_hhmm < self.pillai_entry_start:
            return intents

        dte = chain.dte_days()
        if not (self.min_dte_days <= dte <= self.max_dte_days):
            return intents
        if len(self._daily_closes) < 20:
            return intents

        # 2. Pillai High-VIX OR 3-day pullback trigger
        ret3 = (
            (self._daily_closes[-1] / self._daily_closes[-4] - 1.0)
            if len(self._daily_closes) >= 4 and self._daily_closes[-4] > 0
            else 0.0
        )
        high_vix = self.high_vix_threshold <= bar.iv <= self.max_vix
        pullback = (ret3 <= self.pullback_3d_threshold) and (self.min_pullback_vix <= bar.iv <= self.max_vix)
        if not (high_vix or pullback):
            return intents

        # 3. Causal Stabilization & Crash-Knife Veto
        if len(self._daily_vix) >= 5:
            vix5 = sum(self._daily_vix[-5:]) / 5.0
            if vix5 > 0 and bar.iv > vix5 * self.max_vix_spike_5d_ratio:
                return intents

        sma50 = self._sma(50) or self._sma(20)
        if sma50 is None or bar.close < sma50 * self.min_sma50_ratio:
            return intents

        if self.use_participant_oi_veto and self._participant_oi_feed is not None:
            allowed, _ = self._participant_oi_feed.check_vol_explosion_veto(
                ts_day,
                fii_pcr_z_cap=self.fii_pcr_z_veto,
                cli_opt_z_cap=None,
            )
            if not allowed:
                return intents

        if self.require_green_bar and bar.close <= bar.open:
            return intents

        # 4. Select liquid round-strike 0.25d short PE and %-of-spot wide protective PE wing
        step = self.round_step if self.round_step > 0 else 100.0
        short_q = chain.find_by_delta(
            OptionType.PE,
            self.short_delta,
            min_ltp=10.0,
            prefer_round_strikes=True,
            round_step=step,
        )
        if short_q is None:
            return intents

        wing_pts = (
            max(step, round((bar.close * self.wing_width_pct) / step) * step)
            if self.wing_width_pct > 0
            else self.wing_width_points
        )
        long_strike = chain.nearest_strike(short_q.contract.strike - wing_pts)
        long_q = chain.get_quote(long_strike, OptionType.PE)
        if long_q is None or long_strike >= short_q.contract.strike:
            return intents

        width = short_q.contract.strike - long_q.contract.strike
        if width <= 0:
            return intents

        net_credit = short_q.bid - long_q.ask
        min_credit = max(12.0, bar.close * 0.0006)
        if net_credit < min_credit:
            return intents

        qty = self.lots * short_q.contract.lot_size
        max_loss_inr = max(1.0, (width - net_credit) * qty)
        total_credit = net_credit * qty
        target_pnl_inr = total_credit * self.target_profit_pct
        stop_loss_inr = min(max_loss_inr, total_credit * self.stop_loss_multiple)

        trigger_lbl = "HIGH_VIX" if high_vix else f"DIP3D({ret3*100:.1f}%)"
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
                    f"Pillai Stabilized Bull Put [{trigger_lbl}] (VIX={bar.iv*100:.1f}%, DTE={dte:.1f}d) "
                    f"SELL {int(short_q.contract.strike)}PE / BUY {int(long_q.contract.strike)}PE "
                    f"(credit ~{net_credit:.1f}/u)"
                ),
                timestamp=chain.timestamp,
                metadata={
                    "trigger": trigger_lbl,
                    "ret_3d": round(ret3, 4),
                    "wing_width": width,
                    "net_credit_per_unit": round(net_credit, 2),
                },
            )
        )
        return intents
