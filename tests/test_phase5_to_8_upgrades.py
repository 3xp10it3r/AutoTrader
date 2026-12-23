"""Comprehensive tests for Phases 5-8 deep-research upgrades:
- Dec 2026 SEBI CAS 2.0 calendar-aware 15:45 F&O market close
- 4-shock physically correlated OpenStructure.worst_intrabar_mtm
- Split RiskManager per-trade SL cap vs structural tail-wing cap
- Zero-parameter EWMA & Blended VIX/EWMA vol forecasting
- Strictly causal T-1 official NSE Participant-Wise OI feed & crash veto
- QISM 4-timestamp Implementation Shortfall ledger & engine logging
- CalendarProtectedCreditStrategy (SEBI T-1 holiday-safe exit, next-wk 2% wing)
- VIXCrushPutSpreadStrategy Pillai v2 (stabilization & crash-knife veto)
- WeeklyVRPSpreadStrategy v3 & CalendarDiagonalStrategy %-of-spot SENSEX scaling
- MultiSleevePortfolioStrategy (Arch A concurrent sleeves + state persistence)
- Antigravity MCP Phase 8 control-plane tools (sync_participant_oi, shortfall, live readiness)
"""

from __future__ import annotations

import csv
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from autotrader.broker.paper import PaperBroker
from autotrader.config import load_config
from autotrader.data.instruments import exchange_fno_close_time
from autotrader.data.market_sim import build_option_chain_from_bar
from autotrader.data.oi_analytics import ParticipantOIFeed
from autotrader.execution.engine import ExecutionEngine
from autotrader.execution.ledger import TradeLedger
from autotrader.mcp.server import AutoTraderMCPServer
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
    OrderType,
    PositionLeg,
    ProductType,
    Side,
    UnderlyingBar,
)
from autotrader.pricing.volatility import DailyOHLC, blended_vol_forecast, compute_surface_metrics, ewma_rv
from autotrader.risk.manager import RiskManager
from autotrader.strategies.cal_protected_credit import CalendarProtectedCreditStrategy
from autotrader.strategies.calendar_diagonal import CalendarDiagonalStrategy
from autotrader.strategies.multi_sleeve_portfolio import MultiSleevePortfolioStrategy
from autotrader.strategies.regime_portfolio import RegimeVRPPortfolioStrategy
from autotrader.strategies.vix_crush_put_spread import VIXCrushPutSpreadStrategy
from autotrader.strategies.weekly_vrp_spread import WeeklyVRPSpreadStrategy

IST = ZoneInfo("Asia/Kolkata")


def test_sebi_cas_2_0_calendar_aware_fno_close_time() -> None:
    assert exchange_fno_close_time(date(2026, 7, 31)) == dt_time(15, 30)
    assert exchange_fno_close_time(date(2026, 8, 3)) == dt_time(15, 40)
    assert exchange_fno_close_time(date(2026, 12, 6)) == dt_time(15, 40)
    assert exchange_fno_close_time(date(2026, 12, 7)) == dt_time(15, 45)
    assert exchange_fno_close_time(date(2027, 1, 15)) == dt_time(15, 45)

    cfg = load_config(mode_override="PAPER")
    assert cfg.market.market_close == "15:45"
    assert cfg.strategy.name == "multi_sleeve_portfolio"


