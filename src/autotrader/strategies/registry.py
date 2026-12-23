"""Strategy registry and factory."""

from __future__ import annotations

from typing import Any

from autotrader.config import AppConfig
from autotrader.models import ProductType
from autotrader.strategies.base import BaseOptionsStrategy
from autotrader.strategies.cal_protected_credit import CalendarProtectedCreditStrategy
from autotrader.strategies.calendar_diagonal import CalendarDiagonalStrategy
from autotrader.strategies.iron_condor import IronCondorStrategy
from autotrader.strategies.monthly_vrp_condor import MonthlyVRPCondorStrategy
from autotrader.strategies.multi_sleeve_portfolio import MultiSleevePortfolioStrategy
from autotrader.strategies.orb_debit_spread import ORBDebitSpreadStrategy
from autotrader.strategies.regime_portfolio import RegimeVRPPortfolioStrategy
from autotrader.strategies.swing_trend_debit import SwingTrendDebitStrategy
from autotrader.strategies.trend_pullback_debit import TrendPullbackDebitStrategy
from autotrader.strategies.vix_crush_put_spread import VIXCrushPutSpreadStrategy
from autotrader.strategies.vwap_credit_spread import VWAPCreditSpreadStrategy
from autotrader.strategies.weekly_vrp_condor import WeeklyVRPCondorStrategy
from autotrader.strategies.weekly_vrp_spread import WeeklyVRPSpreadStrategy

STRATEGY_CLASSES: dict[str, type[BaseOptionsStrategy]] = {
    MultiSleevePortfolioStrategy.name: MultiSleevePortfolioStrategy,
    CalendarProtectedCreditStrategy.name: CalendarProtectedCreditStrategy,
    WeeklyVRPSpreadStrategy.name: WeeklyVRPSpreadStrategy,
    VIXCrushPutSpreadStrategy.name: VIXCrushPutSpreadStrategy,
    CalendarDiagonalStrategy.name: CalendarDiagonalStrategy,
    RegimeVRPPortfolioStrategy.name: RegimeVRPPortfolioStrategy,
    IronCondorStrategy.name: IronCondorStrategy,
    ORBDebitSpreadStrategy.name: ORBDebitSpreadStrategy,
    VWAPCreditSpreadStrategy.name: VWAPCreditSpreadStrategy,
    WeeklyVRPCondorStrategy.name: WeeklyVRPCondorStrategy,
    MonthlyVRPCondorStrategy.name: MonthlyVRPCondorStrategy,
    SwingTrendDebitStrategy.name: SwingTrendDebitStrategy,
    TrendPullbackDebitStrategy.name: TrendPullbackDebitStrategy,
}


def list_strategies() -> list[dict[str, str]]:
    return [
        {"name": cls.name, "description": cls.description}
        for cls in STRATEGY_CLASSES.values()
    ]


def build_strategy(
    cfg: AppConfig,
    strategy_name: str | None = None,
    param_overrides: dict[str, Any] | None = None,
) -> BaseOptionsStrategy:
    name = (strategy_name or cfg.strategy.name).strip()
    if name not in STRATEGY_CLASSES:
        available = ", ".join(sorted(STRATEGY_CLASSES))
        raise ValueError(f"Unknown strategy '{name}'. Available: {available}")

    params = cfg.strategy.params_for(name)
    if name == MultiSleevePortfolioStrategy.name:
        # Automatically forward per-sleeve config blocks from default.toml unless overridden
        sleeve_params = dict(params.get("sleeve_params", {}))
        for s_name in params.get("sleeves") or ["cal_protected_credit", "vix_crush_put_spread"]:
            if s_name not in sleeve_params:
                sleeve_params[s_name] = cfg.strategy.params_for(s_name)
        params["sleeve_params"] = sleeve_params
    if param_overrides:
        params.update(param_overrides)

    cls = STRATEGY_CLASSES[name]
    return cls(
        lots=cfg.strategy.lots,
        product=ProductType(cfg.strategy.product.upper()),
        entry_start=cfg.market.entry_start,
        entry_cutoff=cfg.market.entry_cutoff,
        square_off_time=cfg.market.square_off_time,
        limit_buffer_pct=cfg.risk.limit_price_buffer_pct,
        params=params,
    )
