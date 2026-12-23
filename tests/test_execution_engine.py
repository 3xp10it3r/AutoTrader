"""Tests for hedge-first entry ordering, short-first exit, partial-fill rollback, idempotency, and reconciliation."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from autotrader.broker.paper import PaperBroker
from autotrader.config import load_config
from autotrader.data.market_sim import build_option_chain_from_bar
from autotrader.execution.engine import ExecutionEngine
from autotrader.execution.ledger import TradeLedger
from autotrader.models import Side, UnderlyingBar
from autotrader.risk.manager import RiskManager
from autotrader.strategies.iron_condor import IronCondorStrategy

IST = ZoneInfo("Asia/Kolkata")


def _make_condor_scenario():
    cfg = load_config(mode_override="PAPER")
    ts = datetime(2026, 12, 23, 9, 45, tzinfo=IST)
    bar = UnderlyingBar(timestamp=ts, open=24500, high=24520, low=24480, close=24500, volume=120000, vwap=24500, iv=0.15)
    chain = build_option_chain_from_bar(bar, underlying="NIFTY", lot_size=65, strike_step=50)
    strat = IronCondorStrategy(lots=1, params=cfg.strategy.params_for("iron_condor"))
    intents = strat.evaluate(bar, chain, [])
    assert len(intents) == 1
    return cfg, bar, chain, strat, intents[0]


def test_hedge_first_entry_and_short_first_exit_sequencing() -> None:
    cfg, bar, chain, strat, entry_intent = _make_condor_scenario()
    broker = PaperBroker(initial_cash=200_000.0, slippage_bps=10.0)
    broker.update_chain(chain)
    ledger = TradeLedger(":memory:")
    engine = ExecutionEngine(cfg, broker, RiskManager(cfg), ledger, sleep_fn=lambda _: None)

    rep_entry = engine.execute_intent(entry_intent, chain=chain, now=bar.timestamp)
    assert rep_entry.success, rep_entry.errors
    assert rep_entry.opened_structure is not None
    assert len(broker.execution_log) == 4
    # First 2 orders MUST be BUY (protective hedge wings); last 2 MUST be SELL (short legs)
    assert [f.side for f in broker.execution_log[:2]] == [Side.BUY, Side.BUY]
    assert [f.side for f in broker.execution_log[2:4]] == [Side.SELL, Side.SELL]
    assert engine.reconcile_positions() == {}

    # Now exit 5 minutes later: first 2 orders MUST be BUY (closing SHORT legs); last 2 MUST be SELL (closing hedges)
    from datetime import timedelta

    exit_ts = bar.timestamp + timedelta(minutes=5)
    exit_intent = strat.build_exit_intent(rep_entry.opened_structure, chain, "TEST_EXIT")
    rep_exit = engine.execute_intent(exit_intent, chain=chain, now=exit_ts)
    assert rep_exit.success, rep_exit.errors
    assert rep_exit.closed_trade is not None
    exit_fills = broker.execution_log[4:]
    assert [f.side for f in exit_fills[:2]] == [Side.BUY, Side.BUY]
    assert [f.side for f in exit_fills[2:4]] == [Side.SELL, Side.SELL]
    assert broker.get_net_positions() == {}
    assert engine.open_structures == []
    ledger.close()


def test_partial_fill_rejection_rolls_back_cleanly_leaving_zero_positions() -> None:
    cfg, bar, chain, _, entry_intent = _make_condor_scenario()
    # Reject the 3rd order (first short leg after both protective BUY hedges have filled!)
    broker = PaperBroker(initial_cash=200_000.0, slippage_bps=10.0, fail_on_call_numbers={3})
    broker.update_chain(chain)
    ledger = TradeLedger(":memory:")
    engine = ExecutionEngine(cfg, broker, RiskManager(cfg), ledger, sleep_fn=lambda _: None)

    rep = engine.execute_intent(entry_intent, chain=chain, now=bar.timestamp)
    assert not rep.success
    assert rep.rolled_back is True
    assert engine.open_structures == []
    # Both filled hedges MUST have been unwound so net broker position is completely flat!
    assert broker.get_net_positions() == {}
    events = ledger.recent_risk_events()
    assert any(ev["event_type"] == "PARTIAL_ENTRY_ROLLBACK" for ev in events)
    ledger.close()


def test_reconciliation_mismatch_triggers_kill_switch() -> None:
    cfg, bar, chain, _, entry_intent = _make_condor_scenario()
    broker = PaperBroker(initial_cash=200_000.0)
    broker.update_chain(chain)
    ledger = TradeLedger(":memory:")
    engine = ExecutionEngine(cfg, broker, RiskManager(cfg), ledger, sleep_fn=lambda _: None)

    rep = engine.execute_intent(entry_intent, chain=chain, now=bar.timestamp)
    assert rep.success
    # Simulate external manual intervention creating a mismatch on broker
    broker._net_positions["NIFTY_MANUAL_DRIFT"] = -65
    mismatches = engine.reconcile_positions()
    assert "NIFTY_MANUAL_DRIFT" in mismatches
    assert ledger.is_kill_switch_active() is True
    ledger.close()


def test_partial_exit_never_double_closes_already_filled_legs() -> None:
    from datetime import timedelta

    cfg, bar, chain, strat, entry_intent = _make_condor_scenario()
    # Entry uses 4 calls (1..4). Exit fails on call 8 (the 4th exit leg), succeeds on retry (call 9).
    broker = PaperBroker(initial_cash=200_000.0, slippage_bps=10.0, fail_on_call_numbers={8})
    broker.update_chain(chain)
    ledger = TradeLedger(":memory:")
    engine = ExecutionEngine(
        cfg, broker, RiskManager(cfg), ledger, sleep_fn=lambda _: None, max_fill_polls=0
    )

    rep_entry = engine.execute_intent(entry_intent, chain=chain, now=bar.timestamp)
    assert rep_entry.success and rep_entry.opened_structure is not None

    # First exit attempt: 3 legs close, 4th leg fails
    t1 = bar.timestamp + timedelta(minutes=5)
    exit_intent_1 = strat.build_exit_intent(rep_entry.opened_structure, chain, "FIRST_EXIT")
    rep_exit_1 = engine.execute_intent(exit_intent_1, chain=chain, now=t1)
    assert not rep_exit_1.success
    assert engine.reconcile_positions() == {}
    remaining = [l for l in rep_entry.opened_structure.legs if l.remaining_quantity > 0]
    assert len(remaining) == 1

    # Second exit attempt: MUST submit ONLY the 1 remaining leg, never re-closing the 3 closed legs!
    t2 = bar.timestamp + timedelta(minutes=10)
    exit_intent_2 = strat.build_exit_intent(rep_entry.opened_structure, chain, "RETRY_EXIT")
    assert len(exit_intent_2.legs) == 1
    rep_exit_2 = engine.execute_intent(exit_intent_2, chain=chain, now=t2)
    assert rep_exit_2.success
    assert rep_exit_2.closed_trade is not None
    assert broker.get_net_positions() == {}
    assert engine.reconcile_positions() == {}
    ledger.close()

