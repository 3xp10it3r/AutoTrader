"""Pure-Python Black-76 (Indian F&O forward) & Black-Scholes pricing, Greeks, and IV solvers.

Indian NSE/BSE index options settle against the forward/futures price implied by put-call
parity (`F = K + exp(rT) * (C - P)`), NOT cash spot with an arbitrary carry rate.
Black-76 eliminates put-call IV parity distortion and produces accurate forward deltas/Greeks.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Mapping

from autotrader.models import OptionType

SQRT_2PI = math.sqrt(2.0 * math.pi)
SQRT_2 = math.sqrt(2.0)
DEFAULT_RISK_FREE_RATE = 0.06  # RBI Repo Rate (Dec 2026: 6.0%)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / SQRT_2))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / SQRT_2PI


def cdf_d1_neg_to_put(d1: float) -> float:
    return _norm_cdf(d1) - 1.0


@dataclass(frozen=True)
class BSResult:
    price: float
    delta: float
    gamma: float
    theta_per_day: float
    vega_per_pct: float


def infer_synthetic_forward(
    strike_prices: Mapping[tuple[float, OptionType], float],
    spot_fallback: float,
    time_to_expiry_years: float,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
    num_pairs: int = 3,
) -> float:
    """Recover the model-free synthetic forward `F = K + exp(rT) * (C - P)` from ATM strike pairs.

    Uses the median across the nearest `num_pairs` strikes around `spot_fallback` where both
    CE and PE have positive quotes, protecting against single-strike stale ticks.
    """
    if spot_fallback <= 0:
        return spot_fallback
    t = max(0.0, time_to_expiry_years)
    exp_rt = math.exp(risk_free_rate * t)

    strikes = sorted(
        {
            k
            for (k, ot), px in strike_prices.items()
            if ot == OptionType.CE
            and px > 0.5
            and strike_prices.get((k, OptionType.PE), 0.0) > 0.5
        },
        key=lambda k: abs(k - spot_fallback),
    )
    estimates: list[float] = []
    for k in strikes[: max(1, num_pairs)]:
        c_px = strike_prices[(k, OptionType.CE)]
        p_px = strike_prices[(k, OptionType.PE)]
        f_est = k + exp_rt * (c_px - p_px)
        # Sanity bound: forward within +/- 5% of cash spot
        if 0.95 * spot_fallback <= f_est <= 1.05 * spot_fallback:
            estimates.append(f_est)

    if not estimates:
        return spot_fallback * exp_rt
    return round(statistics.median(estimates), 2)


def black76_price_and_greeks(
    forward: float,
    strike: float,
    time_to_expiry_years: float,
    iv: float,
    option_type: OptionType,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
) -> BSResult:
    """Compute European option fair value & Greeks under Black-76 (priced off synthetic forward).

    - `delta` is discounted futures/forward delta `exp(-rT) * N(d1)` (CE) or `exp(-rT) * (N(d1)-1)` (PE).
    - `theta_per_day` is calendar-day theta (per 1 day decay).
    - `vega_per_pct` is option price change for a +1 percentage point (0.01) move in IV.
    """
    if forward <= 0 or strike <= 0:
        raise ValueError("Forward and strike must be positive.")

    t = max(time_to_expiry_years, 0.0)
    sigma = max(iv, 1e-6)

    if t <= 1e-9:
        if option_type == OptionType.CE:
            intrinsic = max(0.0, forward - strike)
            delta = 1.0 if forward > strike else (0.5 if forward == strike else 0.0)
        else:
            intrinsic = max(0.0, strike - forward)
            delta = -1.0 if forward < strike else (-0.5 if forward == strike else 0.0)
        return BSResult(price=intrinsic, delta=delta, gamma=0.0, theta_per_day=0.0, vega_per_pct=0.0)

    sqrt_t = math.sqrt(t)
    d1 = (math.log(forward / strike) + 0.5 * sigma * sigma * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t

    pdf_d1 = _norm_pdf(d1)
    disc = math.exp(-risk_free_rate * t)

    if option_type == OptionType.CE:
        cdf_d1 = _norm_cdf(d1)
        cdf_d2 = _norm_cdf(d2)
        undiscounted = forward * cdf_d1 - strike * cdf_d2
        price = disc * undiscounted
        delta = disc * cdf_d1
    else:
        cdf_neg_d1 = _norm_cdf(-d1)
        cdf_neg_d2 = _norm_cdf(-d2)
        undiscounted = strike * cdf_neg_d2 - forward * cdf_neg_d1
        price = disc * undiscounted
        delta = disc * cdf_d1_neg_to_put(d1)

    theta_annual = (
        -disc * (forward * pdf_d1 * sigma) / (2.0 * sqrt_t)
        + risk_free_rate * price
    )
    gamma = disc * pdf_d1 / (forward * sigma * sqrt_t)
    vega_per_pct = (disc * forward * pdf_d1 * sqrt_t) / 100.0
    return BSResult(
        price=max(0.05, price),
        delta=delta,
        gamma=gamma,
        theta_per_day=theta_annual / 365.0,
        vega_per_pct=vega_per_pct,
    )


def black76_implied_volatility(
    market_price: float,
    forward: float,
    strike: float,
    time_to_expiry_years: float,
    option_type: OptionType,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
    tol: float = 1e-4,
    max_iter: int = 35,
) -> float:
    """Solve Black-76 implied volatility using safeguarded Newton-Raphson + bisection."""
    if market_price <= 0 or time_to_expiry_years <= 1e-9 or forward <= 0 or strike <= 0:
        return 0.0

    disc = math.exp(-risk_free_rate * time_to_expiry_years)
    intrinsic = (
        disc * max(0.0, forward - strike)
        if option_type == OptionType.CE
        else disc * max(0.0, strike - forward)
    )
    if market_price <= intrinsic + 1e-6:
        return 0.01

    low, high = 0.01, 3.5
    sigma = 0.16
    for _ in range(max_iter):
        res = black76_price_and_greeks(
            forward, strike, time_to_expiry_years, sigma, option_type, risk_free_rate
        )
        diff = res.price - market_price
        if abs(diff) < tol:
            return sigma
        if diff > 0:
            high = sigma
        else:
            low = sigma

        vega = res.vega_per_pct * 100.0
        if vega > 1e-4:
            cand = sigma - diff / vega
            if low < cand < high:
                sigma = cand
                continue
        sigma = 0.5 * (low + high)
        if high - low < 1e-4:
            return sigma
    return 0.5 * (low + high)


def bs_price_and_greeks(
    spot: float,
    strike: float,
    time_to_expiry_years: float,
    iv: float,
    option_type: OptionType,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
) -> BSResult:
    """Compute European option fair price and Greeks under spot Black-Scholes.

    Retained for backward compatibility & synthetic testing; Indian live/real-chain
    pricing should prefer `black76_price_and_greeks` off the synthetic forward.
    """
    if spot <= 0 or strike <= 0:
        raise ValueError("Spot and strike must be positive.")

    t = max(time_to_expiry_years, 0.0)
    sigma = max(iv, 1e-6)

    if t <= 1e-9:
        if option_type == OptionType.CE:
            intrinsic = max(0.0, spot - strike)
            delta = 1.0 if spot > strike else (0.5 if spot == strike else 0.0)
        else:
            intrinsic = max(0.0, strike - spot)
            delta = -1.0 if spot < strike else (-0.5 if spot == strike else 0.0)
        return BSResult(price=intrinsic, delta=delta, gamma=0.0, theta_per_day=0.0, vega_per_pct=0.0)

    sqrt_t = math.sqrt(t)
    d1 = (math.log(spot / strike) + (risk_free_rate + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t

    pdf_d1 = _norm_pdf(d1)
    disc = math.exp(-risk_free_rate * t)

    if option_type == OptionType.CE:
        cdf_d1 = _norm_cdf(d1)
        cdf_d2 = _norm_cdf(d2)
        price = spot * cdf_d1 - strike * disc * cdf_d2
        delta = cdf_d1
        theta_annual = (
            -(spot * pdf_d1 * sigma) / (2.0 * sqrt_t)
            - risk_free_rate * strike * disc * cdf_d2
        )
    else:
        cdf_neg_d1 = _norm_cdf(-d1)
        cdf_neg_d2 = _norm_cdf(-d2)
        price = strike * disc * cdf_neg_d2 - spot * cdf_neg_d1
        delta = cdf_d1_neg_to_put(d1)
        theta_annual = (
            -(spot * pdf_d1 * sigma) / (2.0 * sqrt_t)
            + risk_free_rate * strike * disc * cdf_neg_d2
        )

    gamma = pdf_d1 / (spot * sigma * sqrt_t)
    vega_per_pct = (spot * pdf_d1 * sqrt_t) / 100.0
    return BSResult(
        price=max(0.05, price),
        delta=delta,
        gamma=gamma,
        theta_per_day=theta_annual / 365.0,
        vega_per_pct=vega_per_pct,
    )


def implied_volatility(
    market_price: float,
    spot: float,
    strike: float,
    time_to_expiry_years: float,
    option_type: OptionType,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
    tol: float = 1e-4,
    max_iter: int = 35,
) -> float:
    """Solve Spot Black-Scholes implied volatility using safeguarded Newton-Raphson + bisection."""
    if market_price <= 0 or time_to_expiry_years <= 1e-9 or spot <= 0 or strike <= 0:
        return 0.0

    disc = math.exp(-risk_free_rate * time_to_expiry_years)
    intrinsic = (
        max(0.0, spot - strike * disc)
        if option_type == OptionType.CE
        else max(0.0, strike * disc - spot)
    )
    if market_price <= intrinsic + 1e-6:
        return 0.01

    low, high = 0.01, 3.5
    sigma = 0.16
    for _ in range(max_iter):
        res = bs_price_and_greeks(
            spot, strike, time_to_expiry_years, sigma, option_type, risk_free_rate
        )
        diff = res.price - market_price
        if abs(diff) < tol:
            return sigma
        if diff > 0:
            high = sigma
        else:
            low = sigma

        vega = res.vega_per_pct * 100.0
        if vega > 1e-4:
            cand = sigma - diff / vega
            if low < cand < high:
                sigma = cand
                continue
        sigma = 0.5 * (low + high)
        if high - low < 1e-4:
            return sigma
    return 0.5 * (low + high)
