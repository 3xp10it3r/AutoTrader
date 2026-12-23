"""Event-driven Indian Options backtester using the exact live RiskManager & ExecutionEngine."""

from __future__ import annotations

import math
import statistics
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from autotrader.broker.paper import PaperBroker
from autotrader.config import AppConfig
from autotrader.data.market_sim import (
    build_option_chain_from_bar,
    generate_synthetic_sessions,
    load_underlying_bars_csv,
)
from autotrader.execution.engine import ExecutionEngine
from autotrader.execution.ledger import TradeLedger
from autotrader.models import ClosedTrade, UnderlyingBar
from autotrader.risk.manager import RiskManager
from autotrader.strategies.registry import STRATEGY_CLASSES, build_strategy


@dataclass
class BacktestReport:
    strategy_name: str
    underlying: str
    sessions_tested: int
    total_trades: int
    wins: int
    losses: int
    win_rate_pct: float
    gross_pnl_inr: float
    total_charges_inr: float
    net_pnl_inr: float
    return_pct: float
    profit_factor: float
    max_drawdown_inr: float
    max_drawdown_pct: float
    expectancy_inr: float
    sharpe_annualized: float
    blocked_intents: int
    trades: list[dict[str, Any]] = field(default_factory=list)

    def summary_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("trades", None)
        return d


def run_backtest(
    cfg: AppConfig,
    strategy_name: str | None = None,
    sessions: list[list[UnderlyingBar]] | None = None,
    num_days: int = 30,
    seed: int = 42,
    csv_path: str | Path | None = None,
    param_overrides: dict[str, Any] | None = None,
    prebuilt_chains: list[list[Any]] | None = None,
) -> BacktestReport:
    """Run an event-driven backtest with full 2026 Indian F&O costs, slippage, and risk caps."""
    if sessions is None:
        if csv_path:
            sessions = load_underlying_bars_csv(csv_path)
        else:
            sessions = generate_synthetic_sessions(num_days=num_days, seed=seed)

    strategy = build_strategy(cfg, strategy_name=strategy_name, param_overrides=param_overrides)
    broker = PaperBroker(
        initial_cash=cfg.capital.initial_capital,
        slippage_bps=cfg.execution.paper_slippage_bps,
    )
    ledger = TradeLedger(":memory:")
    risk_mgr = RiskManager(cfg)
    engine = ExecutionEngine(
        cfg=cfg,
        broker=broker,
        risk_manager=risk_mgr,
        ledger=ledger,
        sleep_fn=lambda _: None,
        max_fill_polls=0,
    )

    closed_trades: list[ClosedTrade] = []
    daily_pnls: list[float] = []
    blocked_intents = 0

    try:
        for s_idx, session_bars in enumerate(sessions):
            if not session_bars:
                continue
            strategy.reset_session()
            day_start_trades = len(closed_trades)
            session_chains = prebuilt_chains[s_idx] if prebuilt_chains is not None else None

            for b_idx, bar in enumerate(session_bars):
                if session_chains is not None:
                    chain = session_chains[b_idx]
                else:
                    chain = build_option_chain_from_bar(
                        bar=bar,
                        underlying=cfg.market.underlying,
                        lot_size=cfg.market.lot_size,
                        strike_step=cfg.market.strike_step,
                        exchange=cfg.market.exchange,
                    )
                broker.update_chain(chain)

                # Enforce daily loss circuit breaker on open MTM intraday
                daily_realized = ledger.daily_summary(bar.timestamp.date())["net_pnl_inr"]
                open_mtm = sum(s.mark_to_market(chain) for s in engine.open_structures)
                if engine.open_structures and (
                    daily_realized + open_mtm <= -cfg.effective_max_daily_loss()
                ):
                    reports = engine.emergency_flatten_all(
                        chain=chain,
                        reason="DAILY_LOSS_CIRCUIT_BREAKER",
                        now=bar.timestamp,
                    )
                    for rep in reports:
                        if rep.closed_trade:
                            closed_trades.append(rep.closed_trade)
                    # Reset kill switch for the *next* simulated trading day only
                    continue

                intents = strategy.evaluate(bar, chain, engine.open_structures)
                for intent in intents:
                    rep = engine.execute_intent(intent, chain=chain, now=bar.timestamp)
                    if not rep.success:
                        blocked_intents += 1
                    elif rep.closed_trade is not None:
                        closed_trades.append(rep.closed_trade)

            # Guarantee flat EOD in case last bar was missed
            if engine.open_structures:
                last_chain = broker.get_option_chain()
                for s in list(engine.open_structures):
                    exit_intent = strategy.build_exit_intent(s, last_chain, "EOD_FORCE_SQUARE_OFF")
                    rep = engine.execute_intent(
                        exit_intent, chain=last_chain, now=last_chain.timestamp
                    )
                    if rep.closed_trade:
                        closed_trades.append(rep.closed_trade)

            # Clear simulated intraday kill switch before next session
            if ledger.is_kill_switch_active():
                ledger.set_kill_switch(False, reason="NEXT_SIMULATED_SESSION")

            day_net = sum(t.net_pnl_inr for t in closed_trades[day_start_trades:])
            daily_pnls.append(day_net)
    finally:
        ledger.close()

    return _compile_report(
        strategy_name=strategy.name,
        underlying=cfg.market.underlying,
        initial_capital=cfg.capital.initial_capital,
        sessions_tested=len(sessions),
        closed_trades=closed_trades,
        daily_pnls=daily_pnls,
        blocked_intents=blocked_intents,
    )


