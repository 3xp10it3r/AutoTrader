"""End-to-end tests for backtester, strategy comparison, and automated paper daemon."""

from __future__ import annotations

import csv
from datetime import date
from pathlib import Path

from autotrader.backtest.runner import compare_strategies, run_real_chain_backtest, run_walk_forward
from autotrader.config import load_config
from autotrader.data.instruments import next_monthly_expiry
from autotrader.data.market_sim import build_option_chain_from_bar, generate_synthetic_sessions
from autotrader.data.option_chains import load_real_option_sessions
from autotrader.execution.ledger import TradeLedger
from autotrader.service.daemon import AutoTraderDaemon


def test_compare_all_baseline_strategies() -> None:
    cfg = load_config(mode_override="PAPER")
    reports = compare_strategies(cfg, num_days=12, seed=42)
    assert len(reports) == 13
    names = {r.strategy_name for r in reports}
    assert names == {
        "multi_sleeve_portfolio",
        "cal_protected_credit",
        "iron_condor",
        "orb_debit_spread",
        "vwap_credit_spread",
        "weekly_vrp_spread",
        "weekly_vrp_condor",
        "monthly_vrp_condor",
        "swing_trend_debit",
        "vix_crush_put_spread",
        "trend_pullback_debit",
        "calendar_diagonal",
        "regime_vrp_portfolio",
    }
    for r in reports:
        assert r.sessions_tested == 12
        assert abs((r.gross_pnl_inr - r.total_charges_inr) - r.net_pnl_inr) < 0.05


def test_next_monthly_expiry_respects_2026_tue_nifty_and_thu_sensex() -> None:
    nifty_exp = next_monthly_expiry(date(2026, 12, 1), underlying="NIFTY", min_dte_days=14)
    assert nifty_exp.weekday() == 1  # Tuesday (last Tuesday of Dec 2026 = Dec 29)
    assert nifty_exp == date(2026, 12, 29)

    sensex_exp = next_monthly_expiry(date(2026, 12, 1), underlying="SENSEX", min_dte_days=14)
    assert sensex_exp.weekday() == 3  # Thursday (last Thursday of Dec 2026 = Dec 31)
    assert sensex_exp == date(2026, 12, 31)


def test_walk_forward_validation_splits_chronologically(tmp_path: Path) -> None:
    csv_file = tmp_path / "sample_nifty.csv"
    sessions = generate_synthetic_sessions(num_days=20, bar_minutes=60, seed=7)
    with csv_file.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume", "vwap", "iv"])
        for day in sessions:
            for b in day:
                w.writerow([b.timestamp.isoformat(), b.open, b.high, b.low, b.close, b.volume, b.vwap, b.iv])

    cfg = load_config(mode_override="PAPER")
    wf = run_walk_forward(cfg, strategy_name="iron_condor", csv_path=csv_file, train_ratio=0.6)
    assert wf["in_sample"]["sessions_tested"] == 12
    assert wf["out_of_sample"]["sessions_tested"] == 8
    assert wf["in_sample_period"] != wf["out_of_sample_period"]


def test_paper_daemon_persists_session_and_reconciles(tmp_path: Path) -> None:
    cfg = load_config(mode_override="PAPER")
    cfg.general.db_path = tmp_path / "paper_test.db"
    daemon = AutoTraderDaemon(cfg, strategy_name="iron_condor")
    try:
        result = daemon.run_simulated_paper_session(seed=77)
    finally:
        daemon.close()

    assert result["mode"] == "PAPER"
    assert result["reconciliation_mismatches"] == {}
    assert result["trades_closed"] >= 1

    ledger = TradeLedger(cfg.general.db_path)
    try:
        assert ledger.load_open_structures() == []
        assert len(ledger.recent_closed_trades()) >= 1
    finally:
        ledger.close()


def test_load_and_backtest_real_option_chain_csvs(tmp_path: Path) -> None:
    # Write a minimal real-format spot CSV and option chain CSV and verify end-to-end replay
    sessions = generate_synthetic_sessions(num_days=2, bar_minutes=30, seed=11)
    spot_csv = tmp_path / "NIFTY_spot_30m.csv"
    with spot_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for day in sessions:
            for b in day:
                w.writerow([b.timestamp.isoformat(), b.open, b.high, b.low, b.close, b.volume])

    opt_csv = tmp_path / "NIFTY_2026-09-08_30m.csv"
    with opt_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "expiry", "strike", "option_type", "open", "high", "low", "close", "volume", "oi"])
        for day in sessions:
            for b in day:
                ch = build_option_chain_from_bar(b, underlying="NIFTY", lot_size=65, strike_step=50)
                for (st, ot), q in ch.quotes.items():
                    w.writerow([b.timestamp.isoformat(), ch.expiry.isoformat(), int(st), ot.value, q.ltp, q.ltp, q.ltp, q.ltp, q.volume, q.oi])

    real_sessions = load_real_option_sessions(spot_csv, tmp_path, underlying="NIFTY", exchange="NFO", lot_size=65)
    assert len(real_sessions) == 2
    cfg = load_config(mode_override="PAPER")
    rep = run_real_chain_backtest(cfg, strategy_name="iron_condor", real_sessions=real_sessions)
    assert rep.sessions_tested == 2
    assert rep.total_trades >= 1