def test_four_shock_correlated_worst_intrabar_mtm_catches_directional_straddle_spike() -> None:
    """Verify Rally (CE=hi, PE=lo) & Crash (PE=hi, CE=lo) shocks catch short-straddle moves
    even when close MTM and all-high MTM look benign."""
    ts = datetime(2026, 12, 23, 13, 0, tzinfo=IST)
    exp = date(2026, 12, 29)
    ce_c = OptionContract("NIFTY26D2925000CE", "NFO", "NIFTY", exp, 25000.0, OptionType.CE, 65)
    pe_c = OptionContract("NIFTY26D2925000PE", "NFO", "NIFTY", exp, 25000.0, OptionType.PE, 65)

    # Bar spiked sharply UP intrabar (CE spiked 100 -> 190 while PE dropped 100 -> 50), then reverted to 100/100 close
    chain = OptionChain(
        underlying="NIFTY",
        spot_price=25000.0,
        expiry=exp,
        timestamp=ts,
        quotes={
            (25000.0, OptionType.CE): OptionQuote(
                ce_c, ltp=100.0, bid=99.5, ask=100.5, iv=0.14, delta=0.5, gamma=0.001, theta=-10.0, vega=10.0, high=190.0, low=80.0
            ),
            (25000.0, OptionType.PE): OptionQuote(
                pe_c, ltp=100.0, bid=99.5, ask=100.5, iv=0.14, delta=-0.5, gamma=0.001, theta=-10.0, vega=10.0, high=115.0, low=50.0
            ),
        },
    )
    st = OpenStructure(
        structure_id="str-4shock",
        strategy_name="test",
        underlying="NIFTY",
        expiry=exp,
        entry_time=ts,
        legs=[
            PositionLeg(ce_c, Side.SELL, 65, LegRole.SHORT, ProductType.NRML, 100.0, 25.0, "o1", 100.0),
            PositionLeg(pe_c, Side.SELL, 65, LegRole.SHORT, ProductType.NRML, 100.0, 25.0, "o2", 100.0),
        ],
        max_loss_inr=30_000.0,
        target_pnl_inr=3_000.0,
        stop_loss_inr=2_500.0,
    )
    close_mtm = st.mark_to_market(chain)
    worst = st.worst_intrabar_mtm(chain)
    assert close_mtm > -200.0  # Close looks flat
    # Rally shock: CE sells @ 100 -> buyback 190.5 (-90.5), PE sells @ 100 -> buyback 50.5 (+49.5) => net -41*65 = -2665 - 50 chg
    assert worst <= -2_650.0


def test_risk_manager_split_tail_wing_vs_stop_loss_caps() -> None:
    cfg = load_config(mode_override="PAPER")
    rm = RiskManager(cfg)
    ts = datetime(2026, 12, 23, 10, 30, tzinfo=IST)
    bar = UnderlyingBar(ts, 25000, 25050, 24980, 25020, 100000, 25010, iv=0.14)
    chain = build_option_chain_from_bar(bar, underlying="NIFTY", lot_size=65, strike_step=50)
    short_q = chain.find_by_delta(OptionType.PE, 0.22)
    assert short_q is not None
    long_q = chain.get_quote(chain.nearest_strike(short_q.contract.strike - 500), OptionType.PE)
    assert long_q is not None

    legs = [
        OrderLeg(long_q.contract, Side.BUY, 65, LegRole.HEDGE, ProductType.NRML, OrderType.LIMIT, long_q.ask, client_tag="H1"),
        OrderLeg(short_q.contract, Side.SELL, 65, LegRole.SHORT, ProductType.NRML, OrderType.LIMIT, short_q.bid, client_tag="S1"),
    ]
    # 500pt wide-wing spread (~28.5k tail cap, ~4.2k SL) MUST be allowed under split RiskManager!
    wide_ok = MultiLegIntent(
        "i-ok", "weekly_vrp_spread", IntentAction.ENTRY, legs,
        max_defined_loss_inr=28_500.0, stop_loss_inr=4_200.0, target_pnl_inr=3_200.0,
        reason="wide wing", timestamp=ts,
    )
    res_ok = rm.evaluate_intent(wide_ok, chain, [], 0.0, 0, kill_switch_active=False)
    assert res_ok.allowed, res_ok.violations

    # Excessive strategy SL (> 8000 INR cap) MUST be blocked even when tail wing is fine!
    bad_sl = MultiLegIntent(
        "i-badsl", "weekly_vrp_spread", IntentAction.ENTRY, legs,
        max_defined_loss_inr=28_500.0, stop_loss_inr=9_500.0, target_pnl_inr=3_200.0,
        reason="excess sl", timestamp=ts,
    )
    res_bad_sl = rm.evaluate_intent(bad_sl, chain, [], 0.0, 0, kill_switch_active=False)
    assert not res_bad_sl.allowed
    assert any("per-trade SL cap" in v for v in res_bad_sl.violations)

    # Excessive structural tail wing (> 36000 INR cap) MUST be blocked!
    bad_wing = MultiLegIntent(
        "i-badw", "weekly_vrp_spread", IntentAction.ENTRY, legs,
        max_defined_loss_inr=45_000.0, stop_loss_inr=4_200.0, target_pnl_inr=3_200.0,
        reason="excess tail wing", timestamp=ts,
    )
    res_bad_w = rm.evaluate_intent(bad_wing, chain, [], 0.0, 0, kill_switch_active=False)
    assert not res_bad_w.allowed
    assert any("tail-wing cap" in v for v in res_bad_w.violations)


