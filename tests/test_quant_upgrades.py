"""Regression and integration tests for all Phase 1–4 quant & live-safety upgrades."""

from __future__ import annotations

import csv
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from autotrader.backtest.runner import (
    deflated_sharpe_ratio,
    estimate_structure_margin_inr,
    run_backtest,
)
from autotrader.broker.kite import slice_quantity_for_freeze
from autotrader.broker.paper import PaperBroker
from autotrader.broker.ticker import IntradayCandleAggregator, KiteTickerStream
from autotrader.config import load_config
from autotrader.data.instruments import historical_lot_size
from autotrader.data.oi_analytics import analyze_option_chain_oi, classify_oi_regime
from autotrader.data.option_chains import load_real_option_sessions
from autotrader.data.recorder import LiveOptionChainRecorder
from autotrader.execution.engine import ExecutionEngine
from autotrader.execution.ledger import TradeLedger
from autotrader.models import (
    IntentAction,
    LegRole,
    MultiLegIntent,
    OpenStructure,
    OptionChain,
    OptionContract,
    OptionQuote,
    OptionType,
    OrderLeg,
    OrderStatus,
    OrderType,
    PositionLeg,
    ProductType,
    Side,
    UnderlyingBar,
)
from autotrader.pricing.black_scholes import (
    black76_implied_volatility,
    black76_price_and_greeks,
    infer_synthetic_forward,
)
from autotrader.pricing.volatility import (
    DailyOHLC,
    compute_surface_metrics,
    iv_percentile,
    yang_zhang_rv,
)
from autotrader.risk.manager import RiskManager
from autotrader.risk.regime import DEFAULT_INDIA_EVENT_DATES
from autotrader.service.daemon import AutoTraderDaemon
from autotrader.strategies.calendar_diagonal import CalendarDiagonalStrategy
from autotrader.strategies.weekly_vrp_spread import WeeklyVRPSpreadStrategy

IST = ZoneInfo("Asia/Kolkata")


def _make_contract(exp: date, strike: float, opt_type: OptionType, lot: int = 65) -> OptionContract:
    return OptionContract(
        tradingsymbol=f"NIFTY{exp.strftime('%y%m%d')}{int(strike)}{opt_type.value}",
        exchange="NFO",
        underlying="NIFTY",
        expiry=exp,
        strike=strike,
        option_type=opt_type,
        lot_size=lot,
    )


def test_black76_synthetic_forward_eliminates_parity_distortion() -> None:
    spot = 25_000.0
    true_fwd = 25_085.0  # +85 pt futures basis
    t = 5.0 / 365.0
    r = 0.06
    true_iv = 0.165

    ce = black76_price_and_greeks(true_fwd, 25_000.0, t, true_iv, OptionType.CE, r)
    pe = black76_price_and_greeks(true_fwd, 25_000.0, t, true_iv, OptionType.PE, r)

    inferred_f = infer_synthetic_forward(
        {(25_000.0, OptionType.CE): ce.price, (25_000.0, OptionType.PE): pe.price},
        spot_fallback=spot,
        time_to_expiry_years=t,
        risk_free_rate=r,
    )
    assert abs(inferred_f - true_fwd) < 0.1

    iv_ce = black76_implied_volatility(ce.price, inferred_f, 25_000.0, t, OptionType.CE, r)
    iv_pe = black76_implied_volatility(pe.price, inferred_f, 25_000.0, t, OptionType.PE, r)
    assert abs(iv_ce - true_iv) < 0.002
    assert abs(iv_ce - iv_pe) < 0.0005


def test_yang_zhang_captures_gaps_and_intraday_range_where_c2c_is_blind() -> None:
    # Identical daily closes (C2C RV == 0.0), but big overnight gaps + intraday swings!
    bars = [
        DailyOHLC(open=25_200.0, high=25_350.0, low=24_850.0, close=25_000.0)
        if i % 2 == 0
        else DailyOHLC(open=24_800.0, high=25_150.0, low=24_700.0, close=25_000.0)
        for i in range(15)
    ]
    rv = yang_zhang_rv(bars, lookback=10)
    assert rv is not None
    assert rv > 0.12  # True vol is high despite identical closes!
    assert iv_percentile([0.10 + 0.005 * i for i in range(20)], 0.15) == 50.0


