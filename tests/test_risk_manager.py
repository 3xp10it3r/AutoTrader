"""Tests for hard RiskManager guardrails, SEBI rate limits, and LIVE safety interlocks."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from autotrader.config import LIVE_CONFIRM_PHRASE, load_config
from autotrader.data.market_sim import build_option_chain_from_bar
from autotrader.models import (
    IntentAction,
    LegRole,
    MultiLegIntent,
    OptionContract,
    OptionQuote,
    OptionType,
    OrderLeg,
    OrderType,
    ProductType,
    Side,
    TradingMode,
    UnderlyingBar,
)
from autotrader.risk.manager import RiskManager

IST = ZoneInfo("Asia/Kolkata")


def _sample_bar_and_chain():
    ts = datetime(2026, 12, 23, 10, 0, tzinfo=IST)
    bar = UnderlyingBar(timestamp=ts, open=24500, high=24540, low=24480, close=24510, volume=100000, vwap=24505, iv=0.14)
    chain = build_option_chain_from_bar(bar, underlying="NIFTY", lot_size=65, strike_step=50)
    return bar, chain


def _make_spread_intent(chain, ts: datetime, include_hedge: bool = True, max_loss: float = 4000.0) -> MultiLegIntent:
    short_q = chain.find_by_delta(OptionType.PE, 0.20)
    assert short_q is not None
    long_strike = chain.nearest_strike(short_q.contract.strike - 150)
    long_q = chain.get_quote(long_strike, OptionType.PE)
    assert long_q is not None

    legs = [
        OrderLeg(
            contract=short_q.contract,
            side=Side.SELL,
            quantity=65,
            role=LegRole.SHORT,
            product=ProductType.MIS,
            order_type=OrderType.LIMIT,
            limit_price=short_q.bid,
            client_tag="TESTSHORT1",
        )
    ]
    if include_hedge:
        legs.insert(
            0,
            OrderLeg(
                contract=long_q.contract,
                side=Side.BUY,
                quantity=65,
                role=LegRole.HEDGE,
                product=ProductType.MIS,
                order_type=OrderType.LIMIT,
                limit_price=long_q.ask,
                client_tag="TESTHEDGE1",
            ),
        )
    return MultiLegIntent(
        intent_id="intent-test-1",
        strategy_name="test_spread",
        action=IntentAction.ENTRY,
        legs=legs,
        max_defined_loss_inr=max_loss,
        reason="unit test",
        timestamp=ts,
    )


def test_rejects_naked_short_option_when_defined_risk_required() -> None:
    cfg = load_config(mode_override="PAPER")
    rm = RiskManager(cfg)
    bar, chain = _sample_bar_and_chain()

    naked = _make_spread_intent(chain, bar.timestamp, include_hedge=False)
    res = rm.evaluate_intent(naked, chain, [], 0.0, 0, kill_switch_active=False)
    assert not res.allowed
    assert any("Naked" in v or "undefined-risk" in v for v in res.violations)

    hedged = _make_spread_intent(chain, bar.timestamp, include_hedge=True)
    res_ok = rm.evaluate_intent(hedged, chain, [], 0.0, 0, kill_switch_active=False)
    assert res_ok.allowed, res_ok.violations


def test_kill_switch_blocks_entry_but_allows_exit() -> None:
    cfg = load_config(mode_override="PAPER")
    rm = RiskManager(cfg)
    bar, chain = _sample_bar_and_chain()

    entry = _make_spread_intent(chain, bar.timestamp, include_hedge=True)
    res_entry = rm.evaluate_intent(entry, chain, [], 0.0, 0, kill_switch_active=True)
    assert not res_entry.allowed
    assert any("KILL SWITCH" in v for v in res_entry.violations)

    exit_intent = MultiLegIntent(
        intent_id="exit-1",
        strategy_name="test_spread",
        action=IntentAction.EXIT,
        legs=entry.legs,
        max_defined_loss_inr=0.0,
        reason="emergency exit",
        timestamp=bar.timestamp,
        structure_id="str-1",
    )
    res_exit = rm.evaluate_intent(exit_intent, chain, [], -10_000.0, 10, kill_switch_active=True)
    assert res_exit.allowed


def test_blocks_daily_loss_and_wide_spread_and_rate_limit() -> None:
    cfg = load_config(mode_override="PAPER")
    rm = RiskManager(cfg)
    bar, chain = _sample_bar_and_chain()
    intent = _make_spread_intent(chain, bar.timestamp, include_hedge=True)

    # Daily loss breach
    res_loss = rm.evaluate_intent(intent, chain, [], -6_000.0, 1, kill_switch_active=False)
    assert not res_loss.allowed
    assert any("Daily loss" in v for v in res_loss.violations)

    # Illiquid wide bid-ask spread
    leg0 = intent.legs[0]
    bad_q = OptionQuote(
        contract=leg0.contract,
        ltp=50.0,
        bid=40.0,
        ask=60.0,  # 40% spread!
        iv=0.20,
        delta=-0.1,
        gamma=0.001,
        theta=-2.0,
        vega=5.0,
    )
    chain.quotes[(leg0.contract.strike, leg0.contract.option_type)] = bad_q
    res_spread = rm.evaluate_intent(intent, chain, [], 0.0, 0, kill_switch_active=False)
    assert not res_spread.allowed
    assert any("Illiquid" in v for v in res_spread.violations)

    # Rate limit cap (< 10 OPS SEBI)
    rm.record_submitted(cfg.risk.max_orders_per_second, bar.timestamp)
    res_rate = rm.evaluate_intent(intent, None, [], 0.0, 0, kill_switch_active=False)
    assert not res_rate.allowed
    assert any("Rate limit" in v for v in res_rate.violations)


def test_live_mode_interlocks_block_missing_credentials_and_static_ip() -> None:
    cfg = load_config(mode_override="LIVE")
    cfg.general.mode = TradingMode.LIVE
    cfg.live_confirm = ""
    cfg.kite.api_key = ""
    cfg.kite.access_token = ""
    cfg.kite.expected_static_ip = ""

    errors = cfg.validate_live_interlocks()
    assert len(errors) >= 4

    cfg.live_confirm = LIVE_CONFIRM_PHRASE
    cfg.kite.api_key = "demo_key"
    cfg.kite.access_token = "demo_token"
    cfg.kite.expected_static_ip = "203.0.113.10"
    assert cfg.validate_live_interlocks() == []


def test_event_blackout_blocks_entry_on_budget_day_but_allows_exit() -> None:
    from autotrader.risk.regime import VIXRegimeFilter

    cfg = load_config(mode_override="PAPER")
    rm = RiskManager(cfg)
    # 2026-02-01 is Indian Union Budget day in DEFAULT_INDIA_EVENT_DATES
    budget_ts = datetime(2026, 2, 1, 10, 0, tzinfo=IST)
    bar = UnderlyingBar(timestamp=budget_ts, open=24500, high=24540, low=24480, close=24510, volume=100000, vwap=24505, iv=0.16)
    chain = build_option_chain_from_bar(bar, underlying="NIFTY", lot_size=65, strike_step=50)
    entry = _make_spread_intent(chain, budget_ts, include_hedge=True)

    res = rm.evaluate_intent(entry, chain, [], 0.0, 0, kill_switch_active=False, now=budget_ts)
    assert not res.allowed
    assert any("Event blackout" in v for v in res.violations)

    # Exits MUST still be allowed on event blackout days
    exit_intent = MultiLegIntent(
        intent_id="exit-budget",
        strategy_name="test_spread",
        action=IntentAction.EXIT,
        legs=entry.legs,
        max_defined_loss_inr=0.0,
        reason="exit on budget day",
        timestamp=budget_ts,
        structure_id="str-1",
    )
    assert rm.evaluate_intent(exit_intent, chain, [], 0.0, 0, kill_switch_active=False, now=budget_ts).allowed

    # VIXRegimeFilter checks
    vf = VIXRegimeFilter(min_vix=0.11, max_vix=0.24, max_vix_spike_ratio=1.15)
    for day_i in range(1, 8):
        vf.update(date(2026, 5, day_i), 0.13)
    assert vf.check_short_vol_entry(0.135).allowed
    assert not vf.check_short_vol_entry(0.09).allowed   # Too compressed
    assert not vf.check_short_vol_entry(0.28).allowed   # Panic VIX
    assert not vf.check_short_vol_entry(0.17).allowed   # +31% spike velocity > 1.15x

