"""Adaptive 3-Regime Options Portfolio Router (`regime_vrp_portfolio`).

Solves the single-regime fragility proven by Pillai (2026) and our 2026H1 VRP-inversion audit:
- Regime 1 (Positive True Weekly VRP >= `min_short_vol_vrp` & healthy VIX):
    Deploys defined-risk, round-strike `WeeklyVRPSpreadStrategy` (active trailing lock).
- Regime 2 (Compressed/Inverted True VRP AND Near-vs-Next IV Backwardation >= `min_backwardation`):
    Deploys SEBI-compliant, long-vega `CalendarDiagonalStrategy` (mandatory T-1 exit before expiry).
- Regime 3 (VIX panic / spike velocity / unclear edge):
    Preserves capital in cash / pledged LiquidBees (~6.2% p.a. baseline yield).
"""

from __future__ import annotations

from typing import Any

from autotrader.models import (
    MultiLegIntent,
    OpenStructure,
    OptionChain,
    ProductType,
    UnderlyingBar,
)
from autotrader.pricing.volatility import DailyOHLC, compute_surface_metrics
from autotrader.strategies.base import BaseOptionsStrategy
from autotrader.strategies.calendar_diagonal import CalendarDiagonalStrategy
from autotrader.strategies.weekly_vrp_spread import WeeklyVRPSpreadStrategy


class RegimeVRPPortfolioStrategy(BaseOptionsStrategy):
    name = "regime_vrp_portfolio"
    holds_overnight = True
    description = (
        "Adaptive 3-regime options router: switches dynamically between liquid VRP Credit Spreads "
        "(positive True VRP), Long-Vega Calendar Spreads (inverted VRP / term backwardation, T-1 exit), "
        "and Cash/Collateral Preservation (panic / VIX spike regimes)."
    )

    def __init__(self, **kwargs: Any) -> None:
        kwargs["product"] = ProductType.NRML
        super().__init__(**kwargs)
        self.min_short_vol_vrp = float(self.params.get("min_short_vol_vrp", 0.010))
        self.calendar_min_backwardation = float(self.params.get("calendar_min_backwardation", 0.012))

        vrp_params = dict(self.params.get("vrp_params", {}))
        vrp_params.setdefault("min_vrp", self.min_short_vol_vrp)
        vrp_params.setdefault("prefer_round_strikes", True)
        vrp_params.setdefault("allow_pre_expiry_slot", False)

        cal_params = dict(self.params.get("calendar_params", {}))
        cal_params.setdefault("min_backwardation", self.calendar_min_backwardation)

        common = {
            "lots": self.lots,
            "product": ProductType.NRML,
            "entry_start": self.entry_start.strftime("%H:%M"),
            "entry_cutoff": self.entry_cutoff.strftime("%H:%M"),
            "square_off_time": self.square_off_time.strftime("%H:%M"),
            "limit_buffer_pct": self.limit_buffer_pct,
        }
        self._vrp_strat = WeeklyVRPSpreadStrategy(**common, params=vrp_params)
        self._cal_strat = CalendarDiagonalStrategy(**common, params=cal_params)
        # Re-tag sub-strategies to emit intents under the router's strategy_name
        self._vrp_strat.name = self.name
        self._cal_strat.name = self.name

    def set_participant_oi_feed(self, feed: Any) -> None:
        super().set_participant_oi_feed(feed)
        self._vrp_strat.set_participant_oi_feed(feed)
        self._cal_strat.set_participant_oi_feed(feed)

    def reset_session(self) -> None:
        self._vrp_strat.reset_session()
        self._cal_strat.reset_session()

    def warmup(self, daily_bars: list[UnderlyingBar]) -> None:
        self._vrp_strat.warmup(daily_bars)
        self._cal_strat.warmup(daily_bars)

    def on_entry_filled(self, structure: OpenStructure) -> None:
        sub = str(structure.metadata.get("sub_strategy", "vrp"))
        if sub == "calendar":
            self._cal_strat.on_entry_filled(structure)
        else:
            self._vrp_strat.on_entry_filled(structure)

    def export_state(self) -> dict[str, Any]:
        return {
            "vrp": self._vrp_strat.export_state(),
            "calendar": self._cal_strat.export_state(),
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        if isinstance(state.get("vrp"), dict):
            self._vrp_strat.restore_state(state["vrp"])
        if isinstance(state.get("calendar"), dict):
            self._cal_strat.restore_state(state["calendar"])

    def evaluate(
        self,
        bar: UnderlyingBar,
        chain: OptionChain,
        open_structures: list[OpenStructure],
    ) -> list[MultiLegIntent]:
        # Keep both sub-strategies' daily histories strictly synchronized
        my_open = [s for s in open_structures if s.strategy_name == self.name]
        vrp_open = [s for s in my_open if s.metadata.get("sub_strategy", "vrp") == "vrp"]
        cal_open = [s for s in my_open if s.metadata.get("sub_strategy") == "calendar"]

        # 1. Always manage any open positions first
        if vrp_open:
            self._cal_strat._update_daily_history(bar)
            return self._vrp_strat.evaluate(bar, chain, vrp_open)
        if cal_open:
            self._vrp_strat._update_daily_history(bar)
            return self._cal_strat.evaluate(bar, chain, cal_open)

        # 2. No open positions -> update histories and inspect live volatility surface regime
        self._vrp_strat._update_daily_history(bar)
        self._cal_strat._update_daily_history(bar)

        surf = compute_surface_metrics(chain, self._vrp_strat._daily_ohlc, vix_decimal=bar.iv)
        eff_vrp = surf.blended_vrp if surf.blended_vrp is not None else surf.true_vrp
        backwardation = -surf.term_slope if surf.term_slope is not None else 0.0

        # Regime 1: Genuine positive Weekly VRP -> short-vol defined-risk spread
        if eff_vrp is not None and eff_vrp >= self.min_short_vol_vrp:
            intents = self._vrp_strat.evaluate(bar, chain, [])
            for intent in intents:
                intent.metadata["sub_strategy"] = "vrp"
            if intents:
                return intents

        # Regime 2: Inverted/low VRP + steep near-vs-next IV backwardation -> long-vega calendar
        if (
            (eff_vrp is None or eff_vrp < self.min_short_vol_vrp)
            and backwardation >= self.calendar_min_backwardation
        ):
            intents = self._cal_strat.evaluate(bar, chain, [])
            for intent in intents:
                intent.metadata["sub_strategy"] = "calendar"
            if intents:
                return intents

        # Regime 3: Cash preservation
        return []