def test_multi_expiry_mark_to_market_never_marks_wrong_expiry_and_calendar_is_defined_risk() -> None:
    ts = datetime(2026, 6, 17, 10, 30, tzinfo=IST)
    near_exp = date(2026, 6, 23)
    far_exp = date(2026, 6, 30)

    c_near = _make_contract(near_exp, 25_000.0, OptionType.PE)
    c_far = _make_contract(far_exp, 25_000.0, OptionType.PE)

    q_near = OptionQuote(c_near, 100.0, 99.5, 100.5, 0.18, -0.48, 0.001, -12.0, 8.0, oi=500_000, high=145.0, low=90.0)
    q_far = OptionQuote(c_far, 210.0, 209.0, 211.0, 0.15, -0.49, 0.0007, -7.0, 12.0, oi=300_000, high=245.0, low=195.0)

    far_chain = OptionChain("NIFTY", 25_000.0, far_exp, ts, {(25_000.0, OptionType.PE): q_far}, forward_price=25_040.0)
    near_chain = OptionChain(
        "NIFTY",
        25_000.0,
        near_exp,
        ts,
        {(25_000.0, OptionType.PE): q_near},
        forward_price=25_015.0,
        secondary_chains={far_exp: far_chain},
    )

    # Calendar intent: BUY far expiry + SELL near expiry = DEFINED RISK
    cal_intent = MultiLegIntent(
        intent_id="cal-1",
        strategy_name="calendar_diagonal",
        action=IntentAction.ENTRY,
        legs=[
            OrderLeg(c_far, Side.BUY, 65, LegRole.HEDGE, ProductType.NRML, OrderType.LIMIT, 212.0),
            OrderLeg(c_near, Side.SELL, 65, LegRole.SHORT, ProductType.NRML, OrderType.LIMIT, 99.0),
        ],
        max_defined_loss_inr=7_500.0,
        reason="test",
        timestamp=ts,
    )
    assert cal_intent.is_defined_risk() is True

    # Reversed calendar (BUY near + SELL far) is NOT protected after near leg expires!
    bad_cal = MultiLegIntent(
        intent_id="cal-bad",
        strategy_name="bad",
        action=IntentAction.ENTRY,
        legs=[
            OrderLeg(c_near, Side.BUY, 65, LegRole.HEDGE, ProductType.NRML, OrderType.LIMIT, 101.0),
            OrderLeg(c_far, Side.SELL, 65, LegRole.SHORT, ProductType.NRML, OrderType.LIMIT, 208.0),
        ],
        max_defined_loss_inr=7_500.0,
        reason="test",
        timestamp=ts,
    )
    assert bad_cal.is_defined_risk() is False

    # OpenStructure MTM must mark far leg from `far_chain` (209.0), NEVER from `near_chain` (99.5)!
    st = OpenStructure(
        structure_id="s1",
        strategy_name="calendar_diagonal",
        underlying="NIFTY",
        expiry=near_exp,
        entry_time=ts,
        legs=[
            PositionLeg(c_far, Side.BUY, 65, LegRole.HEDGE, ProductType.NRML, 200.0, 25.0, "o1", current_price=200.0),
            PositionLeg(c_near, Side.SELL, 65, LegRole.SHORT, ProductType.NRML, 105.0, 35.0, "o2", current_price=105.0),
        ],
        max_loss_inr=6_500.0,
        target_pnl_inr=2_000.0,
        stop_loss_inr=2_000.0,
    )
    mtm = st.mark_to_market(near_chain)
    # Far leg: (209 - 200)*65 = +585; Near leg: (105 - 100.5)*65 = +292.5; charges=60 -> +817.5
    assert abs(mtm - 817.5) < 1e-6

    # Without secondary_chains, far leg MUST keep its last current_price rather than reading near_chain's 99.5!
    near_only = OptionChain("NIFTY", 25_000.0, near_exp, ts, {(25_000.0, OptionType.PE): q_near})
    assert near_only.get_quote_for_contract(c_far) is None

    # Intrabar worst MTM catches short spike (high=145 vs far high=245 -> near loses -2632.5, far gains +2860 -> wait check single credit spread)
    surf = compute_surface_metrics(near_chain)
    assert surf.term_slope is not None and surf.term_slope < 0  # Backwardation detected!


