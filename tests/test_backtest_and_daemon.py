"""End-to-end tests for backtester, strategy comparison, and automated paper daemon."""

from __future__ import annotations

from pathlib import Path

from autotrader.backtest.runner import compare_strategies, run_backtest
from autotrader.config import load_config
from autotrader.execution.ledger import TradeLedger
from autotrader.service.daemon import AutoTraderDaemon


def test_compare_all_baseline_strategies() -> None:
    cfg = load_config(mode_override="PAPER")
    reports = compare_strategies(cfg, num_days=12, seed=42)
    assert len(reports) == 3
    names = {r.strategy_name for r in reports}
    assert names == {"iron_condor", "orb_debit_spread", "vwap_credit_spread"}
    for r in reports:
        assert r.sessions_tested == 12
        assert r.total_trades >= 1
        assert r.total_charges_inr > 0
        assert abs((r.gross_pnl_inr - r.total_charges_inr) - r.net_pnl_inr) < 0.05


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
