"""Realistic intraday option chain generator and historical CSV loader.

When historical option tick data is not yet purchased/exported, this module generates
deterministic, regime-diverse Indian index intraday sessions (quiet range days, trending
breakout days, volatile mean-reverting days, gap opens, volatility smile, realistic
bid-ask spreads) so strategies can be stress-tested honestly before touching real capital.

You can also load real historical underlying 5-minute CSV candles (`timestamp,open,high,low,close,volume,iv`)
and build Black-Scholes option chains directly on top of them.
"""

from __future__ import annotations

import csv
import math
import random
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from autotrader.data.instruments import (
    DEFAULT_SPECS,
    format_kite_option_symbol,
    next_weekly_expiry,
)
from autotrader.models import OptionChain, OptionContract, OptionQuote, OptionType, UnderlyingBar
from autotrader.pricing.black_scholes import bs_price_and_greeks

IST = ZoneInfo("Asia/Kolkata")


def build_option_chain_from_bar(
    bar: UnderlyingBar,
    underlying: str = "NIFTY",
    expiry: date | None = None,
    lot_size: int | None = None,
    strike_step: int | None = None,
    exchange: str | None = None,
    num_strikes_each_side: int = 12,
    min_dte_days: int = 1,
    risk_free_rate: float = 0.065,
    extra_strikes: set[float] | None = None,
) -> OptionChain:
    """Construct a realistic option chain with volatility smile & bid-ask spreads for a given bar."""
    spec = DEFAULT_SPECS.get(underlying.upper(), DEFAULT_SPECS["NIFTY"])
    exch = exchange or str(spec["exchange"])
    lot = lot_size or int(spec["lot_size"])
    step = strike_step or int(spec["strike_step"])

    ts = bar.timestamp if bar.timestamp.tzinfo else bar.timestamp.replace(tzinfo=IST)
    exp = expiry or next_weekly_expiry(ts.date(), underlying=underlying, min_dte_days=min_dte_days)
    expiry_dt = datetime(exp.year, exp.month, exp.day, 15, 30, tzinfo=IST)
    t_years = max(1.0 / (365.0 * 24.0 * 60.0), (expiry_dt - ts).total_seconds() / (365.0 * 86400.0))

    atm = round(bar.close / step) * step
    strike_set = {float(atm + i * step) for i in range(-num_strikes_each_side, num_strikes_each_side + 1)}
    if extra_strikes:
        strike_set.update(float(s) for s in extra_strikes)
    quotes: dict[tuple[float, OptionType], OptionQuote] = {}

    for strike in sorted(strike_set):
        if strike <= 0:
            continue
        i_dist = abs(strike - atm) / max(1, step)
        moneyness = (strike - bar.close) / bar.close
        # Typical Indian index skew: OTM puts trade richer than OTM calls + wing convexity
        skew = -0.35 * moneyness + 2.2 * (moneyness * moneyness)
        local_iv = max(0.08, min(0.85, bar.iv * (1.0 + skew)))

        for opt_type in (OptionType.CE, OptionType.PE):
            bs = bs_price_and_greeks(
                spot=bar.close,
                strike=strike,
                time_to_expiry_years=t_years,
                iv=local_iv,
                option_type=opt_type,
                risk_free_rate=risk_free_rate,
            )
            contract = OptionContract(
                tradingsymbol=format_kite_option_symbol(underlying, exp, strike, opt_type),
                exchange=exch,
                underlying=underlying.upper(),
                expiry=exp,
                strike=strike,
                option_type=opt_type,
                lot_size=lot,
                instrument_token=abs(hash((underlying, exp, strike, opt_type.value))) % 10_000_000,
            )
            ltp = contract.round_to_tick(bs.price)
            # Wider % spread on cheap far-OTM options, tighter near ATM
            half_spread = max(0.05, ltp * (0.0025 + 0.004 * abs(moneyness) * 10.0))
            bid = contract.round_to_tick(max(0.05, ltp - half_spread))
            ask = contract.round_to_tick(max(bid + 0.05, ltp + half_spread))

            quotes[(strike, opt_type)] = OptionQuote(
                contract=contract,
                ltp=ltp,
                bid=bid,
                ask=ask,
                iv=round(local_iv, 4),
                delta=round(bs.delta, 4),
                gamma=round(bs.gamma, 6),
                theta=round(bs.theta_per_day, 4),
                vega=round(bs.vega_per_pct, 4),
                oi=int(500_000 / (1.0 + i_dist * 0.4)),
                volume=int(150_000 / (1.0 + i_dist * 0.6)),
                timestamp=ts,
            )

    return OptionChain(
        underlying=underlying.upper(),
        spot_price=bar.close,
        expiry=exp,
        timestamp=ts,
        quotes=quotes,
    )


