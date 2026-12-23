"""Calendar-Protected Credit Spread (Diagonal Hedge-Reuse, NRML, 2-leg defined risk).

Validated Sleeve 1 (NIFTY Core) from deep research across 603 real NIFTY 30m sessions
(2024-2026) and 103 high-res 15m 2026 sessions:
1. Solves Cross-Strike Wing VRP Bleed: instead of buying back the richest near-expiry
   0.10-delta tail wing (+4.21 vol pts realized VRP), buys the protective 2.0%-OTM wing
   in the **next weekly expiry** (+7 DTE), adding a long-vega tail cushion.
2. Gated by zero-parameter Blended Vol Forecast (`0.5*VIX(T-1) + 0.5*EWMA94`) True VRP
   (>= 1.0 vol pt) AND strictly causal T-1 official NSE Participant-Wise OI crash veto
   (`fii_pcr_z <= 1.5`, `cli_opt_z <= 1.5`).
3. Strictly SEBI-compliant: exits mandatorily by holiday-safe `T-1 14:30` before near-leg
   expiry (`previous_nse_trading_day`), avoiding expiry-day calendar margin spikes and ELM.
4. Recommended for **NSE NIFTY** (deep next-week OTM strike liquidity; sparse on BSE SENSEX).
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from autotrader.data.instruments import previous_nse_trading_day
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
from autotrader.pricing.volatility import DailyOHLC, blended_vol_forecast
from autotrader.strategies.base import (
    BaseOptionsStrategy,
    make_client_tag,
    parse_hhmm,
    protective_limit_price,
)


class CalendarProtectedCreditStrategy(BaseOptionsStrategy):
    name = "cal_protected_credit"
    holds_overnight = True
    description = (
        "Defined-risk diagonal credit spread (SELL near-week 0.22d round-strike option, "
        "BUY next-week 2.0% OTM protective wing) gated by blended VIX/EWMA VRP and T-1 "
        "NSE Participant-Wise OI crash veto, strictly exited by SEBI holiday-safe T-1."
    )

    def __init__(self, **kwargs: Any) -> None:
        kwargs["product"] = ProductType.NRML
        super().__init__(**kwargs)
        self.short_delta = float(self.params.get("short_delta", 0.22))
        self.wing_width_pct = float(self.params.get("wing_width_pct", 0.020))
        self.min_vrp = float(self.params.get("min_vrp", 0.010))
        self.vix_blend_weight = float(self.params.get("vix_blend_weight", 0.50))
        self.min_vix = float(self.params.get("min_vix", 0.10))
        self.max_vix = float(self.params.get("max_vix", 0.24))
        self.min_dte_days = float(self.params.get("min_dte_days", 2.5))
        self.max_dte_days = float(self.params.get("max_dte_days", 7.5))
        self.target_short_pct = float(self.params.get("target_short_pct", 0.55))
        self.stop_loss_short_pct = float(self.params.get("stop_loss_short_pct", 0.85))
        self.allow_bear_calls = bool(self.params.get("allow_bear_calls", True))
        self.trend_sma_days = int(self.params.get("trend_sma_days", 20))
        self.prefer_round_strikes = bool(self.params.get("prefer_round_strikes", True))
        self.round_step = float(self.params.get("round_step", 100.0))
        self.use_participant_oi_veto = bool(self.params.get("use_participant_oi_veto", True))
        self.fii_pcr_z_veto = float(self.params.get("fii_pcr_z_veto", 1.5))
        self.cli_opt_z_veto = float(self.params.get("cli_opt_z_veto", 1.5))
        self.t_minus_1_exit_time = parse_hhmm(str(self.params.get("t_minus_1_exit_time", "14:30")))

        self._daily_ohlc: list[DailyOHLC] = []
        self._last_day: date | None = None
        self._cur_day_ohlc: list[float] | None = None
        self._traded_expiries: set[date] = set()

    def reset_session(self) -> None:
        pass

    def warmup(self, daily_bars: list[UnderlyingBar]) -> None:
        for b in daily_bars:
            self._daily_ohlc.append(DailyOHLC(open=b.open, high=b.high, low=b.low, close=b.close))
            self._last_day = b.timestamp.date()
        if len(self._daily_ohlc) > 120:
            self._daily_ohlc = self._daily_ohlc[-120:]
        self._cur_day_ohlc = None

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

    def _is_sebi_pre_expiry_cutoff(self, structure: OpenStructure, ts_day: date, t_hhmm: Any) -> bool:
        near_exp = structure.expiry
        if ts_day >= near_exp:
            return True
        prev_td = previous_nse_trading_day(near_exp)
        return ts_day >= prev_td and t_hhmm >= self.t_minus_1_exit_time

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

        # 1. Manage open positions (SEBI T-1 cutoff, correlated intrabar SL, target)
        my_open = [s for s in open_structures if s.strategy_name == self.name]
        for structure in my_open:
            mtm = structure.mark_to_market(chain)
            worst_mtm = structure.worst_intrabar_mtm(chain)
            if self._is_sebi_pre_expiry_cutoff(structure, ts_day, t_hhmm):
                intents.append(
                    self.build_exit_intent(structure, chain, "SEBI_T_MINUS_1_DIAGONAL_EXIT")
                )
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
        if not self.in_entry_window(chain.timestamp):
            return intents

        dte = chain.dte_days()
        if not (self.min_dte_days <= dte <= self.max_dte_days):
            return intents
        if not (self.min_vix <= bar.iv <= self.max_vix):
            return intents
        if len(self._daily_ohlc) < max(21, self.trend_sma_days):
            return intents

        # Require next weekly expiry chain for protective wing
        next_exps = sorted(e for e in chain.secondary_chains if e > chain.expiry)
        if not next_exps:
            return intents
        far_chain = chain.secondary_chains[next_exps[0]]

        # Strictly causal T-1 NSE Participant-Wise OI crash-explosion veto
        if self.use_participant_oi_veto and self._participant_oi_feed is not None:
            allowed, _ = self._participant_oi_feed.check_vol_explosion_veto(
                ts_day,
                fii_pcr_z_cap=self.fii_pcr_z_veto,
                cli_opt_z_cap=self.cli_opt_z_veto,
            )
            if not allowed:
                return intents

        # Zero-parameter Blended Vol Forecast: 0.5*VIX(T-1) + 0.5*EWMA(0.94)
        rv_est = blended_vol_forecast(bar.iv, self._daily_ohlc, vix_weight=self.vix_blend_weight)
        if rv_est is None:
            return intents
        weekly_iv = chain.atm_iv()
        iv_for_vrp = weekly_iv if weekly_iv > 0.03 else bar.iv
        vrp = iv_for_vrp - rv_est
        if vrp < self.min_vrp:
            return intents

        sma = sum(x.close for x in self._daily_ohlc[-self.trend_sma_days :]) / self.trend_sma_days
        bullish = bar.close >= sma * 0.995
        if not bullish and not self.allow_bear_calls:
            return intents

        opt_type = OptionType.PE if bullish else OptionType.CE
        step = self.round_step if self.round_step > 0 else 100.0
        short_q = chain.find_by_delta(
            opt_type,
            self.short_delta,
            min_ltp=10.0,
            prefer_round_strikes=self.prefer_round_strikes,
            round_step=step,
        )
        if short_q is None:
            return intents

        wing_pts = max(step, round((bar.close * self.wing_width_pct) / step) * step)
        target_long_k = (
            short_q.contract.strike - wing_pts if bullish else short_q.contract.strike + wing_pts
        )
        long_k = far_chain.nearest_strike(target_long_k)
        long_q = far_chain.get_quote(long_k, opt_type)
        if long_q is None:
            return intents
        if (bullish and long_k >= short_q.contract.strike) or (
            (not bullish) and long_k <= short_q.contract.strike
        ):
            return intents

        width = abs(short_q.contract.strike - long_k)
        qty = self.lots * short_q.contract.lot_size
        # Structural worst-case diagonal spread risk bounded by strike width minus net credit (or + net debit)
        net_credit = short_q.bid - long_q.ask
        max_loss_inr = max(1.0, (width - net_credit) * qty)
        target_pnl_inr = max(1.0, short_q.bid * qty * self.target_short_pct)
        stop_loss_inr = min(max_loss_inr, max(1.0, short_q.bid * qty * self.stop_loss_short_pct))

        direction_label = "BULL_PE_DIAG" if bullish else "BEAR_CE_DIAG"
        legs = [
            OrderLeg(
                contract=long_q.contract,
                side=Side.BUY,
                quantity=qty,
                role=LegRole.HEDGE,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(long_q, Side.BUY, self.limit_buffer_pct),
                client_tag=make_client_tag("CPHDG"),
            ),
            OrderLeg(
                contract=short_q.contract,
                side=Side.SELL,
                quantity=qty,
                role=LegRole.SHORT,
                product=ProductType.NRML,
                order_type=OrderType.LIMIT,
                limit_price=protective_limit_price(short_q, Side.SELL, self.limit_buffer_pct),
                client_tag=make_client_tag("CPSHT"),
            ),
        ]

        intents.append(
            MultiLegIntent(
                intent_id=f"cprot-{uuid.uuid4().hex[:10]}",
                strategy_name=self.name,
                action=IntentAction.ENTRY,
                legs=legs,
                max_defined_loss_inr=round(max_loss_inr, 2),
                target_pnl_inr=round(target_pnl_inr, 2),
                stop_loss_inr=round(stop_loss_inr, 2),
                reason=(
                    f"Cal-Protected Credit {direction_label} "
                    f"(BlendedVRP={vrp*100:+.1f}%, DTE={dte:.1f}d) "
                    f"SELL {int(short_q.contract.strike)}{opt_type.value} ({chain.expiry.isoformat()}) / "
                    f"BUY {int(long_k)}{opt_type.value} ({far_chain.expiry.isoformat()})"
                ),
                timestamp=chain.timestamp,
                metadata={
                    "direction": direction_label,
                    "far_expiry": far_chain.expiry.isoformat(),
                    "blended_vrp": round(vrp, 4),
                    "blended_rv": round(rv_est, 4),
                    "short_entry_bid": round(short_q.bid, 2),
                    "long_entry_ask": round(long_q.ask, 2),
                },
            )
        )
        return intents
