"""Event-driven Indian Options backtester using the exact live RiskManager & ExecutionEngine.

Honesty & realism upgrades:
1. True daily Mark-to-Market equity tracking (never records 0.0 on open NRML holding days).
2. Intrabar option High/Low stop-loss enforcement (`worst_intrabar_mtm`) on real OHLC option bars.
3. Sample standard deviation Sharpe + Bailey-Lopez de Prado Deflated Sharpe Ratio (DSR).
4. Realistic Indian SPAN + Exposure margin & SEBI expiry-day ELM (+2%) / calendar-offset rules,
   plus optional pledged cash-equivalent collateral yield (e.g. LiquidBees ~6.2% p.a.).
5. Rolling purged & embargoed walk-forward validation (`run_rolling_walk_forward`).
6. Zero silent fallback to synthetic Black-Scholes chains during `run_real_chain_backtest`.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from autotrader.broker.paper import PaperBroker
from autotrader.config import AppConfig
from autotrader.data.instruments import next_monthly_expiry
from autotrader.data.market_sim import (
    build_option_chain_from_bar,
    generate_synthetic_sessions,
    load_underlying_bars_csv,
)
from autotrader.execution.engine import ExecutionEngine
from autotrader.execution.ledger import TradeLedger
from autotrader.models import (
    ClosedTrade,
    OpenStructure,
    OptionChain,
    OptionType,
    Side,
    UnderlyingBar,
)
from autotrader.risk.manager import RiskManager
from autotrader.strategies.registry import STRATEGY_CLASSES, build_strategy


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def deflated_sharpe_ratio(
    observed_sharpe: float,
    num_observations: int,
    num_trials: int = 1,
    skewness: float = 0.0,
    kurtosis: float = 3.0,
) -> float:
    """Compute Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio (probability in [0, 1]).

    Adjusts observed annualized Sharpe for finite sample length, non-Gaussian skew/kurtosis
    (critical for short-vol options), and multiple-testing trials (`num_trials`).
    Returns the probability that the true Sharpe > expected max false-discovery Sharpe.
    """
    n = max(2, int(num_observations))
    sr_daily = observed_sharpe / math.sqrt(252.0)

    # Expected maximum Sharpe across M independent zero-skill trials (Euler-Mascheroni approx)
    m = max(1, int(num_trials))
    if m == 1:
        sr_star = 0.0
    else:
        gamma_em = 0.5772156649
        z1 = _inv_norm_approx(1.0 - 1.0 / m)
        z2 = _inv_norm_approx(1.0 - 1.0 / (m * math.e))
        sr_star = ((1.0 - gamma_em) * z1 + gamma_em * z2) / math.sqrt(max(1, n - 1))

    denom_sq = 1.0 - skewness * sr_daily + ((kurtosis - 1.0) / 4.0) * (sr_daily * sr_daily)
    if denom_sq <= 1e-9:
        denom_sq = 1.0
    z_stat = (sr_daily - sr_star) * math.sqrt(max(1, n - 1)) / math.sqrt(denom_sq)
    return round(_norm_cdf(z_stat), 4)


def _inv_norm_approx(p: float) -> float:
    """Acklam/Beasley-Springer rational approximation for standard normal quantile."""
    p = min(max(p, 1e-9), 1.0 - 1e-9)
    if p == 0.5:
        return 0.0
    sign = 1.0 if p > 0.5 else -1.0
    q = p if p > 0.5 else 1.0 - p
    t = math.sqrt(-2.0 * math.log(1.0 - q))
    # Abramowitz & Stegun 26.2.23 (accurate to < 4.5e-4)
    c0, c1, c2 = 2.515517, 0.802853, 0.010328
    d1, d2, d3 = 1.432788, 0.189269, 0.001308
    z = t - (c0 + c1 * t + c2 * t * t) / (1.0 + d1 * t + d2 * t * t + d3 * t * t * t)
    return sign * z


def estimate_structure_margin_inr(
    structure: OpenStructure,
    spot: float,
    as_of: date,
) -> float:
    """Estimate realistic NSE/BSE SPAN + Exposure margin for a multi-leg options structure.

    Accounts for:
    - Defined-risk vertical spreads / iron condors: max-loss + ~12% SPAN buffer (~₹30k–₹55k/lot NIFTY).
    - Calendar/diagonal spreads: ~₹35k–₹50k/lot BEFORE expiry day, jumping to naked short
      margin (~11% notional + 2% expiry ELM) on near-leg expiry day per SEBI Feb 2025/2026 rules!
    - SEBI +2% Extreme Loss Margin (ELM) on short index options on expiry day.
    """
    short_legs = [l for l in structure.legs if l.side == Side.SELL and l.remaining_quantity > 0]
    long_legs = [l for l in structure.legs if l.side == Side.BUY and l.remaining_quantity > 0]

    if not short_legs:
        # Pure debit/long structure: upfront net premium paid
        return round(
            sum(l.entry_price * l.remaining_quantity for l in long_legs),
            2,
        )

    short_notional = sum(spot * l.remaining_quantity for l in short_legs)
    short_expiries = {l.contract.expiry for l in short_legs}
    long_expiries = {l.contract.expiry for l in long_legs}
    is_expiry_day = any(as_of >= e for e in short_expiries)
    is_calendar = bool(long_expiries and max(long_expiries) > min(short_expiries))

    # SEBI +2% ELM surcharge on short index options on expiry day
    expiry_elm = 0.02 * short_notional if is_expiry_day else 0.0

    if is_calendar and is_expiry_day:
        # SEBI withdrew expiry-day calendar spread margin benefit -> margined as standalone short!
        naked_margin = 0.115 * short_notional + expiry_elm
        return round(naked_margin, 2)

    if is_calendar:
        # Hedged calendar spread before expiry day: debit paid + ~3.0% notional SPAN margin
        net_debit = max(0.0, -structure.net_entry_credit())
        return round(net_debit + 0.030 * short_notional, 2)

    # Same-expiry defined-risk spread / condor / iron fly
    # Typical Zerodha SPAN+Exposure margin for hedged NIFTY 1-lot 200-300pt spread is ~₹32k–₹48k
    spread_base = max(structure.max_loss_inr * 1.4, 0.022 * short_notional)
    return round(spread_base + expiry_elm, 2)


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
    deflated_sharpe_prob: float = 0.0
    peak_margin_used_inr: float = 0.0
    return_on_peak_margin_pct: float = 0.0
    collateral_enhanced_return_pct: float = 0.0
    intrabar_sl_triggers: int = 0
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
    check_intrabar_stops: bool = True,
    num_trials_for_dsr: int = 1,
    collateral_yield_annual_pct: float = 6.2,
    strict_prebuilt_chains: bool = False,
    participant_oi_feed: Any = None,
) -> BacktestReport:
    """Run an event-driven backtest with full 2026 Indian F&O costs, slippage, MTM equity, and risk caps."""
    if sessions is None:
        if csv_path:
            sessions = load_underlying_bars_csv(csv_path)
        else:
            sessions = generate_synthetic_sessions(num_days=num_days, seed=seed)

    strategy = build_strategy(cfg, strategy_name=strategy_name, param_overrides=param_overrides)
    if participant_oi_feed is not None:
        strategy.set_participant_oi_feed(participant_oi_feed)
    elif cfg.general.participant_oi_csv_path.exists():
        from autotrader.data.oi_analytics import ParticipantOIFeed

        oi_feed = ParticipantOIFeed(csv_path=cfg.general.participant_oi_csv_path)
        if len(oi_feed) > 0:
            strategy.set_participant_oi_feed(oi_feed)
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
    daily_mtm_pnls: list[float] = []
    blocked_intents = 0
    intrabar_sl_triggers = 0
    peak_margin_used = 0.0
    prev_total_equity = cfg.capital.initial_capital
    cumulative_realized = 0.0

    try:
        for s_idx, session_bars in enumerate(sessions):
            if not session_bars:
                continue
            strategy.reset_session()
            session_chains = prebuilt_chains[s_idx] if prebuilt_chains is not None else None
            last_chain: OptionChain | None = None

            for b_idx, bar in enumerate(session_bars):
                active_expiry = engine.open_structures[0].expiry if engine.open_structures else None
                target_expiry = active_expiry
                if target_expiry is None and strategy.expiry_cycle == "monthly":
                    target_expiry = next_monthly_expiry(
                        bar.timestamp.date(), underlying=cfg.market.underlying, min_dte_days=14
                    )
                open_strikes = (
                    {leg.contract.strike for s in engine.open_structures for leg in s.legs}
                    if engine.open_structures
                    else None
                )
                if session_chains is not None:
                    prebuilt_c = session_chains[b_idx]
                    if strict_prebuilt_chains or target_expiry is None or prebuilt_c.get_chain_for_expiry(target_expiry) is not None:
                        chain = prebuilt_c
                    else:
                        chain = build_option_chain_from_bar(
                            bar=bar,
                            underlying=cfg.market.underlying,
                            expiry=target_expiry,
                            lot_size=cfg.market.lot_size,
                            strike_step=cfg.market.strike_step,
                            exchange=cfg.market.exchange,
                            num_strikes_each_side=24 if strategy.expiry_cycle == "monthly" else 12,
                            extra_strikes=open_strikes,
                        )
                else:
                    chain = build_option_chain_from_bar(
                        bar=bar,
                        underlying=cfg.market.underlying,
                        expiry=target_expiry,
                        lot_size=cfg.market.lot_size,
                        strike_step=cfg.market.strike_step,
                        exchange=cfg.market.exchange,
                        num_strikes_each_side=24 if strategy.expiry_cycle == "monthly" else 12,
                        extra_strikes=open_strikes,
                    )
                broker.update_chain(chain)
                last_chain = chain

                # Track peak realistic SPAN + Exposure margin across open structures
                if engine.open_structures:
                    cur_margin = sum(
                        estimate_structure_margin_inr(s, bar.close, bar.timestamp.date())
                        for s in engine.open_structures
                    )
                    peak_margin_used = max(peak_margin_used, cur_margin)

                # Intrabar OHLC stop-loss check (prevents close-only 30m bars from hiding SL spikes!)
                if check_intrabar_stops and engine.open_structures:
                    for s in list(engine.open_structures):
                        if s.stop_loss_inr > 0:
                            worst_mtm = s.worst_intrabar_mtm(chain)
                            close_mtm = s.mark_to_market(chain)
                            if worst_mtm <= -s.stop_loss_inr and close_mtm > -s.stop_loss_inr:
                                exit_intent = strategy.build_exit_intent(
                                    s,
                                    chain,
                                    f"INTRABAR_SL_HIT (worst_MTM={worst_mtm:.1f})",
                                )
                                rep = engine.execute_intent(exit_intent, chain=chain, now=bar.timestamp)
                                if rep.success and rep.closed_trade is not None:
                                    closed_trades.append(rep.closed_trade)
                                    cumulative_realized += rep.closed_trade.net_pnl_inr
                                    intrabar_sl_triggers += 1

                # Enforce daily loss circuit breaker on open MTM intraday (for MIS strategies)
                daily_realized = ledger.daily_summary(bar.timestamp.date())["net_pnl_inr"]
                open_mtm = sum(s.mark_to_market(chain) for s in engine.open_structures)
                if (
                    not strategy.holds_overnight
                    and engine.open_structures
                    and (daily_realized + open_mtm <= -cfg.effective_max_daily_loss())
                ):
                    reports = engine.emergency_flatten_all(
                        chain=chain,
                        reason="DAILY_LOSS_CIRCUIT_BREAKER",
                        now=bar.timestamp,
                    )
                    for rep in reports:
                        if rep.closed_trade:
                            closed_trades.append(rep.closed_trade)
                            cumulative_realized += rep.closed_trade.net_pnl_inr
                    continue

                intents = strategy.evaluate(bar, chain, engine.open_structures)
                for intent in intents:
                    rep = engine.execute_intent(intent, chain=chain, now=bar.timestamp)
                    if not rep.success:
                        blocked_intents += 1
                    else:
                        if rep.opened_structure is not None:
                            strategy.on_entry_filled(rep.opened_structure)
                        if rep.closed_trade is not None:
                            closed_trades.append(rep.closed_trade)
                            cumulative_realized += rep.closed_trade.net_pnl_inr

            # Force flat EOD for MIS strategies, OR on expiry day / final backtest session for NRML
            is_last_session = s_idx == len(sessions) - 1
            if engine.open_structures and last_chain is not None:
                for s in list(engine.open_structures):
                    must_close = (
                        (not strategy.holds_overnight)
                        or (last_chain.timestamp.date() >= s.expiry)
                        or is_last_session
                    )
                    if must_close:
                        reason = (
                            "EXPIRY_DAY_SQUARE_OFF"
                            if strategy.holds_overnight and last_chain.timestamp.date() >= s.expiry
                            else "EOD_FORCE_SQUARE_OFF"
                        )
                        exit_intent = strategy.build_exit_intent(s, last_chain, reason)
                        rep = engine.execute_intent(
                            exit_intent, chain=last_chain, now=last_chain.timestamp
                        )
                        if rep.closed_trade:
                            closed_trades.append(rep.closed_trade)
                            cumulative_realized += rep.closed_trade.net_pnl_inr

            # Clear simulated intraday kill switch before next session
            if ledger.is_kill_switch_active():
                ledger.set_kill_switch(False, reason="NEXT_SIMULATED_SESSION")

            # TRUE daily Mark-to-Market equity delta (realized + open unrealized MTM!)
            end_unrealized = (
                sum(s.mark_to_market(last_chain) for s in engine.open_structures)
                if (engine.open_structures and last_chain is not None)
                else 0.0
            )
            end_total_equity = cfg.capital.initial_capital + cumulative_realized + end_unrealized
            daily_mtm_pnls.append(end_total_equity - prev_total_equity)
            prev_total_equity = end_total_equity
    finally:
        ledger.close()

    return _compile_report(
        strategy_name=strategy.name,
        underlying=cfg.market.underlying,
        initial_capital=cfg.capital.initial_capital,
        sessions_tested=len(sessions),
        closed_trades=closed_trades,
        daily_pnls=daily_mtm_pnls,
        blocked_intents=blocked_intents,
        num_trials_for_dsr=num_trials_for_dsr,
        peak_margin_used_inr=peak_margin_used,
        collateral_yield_annual_pct=collateral_yield_annual_pct,
        intrabar_sl_triggers=intrabar_sl_triggers,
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
    n_trials = len(STRATEGY_CLASSES)
    reports = [
        run_backtest(
            cfg,
            strategy_name=name,
            sessions=sessions,
            prebuilt_chains=prebuilt,
            num_trials_for_dsr=n_trials,
        )
        for name in STRATEGY_CLASSES
    ]
    reports.sort(key=lambda r: r.net_pnl_inr, reverse=True)
    return reports


def run_walk_forward(
    cfg: AppConfig,
    strategy_name: str,
    csv_path: str | Path,
    train_ratio: float = 0.6,
    param_overrides: dict[str, Any] | None = None,
    purge_sessions: int = 0,
) -> dict[str, Any]:
    """Chronologically split historical sessions into In-Sample and Purged Out-of-Sample."""
    sessions = load_underlying_bars_csv(csv_path)
    if len(sessions) < 10:
        raise ValueError(f"Need at least 10 trading sessions for walk-forward, got {len(sessions)}")

    split_idx = max(5, min(len(sessions) - 5, int(len(sessions) * train_ratio)))
    purge = min(max(0, purge_sessions), max(0, len(sessions) - split_idx - 5))
    is_sessions = sessions[:split_idx]
    oos_sessions = sessions[split_idx + purge :]

    is_report = run_backtest(
        cfg, strategy_name=strategy_name, sessions=is_sessions, param_overrides=param_overrides
    )
    oos_report = run_backtest(
        cfg, strategy_name=strategy_name, sessions=oos_sessions, param_overrides=param_overrides
    )

    is_start = is_sessions[0][0].timestamp.date().isoformat()
    is_end = is_sessions[-1][-1].timestamp.date().isoformat()
    oos_start = oos_sessions[0][0].timestamp.date().isoformat()
    oos_end = oos_sessions[-1][-1].timestamp.date().isoformat()

    return {
        "strategy_name": strategy_name,
        "underlying": cfg.market.underlying,
        "csv_path": str(csv_path),
        "purge_sessions": purge,
        "in_sample_period": f"{is_start} to {is_end}",
        "out_of_sample_period": f"{oos_start} to {oos_end}",
        "in_sample": is_report.summary_dict(),
        "out_of_sample": oos_report.summary_dict(),
        "oos_positive_net_pnl": oos_report.net_pnl_inr > 0,
        "oos_profit_factor_gt_1_2": oos_report.profit_factor >= 1.2,
    }


def run_real_chain_backtest(
    cfg: AppConfig,
    strategy_name: str,
    real_sessions: list[list[tuple[UnderlyingBar, Any]]],
    param_overrides: dict[str, Any] | None = None,
    check_intrabar_stops: bool = True,
    num_trials_for_dsr: int = 1,
    participant_oi_feed: Any = None,
) -> BacktestReport:
    """Backtest directly on REAL historical exchange option chain prices (zero BS fallback)."""
    sessions = [[bar for bar, _ in day] for day in real_sessions]
    prebuilt_chains = [[chain for _, chain in day] for day in real_sessions]
    return run_backtest(
        cfg=cfg,
        strategy_name=strategy_name,
        sessions=sessions,
        prebuilt_chains=prebuilt_chains,
        param_overrides=param_overrides,
        check_intrabar_stops=check_intrabar_stops,
        num_trials_for_dsr=num_trials_for_dsr,
        strict_prebuilt_chains=True,
        participant_oi_feed=participant_oi_feed,
    )


def run_rolling_walk_forward(
    cfg: AppConfig,
    strategy_name: str,
    real_sessions: list[list[tuple[UnderlyingBar, Any]]],
    num_folds: int = 4,
    warmup_sessions: int = 30,
    purge_sessions: int = 5,
    param_overrides: dict[str, Any] | None = None,
    num_trials_for_dsr: int = 1,
) -> dict[str, Any]:
    """Evaluate strategy across `num_folds` purged chronological OOS slices on real NSE chains.

    Each fold receives `warmup_sessions` strictly prior bars (no peeking) followed by a purge gap,
    then scores only the unseen fold window—revealing regime stability across 2024, 2025, and 2026.
    """
    n = len(real_sessions)
    if n < warmup_sessions + num_folds * 15:
        raise ValueError(f"Not enough sessions ({n}) for {num_folds}-fold purged walk-forward.")

    oi_feed = None
    if cfg.general.participant_oi_csv_path.exists():
        from autotrader.data.oi_analytics import ParticipantOIFeed

        oi_feed = ParticipantOIFeed(csv_path=cfg.general.participant_oi_csv_path)

    usable = n - warmup_sessions
    fold_len = usable // num_folds
    fold_results: list[dict[str, Any]] = []
    positive_folds = 0

    for k in range(num_folds):
        oos_start = warmup_sessions + k * fold_len
        oos_end = n if k == num_folds - 1 else (oos_start + fold_len)
        slice_start = max(0, oos_start - warmup_sessions)
        sub_sessions = real_sessions[slice_start:oos_end]
        rep = run_real_chain_backtest(
            cfg=cfg,
            strategy_name=strategy_name,
            real_sessions=sub_sessions,
            param_overrides=param_overrides,
            num_trials_for_dsr=num_trials_for_dsr,
            participant_oi_feed=oi_feed,
        )
        # Filter trades strictly inside OOS window (after warmup + purge boundary)
        oos_first_day = real_sessions[min(oos_start + purge_sessions, oos_end - 1)][0][0].timestamp.date()
        oos_last_day = real_sessions[oos_end - 1][-1][0].timestamp.date()
        oos_trades = [
            t
            for t in rep.trades
            if oos_first_day.isoformat() <= t["entry_time"][:10] <= oos_last_day.isoformat()
        ]
        oos_net = round(sum(t["net_pnl_inr"] for t in oos_trades), 2)
        oos_gross = round(sum(t["gross_pnl_inr"] for t in oos_trades), 2)
        oos_chg = round(sum(t["charges_inr"] for t in oos_trades), 2)
        oos_wins = sum(1 for t in oos_trades if t["net_pnl_inr"] > 0)
        if oos_net > 0:
            positive_folds += 1
        fold_results.append(
            {
                "fold": k + 1,
                "period": f"{oos_first_day.isoformat()} to {oos_last_day.isoformat()}",
                "trades": len(oos_trades),
                "win_rate_pct": round(oos_wins / len(oos_trades) * 100.0, 1) if oos_trades else 0.0,
                "gross_pnl_inr": oos_gross,
                "charges_inr": oos_chg,
                "net_pnl_inr": oos_net,
            }
        )

    total_oos_net = round(sum(f["net_pnl_inr"] for f in fold_results), 2)
    total_oos_trades = sum(f["trades"] for f in fold_results)
    return {
        "strategy_name": strategy_name,
        "num_folds": num_folds,
        "purge_sessions": purge_sessions,
        "positive_folds": positive_folds,
        "total_oos_trades": total_oos_trades,
        "total_oos_net_pnl_inr": total_oos_net,
        "folds": fold_results,
    }


def _compile_report(
    strategy_name: str,
    underlying: str,
    initial_capital: float,
    sessions_tested: int,
    closed_trades: list[ClosedTrade],
    daily_pnls: list[float],
    blocked_intents: int,
    num_trials_for_dsr: int = 1,
    peak_margin_used_inr: float = 0.0,
    collateral_yield_annual_pct: float = 6.2,
    intrabar_sl_triggers: int = 0,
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

    # Daily Mark-to-Market equity curve max drawdown
    equity = initial_capital
    peak = initial_capital
    max_dd = 0.0
    for pnl in daily_pnls:
        equity += pnl
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    max_dd_pct = (max_dd / initial_capital * 100.0) if initial_capital > 0 else 0.0
    expectancy = (net_pnl / total_trades) if total_trades else 0.0

    # Sample-stdev Sharpe + Higher moments for Deflated Sharpe Ratio
    sharpe = 0.0
    dsr = 0.0
    if len(daily_pnls) >= 3 and initial_capital > 0:
        daily_rets = [p / initial_capital for p in daily_pnls]
        mean_r = statistics.mean(daily_rets)
        stdev_r = statistics.stdev(daily_rets)
        if stdev_r > 1e-12:
            sharpe = (mean_r / stdev_r) * math.sqrt(252.0)
            n = len(daily_rets)
            skew = sum(((r - mean_r) / stdev_r) ** 3 for r in daily_rets) / n
            kurt = sum(((r - mean_r) / stdev_r) ** 4 for r in daily_rets) / n
            dsr = deflated_sharpe_ratio(
                observed_sharpe=sharpe,
                num_observations=n,
                num_trials=num_trials_for_dsr,
                skewness=skew,
                kurtosis=kurt,
            )

    # Margin & pledged collateral economics (conservative 50% cash-equivalent LiquidCase/T-Bill @ ~6.2% p.a.)
    ret_on_margin = (net_pnl / peak_margin_used_inr * 100.0) if peak_margin_used_inr > 0 else 0.0
    years = max(sessions_tested / 252.0, 1.0 / 252.0)
    pledged_yield_pct = 0.50 * collateral_yield_annual_pct * years
    collateral_enhanced_ret = return_pct + pledged_yield_pct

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
        deflated_sharpe_prob=round(dsr, 4),
        peak_margin_used_inr=round(peak_margin_used_inr, 2),
        return_on_peak_margin_pct=round(ret_on_margin, 2),
        collateral_enhanced_return_pct=round(collateral_enhanced_ret, 2),
        intrabar_sl_triggers=intrabar_sl_triggers,
        trades=trades_dicts,
    )