def test_intrabar_worst_mtm_catches_short_spike_hidden_at_close() -> None:
    ts = datetime(2026, 6, 17, 11, 0, tzinfo=IST)
    exp = date(2026, 6, 23)
    c_s = _make_contract(exp, 24_800.0, OptionType.PE)
    c_l = _make_contract(exp, 24_600.0, OptionType.PE)

    # Close looks calm (short=40, long=15 -> profitable), but intrabar HIGH spiked short to 130 vs long 55!
    q_s = OptionQuote(c_s, 40.0, 39.5, 40.5, 0.15, -0.22, 0.001, -6.0, 5.0, high=130.0, low=35.0)
    q_l = OptionQuote(c_l, 15.0, 14.5, 15.5, 0.16, -0.10, 0.0005, -3.0, 3.0, high=55.0, low=12.0)
    ch = OptionChain("NIFTY", 25_000.0, exp, ts, {(24_800.0, OptionType.PE): q_s, (24_600.0, OptionType.PE): q_l})

    st = OpenStructure(
        structure_id="s2",
        strategy_name="weekly_vrp_spread",
        underlying="NIFTY",
        expiry=exp,
        entry_time=ts,
        legs=[
            PositionLeg(c_l, Side.BUY, 65, LegRole.HEDGE, ProductType.NRML, 20.0, 24.0, "o1", current_price=20.0),
            PositionLeg(c_s, Side.SELL, 65, LegRole.SHORT, ProductType.NRML, 55.0, 30.0, "o2", current_price=55.0),
        ],
        max_loss_inr=10_000.0,
        target_pnl_inr=1_800.0,
        stop_loss_inr=2_275.0,
    )
    assert st.mark_to_market(ch) > 0  # Close looks like a winner!
    assert st.worst_intrabar_mtm(ch) < -2_275.0  # Intrabar spike clearly breached SL!