def test_ewma_and_blended_vol_forecast() -> None:
    bars: list[DailyOHLC] = []
    px = 24000.0
    for i in range(25):
        nxt = px * (1.005 if i % 2 == 0 else 0.995)
        bars.append(DailyOHLC(open=px, high=max(px, nxt) * 1.002, low=min(px, nxt) * 0.998, close=nxt))
        px = nxt

    ew = ewma_rv(bars, lam=0.94, lookback=20)
    assert ew is not None and 0.05 < ew < 0.25
    bl = blended_vol_forecast(0.18, bars, vix_weight=0.50)
    assert bl is not None
    assert abs(bl - (0.5 * 0.18 + 0.5 * ew)) < 1e-6

    ts = datetime(2026, 12, 23, 10, 0, tzinfo=IST)
    chain = build_option_chain_from_bar(
        UnderlyingBar(ts, px, px, px, px, 1e5, px, iv=0.18), underlying="NIFTY", lot_size=65, strike_step=50
    )
    surf = compute_surface_metrics(chain, bars, vix_decimal=0.18)
    assert surf.ewma_rv_val is not None
    assert surf.blended_rv is not None
    assert surf.blended_vrp is not None


def test_participant_oi_feed_strictly_causal_t_minus_1_and_veto(tmp_path: Path) -> None:
    csv_file = tmp_path / "poi.csv"
    cols = [
        "date", "client_type", "fut_idx_long", "fut_idx_short", "fut_idx_net",
        "opt_call_long", "opt_call_short", "opt_call_net",
        "opt_put_long", "opt_put_short", "opt_put_net",
    ]
    start = date(2026, 1, 1)
    with csv_file.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for i in range(25):
            d = start + timedelta(days=i)
            # Calm for first 23 days, massive FII Put buying spike on day 24 (2026-01-25)
            fii_put = 500_000 if i == 24 else 10_000 + (i % 3) * 1_000
            for ctype, cn, pn in [("FII", 5_000, fii_put), ("Client", 2_000, 2_000), ("Pro", -7_000, -fii_put - 2_000)]:
                w.writerow({
                    "date": d.isoformat(), "client_type": ctype,
                    "fut_idx_long": 1000, "fut_idx_short": 1000, "fut_idx_net": 0,
                    "opt_call_long": max(0, cn), "opt_call_short": max(0, -cn), "opt_call_net": cn,
                    "opt_put_long": max(0, pn), "opt_put_short": max(0, -pn), "opt_put_net": pn,
                })

    feed = ParticipantOIFeed(csv_path=csv_file, lookback=20)
    assert len(feed) == 25

    # On 2026-01-25 (the day OF the spike), strictly T-1 signal must read 2026-01-24 (NO look-ahead!) -> ALLOWED
    sig_same = feed.get_signal(date(2026, 1, 25))
    assert sig_same is not None
    assert sig_same.source_date == date(2026, 1, 24)
    allowed_same, _ = feed.check_vol_explosion_veto(date(2026, 1, 25))
    assert allowed_same

    # On 2026-01-26 (day AFTER the spike), T-1 signal reads 2026-01-25 -> VETOED!
    sig_next = feed.get_signal(date(2026, 1, 26))
    assert sig_next is not None
    assert sig_next.source_date == date(2026, 1, 25)
    assert sig_next.fii_pcr_z > 3.0
    allowed_next, reason = feed.check_vol_explosion_veto(date(2026, 1, 26))
    assert not allowed_next
    assert "FII put-buying surge veto" in reason