def generate_synthetic_sessions(
    num_days: int = 30,
    start_spot: float = 24_500.0,
    base_iv: float = 0.145,
    bar_minutes: int = 5,
    seed: int = 42,
    start_date: date | None = None,
) -> list[list[UnderlyingBar]]:
    """Generate deterministic multi-day 5-minute sessions across mixed market regimes.

    Regimes cycle randomly across:
      - range_bound (50%): mild intraday noise, ideal for mean-reversion/condors
      - trend_day (30%): directional drift after open, tests stop-losses on condors & rewards ORB/trend spreads
      - high_vol_reversal (20%): elevated IV + sharp whipsaw, stress-tests risk limits
    """
    rng = random.Random(seed)
    day = start_date or date(2026, 9, 1)
    sessions: list[list[UnderlyingBar]] = []
    spot = start_spot
    cur_iv = base_iv

    bars_per_day = int((6 * 60 + 15) / bar_minutes)  # 09:15 to 15:30 = 375 mins

    generated = 0
    while generated < num_days:
        if day.weekday() >= 5:
            day += timedelta(days=1)
            continue

        # Pick session regime
        u = rng.random()
        if u < 0.50:
            regime = "range"
            drift_daily = rng.gauss(0.0, 0.0015)
            vol_mult = rng.uniform(0.75, 1.05)
        elif u < 0.80:
            regime = "trend"
            direction = 1.0 if rng.random() < 0.52 else -1.0
            drift_daily = direction * rng.uniform(0.007, 0.016)
            vol_mult = rng.uniform(1.0, 1.35)
        else:
            regime = "whipsaw"
            drift_daily = rng.gauss(0.0, 0.004)
            vol_mult = rng.uniform(1.35, 1.85)

        # Overnight gap
        gap = rng.gauss(0.0002, 0.0045)
        spot = round(spot * (1.0 + gap), 2)
        cur_iv = max(0.09, min(0.38, 0.7 * cur_iv + 0.3 * (base_iv * vol_mult)))

        session_bars: list[UnderlyingBar] = []
        cum_pv = 0.0
        cum_vol = 0.0
        step_sigma = (cur_iv / math.sqrt(252.0 * bars_per_day)) * vol_mult
        step_drift = drift_daily / bars_per_day
        anchor = spot

        for idx in range(bars_per_day):
            ts = datetime.combine(day, time(9, 15), tzinfo=IST) + timedelta(minutes=idx * bar_minutes)
            open_px = spot
            # Regime-specific shock
            shock = rng.gauss(0.0, step_sigma)
            if regime == "range":
                reversion = -0.06 * (open_px - anchor) / anchor
                ret = step_drift + reversion + shock
            elif regime == "whipsaw":
                phase = 1.0 if idx < bars_per_day // 2 else -1.1
                ret = phase * 0.00055 + shock
            else:
                ret = step_drift + shock

            close_px = round(max(100.0, open_px * (1.0 + ret)), 2)
            wick = abs(rng.gauss(0.0, step_sigma * 0.6)) * open_px
            high_px = round(max(open_px, close_px) + wick, 2)
            low_px = round(max(50.0, min(open_px, close_px) - wick), 2)
            volume = float(int(rng.uniform(80_000, 260_000) * (1.6 if idx < 4 else 1.0)))

            typical = (high_px + low_px + close_px) / 3.0
            cum_pv += typical * volume
            cum_vol += volume
            vwap = round(cum_pv / cum_vol, 2)

            # Intraday IV reacts inversely to sharp drops
            bar_iv = max(0.08, min(0.45, cur_iv * (1.0 - 2.0 * ret)))
            session_bars.append(
                UnderlyingBar(
                    timestamp=ts,
                    open=open_px,
                    high=high_px,
                    low=low_px,
                    close=close_px,
                    volume=volume,
                    vwap=vwap,
                    iv=round(bar_iv, 4),
                )
            )
            spot = close_px

        sessions.append(session_bars)
        generated += 1
        day += timedelta(days=1)

    return sessions


def load_underlying_bars_csv(csv_path: str | Path, default_iv: float = 0.145) -> list[list[UnderlyingBar]]:
    """Load real historical intraday bars from CSV grouped by trading date.

    Expected columns: timestamp,open,high,low,close[,volume][,vwap][,iv]
    """
    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"Historical CSV not found: {path}")

    by_day: dict[date, list[UnderlyingBar]] = {}
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            ts = datetime.fromisoformat(row["timestamp"].strip())
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=IST)
            o = float(row["open"])
            h = float(row["high"])
            l_px = float(row["low"])
            c = float(row["close"])
            vol = float(row.get("volume") or 100_000.0)
            vwap = float(row.get("vwap") or 0.0)
            iv = float(row.get("iv") or default_iv)
            by_day.setdefault(ts.date(), []).append(
                UnderlyingBar(timestamp=ts, open=o, high=h, low=l_px, close=c, volume=vol, vwap=vwap, iv=iv)
            )

    sessions: list[list[UnderlyingBar]] = []
    for trading_day in sorted(by_day):
        bars = sorted(by_day[trading_day], key=lambda b: b.timestamp)
        # Backfill cumulative VWAP if CSV did not supply it
        cum_pv = 0.0
        cum_vol = 0.0
        enriched: list[UnderlyingBar] = []
        for b in bars:
            if b.vwap > 0:
                enriched.append(b)
            else:
                typical = (b.high + b.low + b.close) / 3.0
                cum_pv += typical * max(b.volume, 1.0)
                cum_vol += max(b.volume, 1.0)
                enriched.append(
                    UnderlyingBar(
                        timestamp=b.timestamp,
                        open=b.open,
                        high=b.high,
                        low=b.low,
                        close=b.close,
                        volume=b.volume,
                        vwap=round(cum_pv / cum_vol, 2),
                        iv=b.iv,
                    )
                )
        sessions.append(enriched)
    return sessions
