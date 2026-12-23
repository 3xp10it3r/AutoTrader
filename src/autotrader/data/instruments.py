"""Kite instruments parser and 2026 NSE/BSE index options expiry utilities.

Never hardcode lot sizes in live trading: Kite's daily `/instruments/{exchange}` CSV
contains authoritative lot sizes, strike prices, and holiday-adjusted expiry dates.
"""

from __future__ import annotations

import csv
from datetime import date, time as dt_time, timedelta
from pathlib import Path

from autotrader.models import OptionContract, OptionType


def exchange_fno_close_time(trade_date: date) -> dt_time:
    """Return authoritative NSE/BSE equity derivatives continuous close time (IST).

    Reflects SEBI Closing Auction Session (CAS) extensions:
    - Before 2026-08-03: 15:30 IST
    - 2026-08-03 to 2026-12-06 (CAS Phase 1): 15:40 IST
    - 2026-12-07 onward (CAS 2.0, SEBI circular HO/47/11/11(3)2025-MRD-POD2/I/23843/2026): 15:45 IST
    """
    if trade_date >= date(2026, 12, 7):
        return dt_time(15, 45)
    if trade_date >= date(2026, 8, 3):
        return dt_time(15, 40)
    return dt_time(15, 30)

# 2026 exchange specifications (used as offline defaults only; live mode parses Kite instruments)
DEFAULT_SPECS: dict[str, dict[str, int | str]] = {
    "NIFTY": {"exchange": "NFO", "lot_size": 65, "strike_step": 50, "weekly_weekday": 1},     # Tuesday
    "SENSEX": {"exchange": "BFO", "lot_size": 25, "strike_step": 100, "weekly_weekday": 3},   # Thursday (25 from Jan 2027)
    "BANKNIFTY": {"exchange": "NFO", "lot_size": 30, "strike_step": 100, "weekly_weekday": 1},  # Monthly last Tuesday
}


def next_weekly_expiry(as_of: date, underlying: str = "NIFTY", min_dte_days: int = 0) -> date:
    """Return the next weekly expiry date (Tue for NIFTY, Thu for SENSEX)."""
    spec = DEFAULT_SPECS.get(underlying.upper(), DEFAULT_SPECS["NIFTY"])
    target_wd = int(spec["weekly_weekday"])
    start = as_of + timedelta(days=max(0, min_dte_days))
    days_ahead = (target_wd - start.weekday()) % 7
    return start + timedelta(days=days_ahead)


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    if month == 12:
        next_month_first = date(year + 1, 1, 1)
    else:
        next_month_first = date(year, month + 1, 1)
    last_day = next_month_first - timedelta(days=1)
    back = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=back)


def next_monthly_expiry(as_of: date, underlying: str = "NIFTY", min_dte_days: int = 12) -> date:
    """Return the next monthly expiry (last Tue for NSE, last Thu for BSE) with >= min_dte_days."""
    spec = DEFAULT_SPECS.get(underlying.upper(), DEFAULT_SPECS["NIFTY"])
    target_wd = int(spec["weekly_weekday"])
    year, month = as_of.year, as_of.month
    for _ in range(4):
        exp = _last_weekday_of_month(year, month, target_wd)
        if (exp - as_of).days >= min_dte_days:
            return exp
        month += 1
        if month > 12:
            month = 1
            year += 1
    return _last_weekday_of_month(year, month, target_wd)


def format_kite_option_symbol(
    underlying: str,
    expiry: date,
    strike: float,
    option_type: OptionType,
) -> str:
    """Build a readable Kite-style weekly/monthly option tradingsymbol for offline simulation."""
    strike_int = int(round(strike))
    yy = str(expiry.year)[-2:]
    mon_code = str(expiry.month) if expiry.month <= 9 else {10: "O", 11: "N", 12: "D"}[expiry.month]
    dd = f"{expiry.day:02d}"
    return f"{underlying.upper()}{yy}{mon_code}{dd}{strike_int}{option_type.value}"


def load_kite_instruments_csv(
    csv_path: str | Path,
    underlying: str,
    exchange: str = "NFO",
) -> list[OptionContract]:
    """Parse Zerodha Kite `/instruments` CSV and return option contracts for `underlying`."""
    path = Path(csv_path)
    if not path.exists():
        return []

    contracts: list[OptionContract] = []
    target_name = underlying.upper()
    target_exch = exchange.upper()

    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if row.get("exchange", "").upper() != target_exch:
                continue
            if row.get("name", "").upper() != target_name:
                continue
            inst_type = row.get("instrument_type", "").upper()
            if inst_type not in ("CE", "PE"):
                continue
            raw_expiry = row.get("expiry", "").strip()
            if not raw_expiry:
                continue
            try:
                exp = date.fromisoformat(raw_expiry[:10])
                strike = float(row["strike"])
                lot_size = int(float(row["lot_size"]))
                token = int(row.get("instrument_token", 0) or 0)
                tick = float(row.get("tick_size", 0.05) or 0.05)
            except (KeyError, ValueError):
                continue

            contracts.append(
                OptionContract(
                    tradingsymbol=row["tradingsymbol"].strip(),
                    exchange=target_exch,
                    underlying=target_name,
                    expiry=exp,
                    strike=strike,
                    option_type=OptionType(inst_type),
                    lot_size=lot_size,
                    instrument_token=token,
                    tick_size=tick,
                )
            )
    return contracts