def test_execution_shortfall_qism_recording_in_engine() -> None:
    cfg = load_config(mode_override="PAPER")
    cfg.execution.paper_slippage_bps = 15.0
    broker = PaperBroker(initial_cash=200_000.0, slippage_bps=15.0)
    ledger = TradeLedger(":memory:")
    engine = ExecutionEngine(cfg, broker, RiskManager(cfg), ledger, sleep_fn=lambda _: None, max_fill_polls=0)

    ts = datetime(2026, 12, 23, 10, 30, tzinfo=IST)
    bar = UnderlyingBar(ts, 25000, 25040, 24980, 25020, 100000, 25010, iv=0.14)
    chain = build_option_chain_from_bar(bar, underlying="NIFTY", lot_size=65, strike_step=50)
    broker.update_chain(chain)

    sq = chain.find_by_delta(OptionType.PE, 0.22)
    assert sq is not None
    lq = chain.get_quote(chain.nearest_strike(sq.contract.strike - 500), OptionType.PE)
    assert lq is not None
    intent = MultiLegIntent(
        "i-qism", "weekly_vrp_spread", IntentAction.ENTRY,
        [
            OrderLeg(lq.contract, Side.BUY, 65, LegRole.HEDGE, ProductType.NRML, OrderType.LIMIT, lq.ask * 1.02, client_tag="QH1"),
            OrderLeg(sq.contract, Side.SELL, 65, LegRole.SHORT, ProductType.NRML, OrderType.LIMIT, max(0.05, sq.bid * 0.98), client_tag="QS1"),
        ],
        max_defined_loss_inr=28_000.0, stop_loss_inr=4_000.0, target_pnl_inr=3_000.0,
        reason="qism test", timestamp=ts,
    )
    rep = engine.execute_intent(intent, chain=chain, now=ts)
    assert rep.success
    summary = ledger.execution_shortfall_summary()
    assert summary["num_legs"] == 2
    assert summary["mean_shortfall_bps"] > 0.0
    assert summary["total_slippage_inr"] > 0.0
    ledger.close()


def _make_daily_warmup(n: int = 55, start_px: float = 24000.0, end_px: float = 25000.0, iv: float = 0.14) -> list[UnderlyingBar]:
    bars: list[UnderlyingBar] = []
    d0 = date(2026, 1, 1)
    for i in range(n):
        px = start_px + (end_px - start_px) * (i / max(1, n - 1))
        bars.append(UnderlyingBar(
            datetime(d0.year, d0.month, d0.day, 15, 0, tzinfo=IST) + timedelta(days=i),
            open=px * 0.999, high=px * 1.003, low=px * 0.997, close=px, volume=100000, vwap=px, iv=iv,
        ))
    return bars