def test_round_strike_liquidity_selection_and_oi_analytics() -> None:
    ts = datetime(2026, 6, 17, 10, 0, tzinfo=IST)
    exp = date(2026, 6, 23)
    quotes = {}
    # 24850 half-strike is 0.001 closer to 0.22 delta, but 24800 round strike has 20x higher OI!
    for k, ot, dlt, oi, gm in [
        (24_800.0, OptionType.PE, -0.205, 4_000_000, 0.0008),
        (24_850.0, OptionType.PE, -0.221, 180_000, 0.0009),
        (25_000.0, OptionType.PE, -0.48, 6_000_000, 0.0012),
        (25_000.0, OptionType.CE, 0.52, 5_500_000, 0.0012),
        (25_200.0, OptionType.CE, 0.24, 5_000_000, 0.0009),
    ]:
        c = _make_contract(exp, k, ot)
        quotes[(k, ot)] = OptionQuote(c, 50.0, 49.5, 50.5, 0.15, dlt, gm, -5.0, 4.0, oi=oi, volume=oi // 2)
    ch = OptionChain("NIFTY", 25_000.0, exp, ts, quotes)

    picked = ch.find_by_delta(OptionType.PE, 0.22, prefer_round_strikes=True, round_step=100.0)
    assert picked is not None
    assert picked.contract.strike == 24_800.0

    oi_stats = analyze_option_chain_oi(ch)
    assert oi_stats.call_oi_wall == 25_000.0
    assert oi_stats.put_oi_wall == 25_000.0
    assert oi_stats.max_pain_strike == 25_000.0
    assert oi_stats.round_100_oi_share_pct > 95.0
    assert classify_oi_regime(50.0, 100_000) == "LONG_BUILDUP"
    assert classify_oi_regime(-50.0, 100_000) == "SHORT_BUILDUP"
    assert classify_oi_regime(50.0, -100_000) == "SHORT_COVERING"
    assert classify_oi_regime(-50.0, -100_000) == "LONG_UNWINDING"


def test_zero_lookahead_vix_lag_and_clean_ex_ante_event_calendar(tmp_path: Path) -> None:
    # Verify ex-post 2025-04-03 crash was removed from event calendar
    assert date(2025, 4, 3) not in DEFAULT_INDIA_EVENT_DATES

    # Verify VIX is strictly lagged T-1 in load_real_option_sessions
    spot_csv = tmp_path / "NIFTY_spot_30m.csv"
    vix_csv = tmp_path / "vix.csv"
    opt_csv = tmp_path / "NIFTY_2026-06-23_30m.csv"

    with vix_csv.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume", "vwap", "iv"])
        w.writerow(["2026-06-17T15:00:00+05:30", 25000, 25050, 24950, 25000, 1000, 25000, 0.13])
        w.writerow(["2026-06-18T15:00:00+05:30", 25000, 25050, 24500, 24600, 1000, 24800, 0.28])

    with spot_csv.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        w.writerow(["2026-06-17T09:00:00+05:30", 23000, 25020, 23000, 25000, 1000])  # pre-open glitch!
        w.writerow(["2026-06-17T10:00:00+05:30", 25000, 25020, 24980, 25000, 1000])
        w.writerow(["2026-06-18T10:00:00+05:30", 25000, 25010, 24950, 24990, 1000])

    with opt_csv.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "expiry", "strike", "option_type", "open", "high", "low", "close", "volume", "oi"])
        for ts_s in ("2026-06-17T09:00:00+05:30", "2026-06-17T10:00:00+05:30", "2026-06-18T10:00:00+05:30"):
            for st in range(24500, 25501, 100):
                w.writerow([ts_s, "2026-06-23", st, "CE", 100, 110, 95, max(5, 25100 - st), 5000, 200000])
                w.writerow([ts_s, "2026-06-23", st, "PE", 100, 115, 92, max(5, st - 24900), 5000, 200000])

    sessions = load_real_option_sessions(spot_csv, tmp_path, vix_csv=vix_csv, lag_vix_days=1)
    assert len(sessions) == 2
    # Pre-open 09:00 spot glitch (23000) MUST be sanitized to clean close (25000)
    preopen_bar = sessions[0][0][0]
    assert preopen_bar.open == 25000.0 and preopen_bar.low == 25000.0 and preopen_bar.high == 25000.0
    # On 2026-06-18 at 10:00 AM, bar.iv MUST be prior day's 0.13 (NOT today's 15:00 crash VIX 0.28!)
    assert sessions[1][0][0].iv == 0.13


