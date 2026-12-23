"""Tests for Black-Scholes Greeks/IV and FY 2026-27 Indian options cost model."""

from __future__ import annotations

import math

from autotrader.models import OptionType, Side
from autotrader.pricing.black_scholes import bs_price_and_greeks, implied_volatility
from autotrader.pricing.costs import calculate_option_order_cost, estimate_exercise_stt


def test_put_call_parity_and_greeks() -> None:
    spot = 24_500.0
    strike = 24_600.0
    t = 7.0 / 365.0
    iv = 0.16
    r = 0.065

    call = bs_price_and_greeks(spot, strike, t, iv, OptionType.CE, r)
    put = bs_price_and_greeks(spot, strike, t, iv, OptionType.PE, r)

    lhs = call.price - put.price
    rhs = spot - strike * math.exp(-r * t)
    assert abs(lhs - rhs) < 1e-4
    assert 0.0 < call.delta < 1.0
    assert -1.0 < put.delta < 0.0
    assert abs((call.delta - put.delta) - 1.0) < 1e-4
    assert call.gamma > 0
    assert call.theta_per_day < 0
    assert call.vega_per_pct > 0


def test_implied_volatility_roundtrip() -> None:
    spot = 25_000.0
    strike = 25_200.0
    t = 5.0 / 365.0
    true_iv = 0.195

    fair = bs_price_and_greeks(spot, strike, t, true_iv, OptionType.CE).price
    solved = implied_volatility(fair, spot, strike, t, OptionType.CE)
    assert abs(solved - true_iv) < 1e-3


def test_2026_zerodha_nfo_option_costs() -> None:
    # Sell 1 lot NIFTY (65 qty) @ INR 100 -> turnover = 6500
    sell_cost = calculate_option_order_cost(price=100.0, quantity=65, side=Side.SELL, exchange="NFO")
    assert sell_cost.turnover == 6500.0
    assert sell_cost.brokerage == 20.0
    # Apr 1, 2026 Budget STT = 0.15% on sell-side premium
    assert sell_cost.stt == round(6500.0 * 0.0015, 2)
    assert sell_cost.stamp_duty == 0.0
    assert sell_cost.gst > 3.6
    assert sell_cost.total > 35.0

    # Buy 1 lot NIFTY (65 qty) @ INR 100 -> no STT, pays stamp duty
    buy_cost = calculate_option_order_cost(price=100.0, quantity=65, side=Side.BUY, exchange="NFO")
    assert buy_cost.stt == 0.0
    assert buy_cost.stamp_duty == round(6500.0 * 0.00003, 2)
    assert buy_cost.total < sell_cost.total


def test_exercise_stt_trap_calculation() -> None:
    # ITM option expiring 100 pts ITM on 65 qty -> 0.15% of 6500 = 9.75
    assert estimate_exercise_stt(100.0, 65) == 9.75