def test_cal_protected_credit_entry_and_holiday_safe_sebi_t1_exit() -> None:
    strat = CalendarProtectedCreditStrategy(lots=1, params={"min_vrp": -0.50, "use_participant_oi_veto": False})
    strat.warmup(_make_daily_warmup(n=30, start_px=24500.0, end_px=25000.0, iv=0.14))

    # Build a 2-expiry chain (near=Thu May 2, 2024; far=Thu May 9, 2024; note May 1 is NSE Holiday!)
    ts_ent = datetime(2024, 4, 29, 10, 30, tzinfo=IST)
    bar_ent = UnderlyingBar(ts_ent, 25000, 25040, 24980, 25020, 1e5, 25010, iv=0.15)
    near_exp = date(2024, 5, 2)
    far_exp = date(2024, 5, 9)
    near_ch = build_option_chain_from_bar(bar_ent, "NIFTY", expiry=near_exp, lot_size=65, strike_step=50, num_strikes_each_side=20)
    far_ch = build_option_chain_from_bar(bar_ent, "NIFTY", expiry=far_exp, lot_size=65, strike_step=50, num_strikes_each_side=20)
    near_ch.secondary_chains = {far_exp: far_ch}

    intents = strat.evaluate(bar_ent, near_ch, [])
    assert len(intents) == 1
    ent = intents[0]
    assert ent.is_defined_risk()
    # Verify long hedge is strictly next-week expiry while short is near-week expiry!
    long_leg = next(l for l in ent.legs if l.side == Side.BUY)
    short_leg = next(l for l in ent.legs if l.side == Side.SELL)
    assert long_leg.contract.expiry == far_exp
    assert short_leg.contract.expiry == near_exp
    assert abs(short_leg.contract.strike - long_leg.contract.strike) >= 400.0

    # Because May 1, 2024 is Maharashtra Day holiday, SEBI T-1 exit MUST fire on April 30 @ 14:30!
    st = OpenStructure(
        "str-cp1", strat.name, "NIFTY", near_exp, ts_ent,
        [
            PositionLeg(long_leg.contract, Side.BUY, 65, LegRole.HEDGE, ProductType.NRML, long_leg.limit_price, 25.0, "o1", long_leg.limit_price),
            PositionLeg(short_leg.contract, Side.SELL, 65, LegRole.SHORT, ProductType.NRML, short_leg.limit_price, 25.0, "o2", short_leg.limit_price),
        ],
        ent.max_defined_loss_inr, ent.target_pnl_inr, ent.stop_loss_inr, dict(ent.metadata),
    )
    ts_apr30 = datetime(2024, 4, 30, 14, 30, tzinfo=IST)
    bar_apr30 = UnderlyingBar(ts_apr30, 25000, 25020, 24980, 25010, 1e5, 25000, iv=0.15)
    ch_apr30 = build_option_chain_from_bar(bar_apr30, "NIFTY", expiry=near_exp, lot_size=65, strike_step=50, num_strikes_each_side=20)
    ch_apr30.secondary_chains = {far_exp: build_option_chain_from_bar(bar_apr30, "NIFTY", expiry=far_exp, lot_size=65, strike_step=50, num_strikes_each_side=20)}
    exits = strat.evaluate(bar_apr30, ch_apr30, [st])
    assert len(exits) == 1
    assert exits[0].action == IntentAction.EXIT
    assert "SEBI_T_MINUS_1" in exits[0].reason


def test_pillai_v2_enters_on_stabilized_high_vix_and_blocks_falling_knife() -> None:
    strat = VIXCrushPutSpreadStrategy(lots=1, params={"use_participant_oi_veto": False})
    strat.warmup(_make_daily_warmup(n=55, start_px=24500.0, end_px=25000.0, iv=0.17))

    ts = datetime(2026, 12, 23, 11, 0, tzinfo=IST)
    exp = date(2026, 12, 29)

    # Falling knife: VIX spikes to 0.22 (> 1.12 * 0.17 = 0.1904) -> MUST BLOCK!
    bar_knife = UnderlyingBar(ts, 24950, 25020, 24940, 25010, 1e5, 24990, iv=0.22)
    ch_knife = build_option_chain_from_bar(bar_knife, "NIFTY", expiry=exp, lot_size=65, strike_step=50, num_strikes_each_side=24)
    assert strat.evaluate(bar_knife, ch_knife, []) == []

    # Red candle at stabilized High VIX (0.175) -> MUST BLOCK!
    bar_red = UnderlyingBar(ts, 25020, 25030, 24950, 24960, 1e5, 24990, iv=0.175)
    ch_red = build_option_chain_from_bar(bar_red, "NIFTY", expiry=exp, lot_size=65, strike_step=50, num_strikes_each_side=24)
    assert strat.evaluate(bar_red, ch_red, []) == []

    # Stabilized green candle at High VIX (0.175) above SMA50 -> MUST ENTER with ~500pt (2%) wide wing!
    bar_ok = UnderlyingBar(ts, 24960, 25040, 24950, 25030, 1e5, 25000, iv=0.175)
    ch_ok = build_option_chain_from_bar(bar_ok, "NIFTY", expiry=exp, lot_size=65, strike_step=50, num_strikes_each_side=24)
    intents = strat.evaluate(bar_ok, ch_ok, [])
    assert len(intents) == 1
    assert intents[0].is_defined_risk()
    assert intents[0].metadata["wing_width"] >= 400.0