def compare_strategies(
    cfg: AppConfig,
    num_days: int = 30,
    seed: int = 42,
    csv_path: str | Path | None = None,
) -> list[BacktestReport]:
    """Backtest all registered baseline strategies on the exact same session dataset."""
    sessions = (
        load_underlying_bars_csv(csv_path)
        if csv_path
        else generate_synthetic_sessions(num_days=num_days, seed=seed)
    )
    prebuilt = [
        [
            build_option_chain_from_bar(
                bar=bar,
                underlying=cfg.market.underlying,
                lot_size=cfg.market.lot_size,
                strike_step=cfg.market.strike_step,
                exchange=cfg.market.exchange,
            )
            for bar in session_bars
        ]
        for session_bars in sessions
    ]
    reports = [
        run_backtest(cfg, strategy_name=name, sessions=sessions, prebuilt_chains=prebuilt)
        for name in STRATEGY_CLASSES
    ]
    reports.sort(key=lambda r: r.net_pnl_inr, reverse=True)
    return reports


def _compile_report(
    strategy_name: str,
    underlying: str,
    initial_capital: float,
    sessions_tested: int,
    closed_trades: list[ClosedTrade],
    daily_pnls: list[float],
    blocked_intents: int,
) -> BacktestReport:
    total_trades = len(closed_trades)
    wins = sum(1 for t in closed_trades if t.net_pnl_inr > 0)
    losses = sum(1 for t in closed_trades if t.net_pnl_inr <= 0)
    win_rate = (wins / total_trades * 100.0) if total_trades else 0.0

    gross_pnl = sum(t.gross_pnl_inr for t in closed_trades)
    total_charges = sum(t.total_charges_inr for t in closed_trades)
    net_pnl = sum(t.net_pnl_inr for t in closed_trades)
    return_pct = (net_pnl / initial_capital * 100.0) if initial_capital > 0 else 0.0

    gross_wins = sum(t.net_pnl_inr for t in closed_trades if t.net_pnl_inr > 0)
    gross_losses = abs(sum(t.net_pnl_inr for t in closed_trades if t.net_pnl_inr < 0))
    if gross_losses > 0:
        profit_factor = gross_wins / gross_losses
    elif gross_wins > 0:
        profit_factor = 99.0
    else:
        profit_factor = 0.0

    # Equity curve max drawdown
    equity = initial_capital
    peak = initial_capital
    max_dd = 0.0
    for pnl in daily_pnls:
        equity += pnl
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    max_dd_pct = (max_dd / initial_capital * 100.0) if initial_capital > 0 else 0.0
    expectancy = (net_pnl / total_trades) if total_trades else 0.0

    if len(daily_pnls) >= 2 and initial_capital > 0:
        daily_rets = [p / initial_capital for p in daily_pnls]
        stdev = statistics.pstdev(daily_rets)
        sharpe = (statistics.mean(daily_rets) / stdev * math.sqrt(252.0)) if stdev > 1e-12 else 0.0
    else:
        sharpe = 0.0

    trades_dicts = [
        {
            "structure_id": t.structure_id,
            "entry_time": t.entry_time.isoformat(),
            "exit_time": t.exit_time.isoformat(),
            "gross_pnl_inr": t.gross_pnl_inr,
            "charges_inr": t.total_charges_inr,
            "net_pnl_inr": t.net_pnl_inr,
            "exit_reason": t.exit_reason,
            "legs": t.legs_summary,
        }
        for t in closed_trades
    ]

    return BacktestReport(
        strategy_name=strategy_name,
        underlying=underlying,
        sessions_tested=sessions_tested,
        total_trades=total_trades,
        wins=wins,
        losses=losses,
        win_rate_pct=round(win_rate, 2),
        gross_pnl_inr=round(gross_pnl, 2),
        total_charges_inr=round(total_charges, 2),
        net_pnl_inr=round(net_pnl, 2),
        return_pct=round(return_pct, 2),
        profit_factor=round(profit_factor, 2),
        max_drawdown_inr=round(max_dd, 2),
        max_drawdown_pct=round(max_dd_pct, 2),
        expectancy_inr=round(expectancy, 2),
        sharpe_annualized=round(sharpe, 2),
        blocked_intents=blocked_intents,
        trades=trades_dicts,
    )
