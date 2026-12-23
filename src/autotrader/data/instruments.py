"""Kite instruments parser and 2026 NSE/BSE index options expiry utilities.

Never hardcode lot sizes in live trading: Kite's daily `/instruments/{exchange}` CSV
contains authoritative lot sizes, strike prices, and holiday-adjusted expiry dates.
"""

from __future__ import annotations

import csv
from datetime import date, timedelta
from pathlib import Path

from autotrader.models import OptionContract, OptionType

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