def test_sensex_pct_spot_normalization_for_vrp_v3_and_calendar() -> None:
    # Verify WeeklyVRPSpreadStrategy v3 scales wing to ~1600pt (2% of 80,000 SENSEX) & allow_pre_expiry_slot defaults False
    vrp = WeeklyVRPSpreadStrategy(lots=1, params={"round_step": 200.0, "min_vrp": -0.50, "use_participant_oi_veto": False})
    assert vrp.allow_pre_expiry_slot is False
    assert RegimeVRPPortfolioStrategy(lots=1)._vrp_strat.allow_pre_expiry_slot is False

    vrp.warmup(_make_daily_warmup(n=30, start_px=79000.0, end_px=80000.0, iv=0.15))
    ts = datetime(2026, 12, 21, 10, 30, tzinfo=IST)  # Mon
    exp = date(2026, 12, 24)  # Thu SENSEX expiry
    bar = UnderlyingBar(ts, 80000, 80100, 79900, 80050, 1e5, 80020, iv=0.15)
    ch = build_option_chain_from_bar(bar, "SENSEX", expiry=exp, lot_size=25, strike_step=100, exchange="BFO", num_strikes_each_side=30)
    intents = vrp.evaluate(bar, ch, [])
    assert len(intents) == 1
    assert intents[0].metadata["wing_width"] >= 1200.0

    # Verify CalendarDiagonalStrategy accepts SENSEX debit (~500+ pts) via %-of-spot bounds
    cal = CalendarDiagonalStrategy(lots=1, params={"option_type": "CE", "round_step": 200.0, "min_backwardation": -0.50, "use_participant_oi_veto": False})
    cal.warmup(_make_daily_warmup(n=25, start_px=79500.0, end_px=80000.0, iv=0.16))
    far_exp = date(2026, 12, 31)
    ch.secondary_chains = {
        far_exp: build_option_chain_from_bar(bar, "SENSEX", expiry=far_exp, lot_size=25, strike_step=100, exchange="BFO", num_strikes_each_side=20)
    }
    cal_intents = cal.evaluate(bar, ch, [])
    assert len(cal_intents) == 1
    assert cal_intents[0].is_defined_risk()


def test_multi_sleeve_portfolio_and_phase8_mcp_tools(tmp_path: Path) -> None:
    # Verify MultiSleevePortfolioStrategy builds Arch A sleeves, propagates warmup/state, and tags sleeve metadata
    port = MultiSleevePortfolioStrategy(lots=1)
    assert port.sleeve_names == ["cal_protected_credit", "vix_crush_put_spread"]
    port.warmup(_make_daily_warmup(n=55, start_px=24500.0, end_px=25000.0, iv=0.17))
    st_dict = port.export_state()
    assert set(st_dict.keys()) == {"cal_protected_credit", "vix_crush_put_spread"}
    port.restore_state(st_dict)

    # Verify Phase 8 Antigravity MCP tools respond cleanly
    cfg = load_config(mode_override="PAPER")
    cfg.general.db_path = tmp_path / "mcp_test.db"
    server = AutoTraderMCPServer(cfg)

    oi_res = server.call_tool("sync_participant_oi", {"sync_online": False})
    assert "short_vol_allowed_today" in oi_res
    assert "total_days" in oi_res

    sf_res = server.call_tool("get_execution_shortfall_report", {"limit": 50})
    assert sf_res["num_legs"] == 0
    assert sf_res["gate_under_30_bps"] is True

    ready_res = server.call_tool("check_live_readiness", {})
    assert ready_res["active_strategy"] == "multi_sleeve_portfolio"
    assert ready_res["gates"]["market_close_covers_sebi_cas_2_0"] is True
    assert ready_res["gates"]["defined_risk_enforced"] is True