def test_freeze_slicing_historical_lots_dsr_margin_and_sebi_t_minus_1_exit() -> None:
    from autotrader.data.instruments import previous_nse_trading_day

    assert slice_quantity_for_freeze(3900, 65, 1800) == [1755, 1755, 390]
    assert historical_lot_size("NIFTY", date(2024, 3, 1)) == 50
    assert historical_lot_size("NIFTY", date(2024, 7, 1)) == 25
    assert historical_lot_size("NIFTY", date(2025, 5, 1)) == 75
    assert historical_lot_size("NIFTY", date(2026, 2, 1)) == 65
    # May 1, 2024 was Maharashtra Day (NSE holiday) -> T-1 before May 2 expiry is Apr 30!
    assert previous_nse_trading_day(date(2024, 5, 2)) == date(2024, 4, 30)

    # DSR must penalize multiple trials
    dsr_1 = deflated_sharpe_ratio(1.5, num_observations=252, num_trials=1)
    dsr_20 = deflated_sharpe_ratio(1.5, num_observations=252, num_trials=20)
    assert dsr_1 > dsr_20

    # Calendar margin jumps sharply on near-leg expiry day per SEBI Feb 2025/2026 rule
    near_exp = date(2026, 6, 23)
    far_exp = date(2026, 6, 30)
    st = OpenStructure(
        structure_id="cal-m",
        strategy_name="calendar_diagonal",
        underlying="NIFTY",
        expiry=near_exp,
        entry_time=datetime(2026, 6, 17, 10, 0, tzinfo=IST),
        legs=[
            PositionLeg(_make_contract(far_exp, 25000, OptionType.PE), Side.BUY, 65, LegRole.HEDGE, ProductType.NRML, 200.0, 25.0, "o1"),
            PositionLeg(_make_contract(near_exp, 25000, OptionType.PE), Side.SELL, 65, LegRole.SHORT, ProductType.NRML, 110.0, 30.0, "o2"),
        ],
        max_loss_inr=5_850.0,
        target_pnl_inr=1_600.0,
        stop_loss_inr=1_750.0,
    )
    m_pre = estimate_structure_margin_inr(st, 25_000.0, date(2026, 6, 22))
    m_exp = estimate_structure_margin_inr(st, 25_000.0, date(2026, 6, 23))
    assert m_exp > m_pre * 2.5

    # Calendar strategy triggers SEBI T-1 exit on Monday 14:45 ahead of Tuesday expiry
    # AND on Tuesday Apr 30 14:45 ahead of May 2 expiry (skipping May 1 NSE holiday!)
    cal = CalendarDiagonalStrategy()
    assert cal._is_sebi_pre_expiry_cutoff(st, date(2026, 6, 22), datetime(2026, 6, 22, 14, 45).time()) is True
    assert cal._is_sebi_pre_expiry_cutoff(st, date(2026, 6, 22), datetime(2026, 6, 22, 11, 0).time()) is False
    st_hol = OpenStructure(
        structure_id="cal-hol",
        strategy_name="calendar_diagonal",
        underlying="NIFTY",
        expiry=date(2024, 5, 2),
        entry_time=datetime(2024, 4, 29, 10, 0, tzinfo=IST),
        legs=st.legs,
        max_loss_inr=5_850.0,
        target_pnl_inr=1_600.0,
        stop_loss_inr=1_750.0,
    )
    assert cal._is_sebi_pre_expiry_cutoff(st_hol, date(2024, 4, 30), datetime(2024, 4, 30, 14, 45).time()) is True