# Exchange quantity freeze limits (NSE/BSE F&O per single order leg, 2026)
QUANTITY_FREEZE_LIMITS: dict[str, int] = {
    "NIFTY": 1800,
    "BANKNIFTY": 600,
    "FINNIFTY": 1800,
    "MIDCPNIFTY": 2800,
    "SENSEX": 1000,
}


def quantity_freeze_limit(underlying: str) -> int:
    """Return single-order exchange quantity freeze cap for `underlying`."""
    return QUANTITY_FREEZE_LIMITS.get(underlying.upper(), 1800)


def historical_lot_size(underlying: str, as_of: date) -> int:
    """Return historically accurate NSE/BSE index lot size effective on `as_of`."""
    sym = underlying.upper()
    if sym == "NIFTY":
        if as_of < date(2024, 4, 26):
            return 50
        if as_of < date(2024, 11, 21):
            return 25
        if as_of < date(2025, 12, 31):
            return 75
        return 65
    if sym == "SENSEX":
        if as_of < date(2024, 11, 22):
            return 10
        if as_of < date(2026, 12, 31):
            return 20
        return 25
    if sym == "BANKNIFTY":
        if as_of < date(2024, 11, 21):
            return 15
        if as_of < date(2025, 12, 31):
            return 35
        return 30
    spec = DEFAULT_SPECS.get(sym, DEFAULT_SPECS["NIFTY"])
    return int(spec["lot_size"])


# Official NSE F&O market holidays (2024-2026) so SEBI T-1 pre-expiry exits never
# get stranded across a mid-week holiday (e.g. May 1 Maharashtra Day -> May 2 expiry).
NSE_MARKET_HOLIDAYS: frozenset[date] = frozenset(
    {
        # 2024
        date(2024, 1, 22), date(2024, 1, 26), date(2024, 3, 8), date(2024, 3, 25),
        date(2024, 3, 29), date(2024, 4, 11), date(2024, 4, 17), date(2024, 5, 1),
        date(2024, 5, 20), date(2024, 6, 17), date(2024, 7, 17), date(2024, 8, 15),
        date(2024, 10, 2), date(2024, 11, 1), date(2024, 11, 15), date(2024, 11, 20),
        date(2024, 12, 25),
        # 2025
        date(2025, 2, 26), date(2025, 3, 14), date(2025, 3, 31), date(2025, 4, 10),
        date(2025, 4, 14), date(2025, 4, 18), date(2025, 5, 1), date(2025, 8, 15),
        date(2025, 8, 27), date(2025, 10, 2), date(2025, 10, 21), date(2025, 10, 22),
        date(2025, 11, 5), date(2025, 12, 25),
        # 2026
        date(2026, 1, 26), date(2026, 3, 3), date(2026, 3, 26), date(2026, 3, 31),
        date(2026, 4, 3), date(2026, 4, 14), date(2026, 5, 1), date(2026, 5, 28),
        date(2026, 6, 26), date(2026, 9, 14), date(2026, 10, 2), date(2026, 10, 20),
        date(2026, 11, 10), date(2026, 11, 24), date(2026, 12, 25),
    }
)


def previous_nse_trading_day(
    as_of: date,
    holidays: frozenset[date] = NSE_MARKET_HOLIDAYS,
) -> date:
    """Return the last NSE trading day strictly before `as_of` (skipping weekends & holidays)."""
    d = as_of - timedelta(days=1)
    while d.weekday() >= 5 or d in holidays:
        d -= timedelta(days=1)
    return d



def select_expiry_contracts(
    contracts: list[OptionContract],
    as_of: date,
    min_dte_days: int = 0,
) -> tuple[date | None, list[OptionContract]]:
    """Select the nearest valid expiry with at least `min_dte_days` remaining."""
    cutoff = as_of + timedelta(days=max(0, min_dte_days))
    expiries = sorted({c.expiry for c in contracts if c.expiry >= cutoff})
    if not expiries:
        return None, []
    chosen = expiries[0]
    return chosen, [c for c in contracts if c.expiry == chosen]


def select_multi_expiry_contracts(
    contracts: list[OptionContract],
    as_of: date,
    count: int = 2,
    min_dte_days: int = 0,
    required_expiries: set[date] | None = None,
) -> dict[date, list[OptionContract]]:
    """Select the next `count` expiries plus any `required_expiries` (e.g. open positions)."""
    cutoff = as_of + timedelta(days=max(0, min_dte_days))
    avail = sorted({c.expiry for c in contracts if c.expiry >= cutoff})
    chosen = set(avail[: max(1, count)])
    if required_expiries:
        chosen.update(e for e in required_expiries if e >= as_of)
    by_exp: dict[date, list[OptionContract]] = {}
    for exp in sorted(chosen):
        exp_contracts = [c for c in contracts if c.expiry == exp]
        if exp_contracts:
            by_exp[exp] = exp_contracts
    return by_exp