def test_disaster_sl_lifecycle_and_daemon_startup_warmup(tmp_path: Path) -> None:
    cfg = load_config(mode_override="PAPER")
    cfg.general.db_path = tmp_path / "test_sl.db"
    cfg.execution.place_broker_disaster_sl = True

    class PaperBrokerWithSL(PaperBroker):
        def __init__(self) -> None:
            super().__init__()
            self.placed_sls: list[str] = []
            self.cancelled_sls: list[str] = []

        def place_protective_sl(self, pos_leg: PositionLeg, trigger_multiple: float = 2.5) -> str:
            oid = f"SL-{len(self.placed_sls)+1}"
            self.placed_sls.append(oid)
            return oid

        def cancel_order(self, order_id: str) -> bool:
            if order_id.startswith("SL-"):
                self.cancelled_sls.append(order_id)
                return True
            return super().cancel_order(order_id)

    ts = datetime(2026, 6, 17, 10, 30, tzinfo=IST)
    exp = date(2026, 6, 23)
    c_l = _make_contract(exp, 24_600.0, OptionType.PE)
    c_s = _make_contract(exp, 24_800.0, OptionType.PE)
    chain = OptionChain(
        "NIFTY",
        25_000.0,
        exp,
        ts,
        {
            (24_600.0, OptionType.PE): OptionQuote(c_l, 20.0, 19.8, 20.2, 0.16, -0.10, 0.0005, -2.0, 3.0),
            (24_800.0, OptionType.PE): OptionQuote(c_s, 60.0, 59.8, 60.2, 0.15, -0.22, 0.0009, -5.0, 5.0),
        },
    )
    broker = PaperBrokerWithSL()
    broker.update_chain(chain)
    ledger = TradeLedger(cfg.general.db_path)
    engine = ExecutionEngine(cfg, broker, RiskManager(cfg), ledger, sleep_fn=lambda _: None, max_fill_polls=0)

    entry = MultiLegIntent(
        intent_id="ent-sl",
        strategy_name="weekly_vrp_spread",
        action=IntentAction.ENTRY,
        legs=[
            OrderLeg(c_l, Side.BUY, 65, LegRole.HEDGE, ProductType.NRML, OrderType.LIMIT, 22.0, client_tag="SLH1"),
            OrderLeg(c_s, Side.SELL, 65, LegRole.SHORT, ProductType.NRML, OrderType.LIMIT, 58.0, client_tag="SLS1"),
        ],
        max_defined_loss_inr=10_400.0,
        reason="test",
        timestamp=ts,
    )
    rep = engine.execute_intent(entry, chain=chain, now=ts)
    assert rep.success and rep.opened_structure is not None
    assert broker.placed_sls == ["SL-1"]
    assert any(l.protective_sl_order_id == "SL-1" for l in rep.opened_structure.legs)

    # Normal exit must cancel broker-side resting disaster SL BEFORE exiting
    ex = WeeklyVRPSpreadStrategy().build_exit_intent(rep.opened_structure, chain, "TEST_EXIT")
    ex_rep = engine.execute_intent(ex, chain=chain, now=ts + timedelta(minutes=10))
    assert ex_rep.success
    assert broker.cancelled_sls == ["SL-1"]
    ledger.close()

    # Verify recorder + candle aggregator + ticker stream
    rec = LiveOptionChainRecorder(out_dir=tmp_path / "rec", min_interval_seconds=0)
    assert rec.record(chain, vix=0.145) == 2
    assert rec.path_for_day("NIFTY", ts.date()).exists()

    agg = IntradayCandleAggregator(bar_minutes=5)
    b1 = agg.update(25_000.0, 1000, ts, vix=0.14)
    b2 = agg.update(25_040.0, 1500, ts + timedelta(minutes=1), vix=0.14)
    b3 = agg.update(24_980.0, 1200, ts + timedelta(minutes=2), vix=0.14)
    assert b3.open == 25_000.0 and b3.high == 25_040.0 and b3.low == 24_980.0 and b3.close == 24_980.0

    stream = KiteTickerStream("k", "t")
    stream.ingest_ticks([{"instrument_token": 12345, "last_price": 55.5, "oi": 100000, "volume": 5000}], now=ts)
    assert stream.latest_tick(12345) is not None and stream.latest_tick(12345).last_price == 55.5

    # Verify Daemon startup warmup seeds daily OHLC immediately (fixes 0-trades-forever bug!)
    warm_csv = tmp_path / "warm.csv"
    with warm_csv.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume", "vwap", "iv"])
        d0 = date(2026, 4, 1)
        for i in range(30):
            d = d0 + timedelta(days=i)
            if d.weekday() >= 5:
                continue
            w.writerow([f"{d.isoformat()}T15:15:00+05:30", 25000 + i * 5, 25060 + i * 5, 24950 + i * 5, 25020 + i * 5, 50000, 25010, 0.15])
    daemon = AutoTraderDaemon(cfg, strategy_name="weekly_vrp_spread")
    try:
        loaded = daemon.warmup_strategy(days=30, fallback_csv=warm_csv)
        assert loaded >= 20
        assert isinstance(daemon.strategy, WeeklyVRPSpreadStrategy)
        assert daemon.strategy._realized_vol() is not None
        assert daemon.strategy._sma(20) is not None
    finally:
        daemon.close()
