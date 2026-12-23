"""Downloaders and loaders for REAL historical NSE/BSE option chain CSVs.

Supports two free, public sources of real exchange option prices:
1. Official NSE India UDiFF F&O Bhavcopy archives (`nsearchives.nseindia.com`):
   Daily official exchange option chains (every strike, expiry, OHLC, OI, volume, lot size).
2. Hugging Face `thetrademarkk/india-index-options-1m` (CC-BY-NC-4.0):
   1-minute OHLCV + OI bars for NIFTY, BANKNIFTY, and SENSEX spot + option chains (~2021-2026),
   exported into clean CSV files per expiry (at 1m, 5m, or 15m resolution).
"""

from __future__ import annotations

import csv
import io
import json
import urllib.error
import urllib.request
import zipfile
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from autotrader.data.instruments import DEFAULT_SPECS, format_kite_option_symbol
from autotrader.models import (
    OptionChain,
    OptionContract,
    OptionQuote,
    OptionType,
    UnderlyingBar,
)
from autotrader.pricing.black_scholes import bs_price_and_greeks, implied_volatility

IST = ZoneInfo("Asia/Kolkata")
HF_DATASET = "thetrademarkk/india-index-options-1m"
HF_API_BASE = f"https://huggingface.co/api/datasets/{HF_DATASET}/tree/main"
HF_RAW_BASE = f"https://huggingface.co/datasets/{HF_DATASET}/resolve/main"
NSE_BHAVCOPY_URL = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{yyyymmdd}_F_0000.csv.zip"


def download_nse_bhavcopy(
    from_date: date,
    to_date: date,
    underlying: str = "NIFTY",
    out_csv: str | Path = "data/nse_bhavcopy/nifty_bhavcopy.csv",
    timeout: int = 12,
) -> dict[str, Any]:
    """Download official NSE India UDiFF F&O Bhavcopy daily option chain CSVs for a date range.

    Works for dates >= 2024-01-01 (NSE UDiFF schema). Skips weekends and exchange holidays cleanly.
    """
    target = underlying.upper()
    out_path = Path(out_csv)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    days_downloaded = 0
    days_skipped = 0

    cur = from_date
    while cur <= to_date:
        if cur.weekday() >= 5:
            cur += timedelta(days=1)
            continue

        yyyymmdd = cur.strftime("%Y%m%d")
        url = NSE_BHAVCOPY_URL.format(yyyymmdd=yyyymmdd)
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AutoTrader/0.1",
                "Referer": "https://www.nseindia.com/",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_zip = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 404):
                days_skipped += 1
                cur += timedelta(days=1)
                continue
            raise RuntimeError(f"NSE Bhavcopy HTTP {exc.code} on {cur}: {exc}") from exc
        except urllib.error.URLError:
            days_skipped += 1
            cur += timedelta(days=1)
            continue

        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            csv_name = zf.namelist()[0]
            with zf.open(csv_name) as fh:
                reader = csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8"))
                day_rows = 0
                for r in reader:
                    if r.get("TckrSymb", "").strip().upper() != target:
                        continue
                    # IDO = Index Options, STO = Stock Options
                    if r.get("FinInstrmTp", "").strip().upper() not in ("IDO", "STO"):
                        continue
                    opt_tp = r.get("OptnTp", "").strip().upper()
                    if opt_tp not in ("CE", "PE"):
                        continue
                    rows.append(
                        {
                            "trade_date": r.get("TradDt", cur.isoformat()).strip(),
                            "underlying": target,
                            "expiry": r.get("XpryDt", "").strip()[:10],
                            "strike": float(r.get("StrkPric") or 0.0),
                            "option_type": opt_tp,
                            "open": float(r.get("OpnPric") or 0.0),
                            "high": float(r.get("HghPric") or 0.0),
                            "low": float(r.get("LwPric") or 0.0),
                            "close": float(r.get("ClsPric") or 0.0),
                            "settlement": float(r.get("SttlmPric") or 0.0),
                            "spot": float(r.get("UndrlygPric") or 0.0),
                            "open_interest": int(float(r.get("OpnIntrst") or 0)),
                            "change_in_oi": int(float(r.get("ChngInOpnIntrst") or 0)),
                            "volume": int(float(r.get("TtlTradgVol") or 0)),
                            "lot_size": int(float(r.get("NewBrdLotQty") or 65)),
                        }
                    )
                    day_rows += 1
                if day_rows > 0:
                    days_downloaded += 1

        cur += timedelta(days=1)

    fieldnames = [
        "trade_date",
        "underlying",
        "expiry",
        "strike",
        "option_type",
        "open",
        "high",
        "low",
        "close",
        "settlement",
        "spot",
        "open_interest",
        "change_in_oi",
        "volume",
        "lot_size",
    ]
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    return {
        "source": "nse_official_udiff_bhavcopy",
        "underlying": target,
        "from_date": from_date.isoformat(),
        "to_date": to_date.isoformat(),
        "days_downloaded": days_downloaded,
        "days_skipped_holidays": days_skipped,
        "total_option_rows": len(rows),
        "csv_path": str(out_path),
    }


def _download_bytes(url: str, timeout: int = 45, retries: int = 4) -> bytes:
    import time

    last_exc: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": "AutoTrader/0.1"}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def download_hf_option_chains(
    underlying: str = "NIFTY",
    from_expiry: str = "2026-01-01",
    to_expiry: str = "2026-07-31",
    out_dir: str | Path = "data/real_options/NIFTY",
    bar_minutes: int = 15,
    max_expiries: int = 200,
) -> dict[str, Any]:
    """Download real 1-minute NSE/BSE option chains from Hugging Face and export clean CSVs.

    Requires `pyarrow` (`pip install pyarrow`). Exports:
      - `<out_dir>/<UNDERLYING>_spot_<bar_minutes>m.csv`
      - `<out_dir>/<UNDERLYING>_<EXPIRY>_<bar_minutes>m.csv` for each expiry in range.
    """
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise RuntimeError("`pyarrow` is required to convert Hugging Face parquet files: pip install pyarrow") from exc

    sym = underlying.upper()
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    # 1. List available expiries
    tree_raw = _download_bytes(f"{HF_API_BASE}/options/{sym}")
    items = json.loads(tree_raw.decode("utf-8"))
    expiries: list[tuple[str, str]] = []
    for it in items:
        p = str(it.get("path", ""))
        if not p.endswith(".parquet"):
            continue
        exp_str = Path(p).stem
        size = int(it.get("size", 0))
        # Skip tiny stub files (< 200 KB) that only contain sparse contracts
        if from_expiry <= exp_str <= to_expiry and size >= 200_000:
            expiries.append((exp_str, p))
    expiries.sort()
    expiries = expiries[:max_expiries]

    # 2. Download & export spot index CSV aligned to requested window
    spot_csv = out_path / f"{sym}_spot_{bar_minutes}m.csv"
    spot_bytes = _download_bytes(f"{HF_RAW_BASE}/index/{sym}.parquet", timeout=45)
    spot_table = pq.read_table(io.BytesIO(spot_bytes))

    # Compute earliest trading day we need (45 days before from_expiry for warm-up)
    min_day = (date.fromisoformat(from_expiry) - timedelta(days=45)).isoformat()
    max_day = to_expiry

    spot_buckets: dict[datetime, list[tuple[float, float, float, float]]] = {}
    ts_col = spot_table.column("timestamp").to_pylist()
    o_col = spot_table.column("open").to_pylist()
    h_col = spot_table.column("high").to_pylist()
    l_col = spot_table.column("low").to_pylist()
    c_col = spot_table.column("close").to_pylist()
    td_col = spot_table.column("trading_day").to_pylist()

    for ts_val, o, h, l_px, c, td in zip(ts_col, o_col, h_col, l_col, c_col, td_col):
        if td < min_day or td > max_day or c is None:
            continue
        dt = ts_val.astimezone(IST)
        # Exclude NSE pre-open call auction (< 09:15) and post-close indicative prints
        # Calendar-aware for SEBI CAS 2.0 F&O extension (15:30 -> 15:40 Aug 2026 -> 15:45 Dec 7, 2026)
        from autotrader.data.instruments import exchange_fno_close_time

        if dt.time() < dt_time(9, 15) or dt.time() >= exchange_fno_close_time(dt.date()):
            continue
        bucket_min = (dt.minute // bar_minutes) * bar_minutes
        bucket_ts = dt.replace(minute=bucket_min, second=0, microsecond=0)
        spot_buckets.setdefault(bucket_ts, []).append((float(o), float(h), float(l_px), float(c)))

    spot_rows = 0
    with spot_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for bts in sorted(spot_buckets):
            vals = spot_buckets[bts]
            w.writerow(
                [
                    bts.isoformat(),
                    round(vals[0][0], 2),
                    round(max(v[1] for v in vals), 2),
                    round(min(v[2] for v in vals), 2),
                    round(vals[-1][3], 2),
                    100000.0,
                ]
            )
            spot_rows += 1

    # 3. Download each expiry parquet in parallel and export resampled option chain CSV
    from concurrent.futures import ThreadPoolExecutor

    def _process_expiry(item: tuple[str, str]) -> tuple[str, int]:
        exp_str, rel_path = item
        exp_csv = out_path / f"{sym}_{exp_str}_{bar_minutes}m.csv"
        if exp_csv.exists() and exp_csv.stat().st_size > 1000:
            # Already downloaded — count rows quickly and resume cleanly
            with exp_csv.open("r", encoding="utf-8") as fh:
                return str(exp_csv), max(0, sum(1 for _ in fh) - 1)

        opt_bytes = _download_bytes(f"{HF_RAW_BASE}/{rel_path}", timeout=45)
        tbl = pq.read_table(io.BytesIO(opt_bytes))
        o_ts = tbl.column("timestamp").to_pylist()
        o_open = tbl.column("open").to_pylist()
        o_high = tbl.column("high").to_pylist()
        o_low = tbl.column("low").to_pylist()
        o_close = tbl.column("close").to_pylist()
        o_vol = tbl.column("volume").to_pylist()
        o_oi = tbl.column("open_interest").to_pylist()
        o_strike = tbl.column("strike").to_pylist()
        o_type = tbl.column("option_type").to_pylist()
        exp_dt = date.fromisoformat(exp_str)

        agg: dict[tuple[datetime, int, str], list[Any]] = {}
        for ts_val, op, hi, lo, cl, vol, oi, st, ot in zip(
            o_ts, o_open, o_high, o_low, o_close, o_vol, o_oi, o_strike, o_type
        ):
            if cl is None or float(cl) <= 0:
                continue
            dt = ts_val.astimezone(IST)
            if dt.time() < dt_time(9, 15) or dt.time() >= dt_time(15, 30):
                continue
            if (exp_dt - dt.date()).days > 14:
                continue
            bucket_min = (dt.minute // bar_minutes) * bar_minutes
            bts = dt.replace(minute=bucket_min, second=0, microsecond=0)
            key = (bts, int(st), str(ot))
            prev = agg.get(key)
            if prev is None:
                agg[key] = [float(op), float(hi), float(lo), float(cl), int(vol or 0), int(oi or 0)]
            else:
                prev[1] = max(prev[1], float(hi))
                prev[2] = min(prev[2], float(lo))
                prev[3] = float(cl)
                prev[4] += int(vol or 0)
                if oi:
                    prev[5] = int(oi)

        rows_written = 0
        with exp_csv.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["timestamp", "expiry", "strike", "option_type", "open", "high", "low", "close", "volume", "oi"])
            for (bts, st, ot) in sorted(agg):
                v = agg[(bts, st, ot)]
                w.writerow([bts.isoformat(), exp_str, st, ot, round(v[0], 2), round(v[1], 2), round(v[2], 2), round(v[3], 2), v[4], v[5]])
                rows_written += 1
        return str(exp_csv), rows_written

    exported_files: list[str] = []
    total_opt_rows = 0
    with ThreadPoolExecutor(max_workers=3) as pool:
        for csv_path_str, row_count in pool.map(_process_expiry, expiries):
            exported_files.append(csv_path_str)
            total_opt_rows += row_count

    return {
        "source": f"huggingface:{HF_DATASET}",
        "underlying": sym,
        "bar_minutes": bar_minutes,
        "spot_csv": str(spot_csv),
        "spot_bars": spot_rows,
        "expiries_exported": len(exported_files),
        "total_option_rows": total_opt_rows,
        "out_dir": str(out_path),
        "files": exported_files,
    }


def estimate_liquidity_half_spread(
    ltp: float,
    strike: float,
    oi: int,
    dte_days: float,
    base_half_spread_pct: float = 0.0025,
) -> float:
    """Estimate realistic NSE option half-spread from strike liquidity, OI, price, and DTE.

    - 500- and 100-multiple round strikes with deep OI quote tightly (~0.15%–0.30%).
    - Thin 50-pt half-strikes and low-OI / cheap far-OTM wings quote significantly wider.
    """
    strike_int = int(round(strike))
    if strike_int % 500 == 0:
        granularity_mult = 0.85
    elif strike_int % 100 == 0:
        granularity_mult = 1.00
    else:
        granularity_mult = 1.65  # 50-pt half-strikes carry ~17% of OI with wider live spreads

    oi_mult = 1.0
    if oi <= 0:
        oi_mult = 1.50
    elif oi < 50_000:
        oi_mult = 1.40
    elif oi < 250_000:
        oi_mult = 1.15
    elif oi >= 2_000_000:
        oi_mult = 0.85

    dte_mult = 1.25 if dte_days < 0.7 else 1.0
    price_floor = 0.05 if ltp < 15.0 else (0.10 if ltp < 50.0 else 0.15)
    pct = base_half_spread_pct * granularity_mult * oi_mult * dte_mult
    if ltp < 10.0:
        pct = max(pct, 0.015)  # Cheap far-OTM wings have coarse tick-grid spreads
    return max(price_floor, ltp * pct)


def _build_single_expiry_chain(
    sym: str,
    exch: str,
    lot: int,
    ts: datetime,
    bar_close: float,
    expiry: date,
    raw_legs: list[tuple[float, OptionType, float, float, float, int, int]],
    max_moneyness_pct: float,
    estimated_half_spread_pct: float,
    use_liquidity_spread: bool,
) -> OptionChain | None:
    from autotrader.pricing.black_scholes import (
        DEFAULT_RISK_FREE_RATE,
        black76_implied_volatility,
        black76_price_and_greeks,
        infer_synthetic_forward,
    )

    expiry_dt = datetime(expiry.year, expiry.month, expiry.day, 15, 30, tzinfo=IST)
    t_years = max(
        1.0 / (365.0 * 24.0 * 60.0),
        (expiry_dt - ts).total_seconds() / (365.0 * 86400.0),
    )
    dte_days = t_years * 365.0

    # Infer model-free put-call-parity synthetic forward F = K + exp(rT)*(C - P)
    parity_map: dict[tuple[float, OptionType], float] = {
        (strike, opt_type): close_px
        for strike, opt_type, close_px, _hi, _lo, _vol, _oi in raw_legs
        if abs(strike - bar_close) / bar_close <= 0.03 and close_px > 0.5
    }
    forward = infer_synthetic_forward(
        parity_map,
        spot_fallback=bar_close,
        time_to_expiry_years=t_years,
        risk_free_rate=DEFAULT_RISK_FREE_RATE,
    )

    quotes: dict[tuple[float, OptionType], OptionQuote] = {}
    for strike, opt_type, close_px, high_px, low_px, vol, oi in raw_legs:
        if abs(strike - bar_close) / bar_close > max_moneyness_pct:
            continue
        contract = OptionContract(
            tradingsymbol=format_kite_option_symbol(sym, expiry, strike, opt_type),
            exchange=exch,
            underlying=sym,
            expiry=expiry,
            strike=strike,
            option_type=opt_type,
            lot_size=lot,
        )
        ltp = contract.round_to_tick(close_px)
        hi = contract.round_to_tick(max(high_px, close_px)) if high_px > 0 else ltp
        lo = contract.round_to_tick(min(low_px, close_px)) if low_px > 0 else ltp
        if use_liquidity_spread:
            half = estimate_liquidity_half_spread(
                ltp, strike, oi, dte_days, base_half_spread_pct=estimated_half_spread_pct
            )
        else:
            half = max(0.05, ltp * estimated_half_spread_pct)
        bid = contract.round_to_tick(max(0.05, ltp - half))
        ask = contract.round_to_tick(max(bid + 0.05, ltp + half))
        iv = black76_implied_volatility(
            ltp, forward, strike, t_years, opt_type, risk_free_rate=DEFAULT_RISK_FREE_RATE
        )
        b76 = black76_price_and_greeks(
            forward, strike, t_years, max(iv, 0.04), opt_type, risk_free_rate=DEFAULT_RISK_FREE_RATE
        )
        quotes[(strike, opt_type)] = OptionQuote(
            contract=contract,
            ltp=ltp,
            bid=bid,
            ask=ask,
            iv=round(iv, 4),
            delta=round(b76.delta, 4),
            gamma=round(b76.gamma, 6),
            theta=round(b76.theta_per_day, 4),
            vega=round(b76.vega_per_pct, 4),
            oi=oi,
            volume=vol,
            timestamp=ts,
            high=hi,
            low=lo,
        )

    if not quotes:
        return None
    return OptionChain(
        underlying=sym,
        spot_price=bar_close,
        expiry=expiry,
        timestamp=ts,
        quotes=quotes,
        forward_price=forward,
    )


def load_real_option_sessions(
    spot_csv: str | Path,
    option_csv_dir: str | Path,
    underlying: str = "NIFTY",
    exchange: str | None = None,
    lot_size: int | None = None,
    min_dte_days: int = 0,
    estimated_half_spread_pct: float = 0.0025,
    vix_csv: str | Path | None = None,
    max_moneyness_pct: float = 0.055,
    bar_suffix: str | None = None,
    lag_vix_days: int = 1,
    max_expiries_per_bar: int = 2,
    use_historical_lot_sizes: bool = False,
    use_liquidity_spread: bool = True,
) -> list[list[tuple[UnderlyingBar, OptionChain]]]:
    """Load real historical spot + real exchange option CSVs into replayable multi-expiry sessions.

    Upgrades over naive loaders:
    1. **Black-76 off synthetic forward** (`F = K + exp(rT)(C - P)`): eliminates ATM put-call IV parity error.
    2. **Zero VIX look-ahead bias**: lags daily India VIX by `lag_vix_days=1` (prior close) instead of
       injecting day-T closing VIX onto day-T morning entry bars.
    3. **Multi-expiry surface**: retains up to `max_expiries_per_bar` expiries (`secondary_chains`)
       so calendar/diagonal spreads and term-structure slopes run on 100% real prices.
    4. **Intrabar OHLC preserved**: stores real bar `high` and `low` on every `OptionQuote`.
    5. **Liquidity-calibrated spreads**: widens spreads on thin 50-pt half-strikes and low-OI wings.
    """
    from autotrader.data.instruments import historical_lot_size

    spec = DEFAULT_SPECS.get(underlying.upper(), DEFAULT_SPECS["NIFTY"])
    exch = exchange or str(spec["exchange"])
    fixed_lot = lot_size or int(spec["lot_size"])
    sym = underlying.upper()

    # Daily India VIX lookup (strictly lagged by `lag_vix_days` to eliminate look-ahead bias!)
    raw_vix_by_day: dict[date, float] = {}
    if vix_csv and Path(vix_csv).exists():
        with Path(vix_csv).open("r", encoding="utf-8", newline="") as fh:
            for r in csv.DictReader(fh):
                try:
                    d_v = datetime.fromisoformat(r["timestamp"]).date()
                    iv_v = float(r.get("iv") or 0.0)
                    if iv_v > 0:
                        raw_vix_by_day[d_v] = iv_v
                except (KeyError, ValueError):
                    continue

    sorted_vix_days = sorted(raw_vix_by_day)
    vix_by_day: dict[date, float] = {}
    lag = max(0, int(lag_vix_days))
    for idx, d_v in enumerate(sorted_vix_days):
        src_idx = max(0, idx - lag)
        vix_by_day[d_v] = raw_vix_by_day[sorted_vix_days[src_idx]]

    # 1. Load spot bars (sanitize legacy <09:15 buckets whose open/high/low absorbed
    # NSE pre-open indicative equity auction prints, which otherwise inflate OHLC RV by 2x!)
    spot_by_ts: dict[datetime, UnderlyingBar] = {}
    with Path(spot_csv).open("r", encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            ts = datetime.fromisoformat(r["timestamp"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=IST)
            cl = float(r["close"])
            if ts.time() < dt_time(9, 15):
                op = hi = lo = cl
            else:
                op = float(r["open"])
                hi = float(r["high"])
                lo = float(r["low"])
            spot_by_ts[ts] = UnderlyingBar(
                timestamp=ts,
                open=op,
                high=hi,
                low=lo,
                close=cl,
                volume=float(r.get("volume") or 100_000.0),
            )

    # 2. Load option rows indexed by (timestamp, expiry) preserving OHLC + volume + OI
    opt_dir = Path(option_csv_dir)
    pattern = f"{sym}_*_{bar_suffix}.csv" if bar_suffix else f"{sym}_*_*.csv"
    csv_files = sorted(
        p for p in opt_dir.glob(pattern) if "_spot_" not in p.name
    )
    chains_raw: dict[tuple[datetime, date], list[tuple[float, OptionType, float, float, float, int, int]]] = {}
    for cf in csv_files:
        with cf.open("r", encoding="utf-8", newline="") as fh:
            for r in csv.DictReader(fh):
                ts = datetime.fromisoformat(r["timestamp"])
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=IST)
                if ts not in spot_by_ts:
                    continue
                exp = date.fromisoformat(r["expiry"][:10])
                cl = float(r["close"])
                if cl <= 0:
                    continue
                hi = float(r.get("high") or cl)
                lo = float(r.get("low") or cl)
                chains_raw.setdefault((ts, exp), []).append(
                    (
                        float(r["strike"]),
                        OptionType(r["option_type"].upper()),
                        cl,
                        hi,
                        lo,
                        int(float(r.get("volume") or 0)),
                        int(float(r.get("oi") or 0)),
                    )
                )

    exps_by_ts: dict[datetime, list[date]] = {}
    for ts, exp in chains_raw:
        exps_by_ts.setdefault(ts, []).append(exp)
    for ts in exps_by_ts:
        exps_by_ts[ts] = sorted(set(exps_by_ts[ts]))

    # 3. Assemble day-grouped multi-expiry sessions with Black-76 IV/Greeks
    by_day: dict[date, list[tuple[UnderlyingBar, OptionChain]]] = {}
    for ts in sorted(exps_by_ts):
        bar = spot_by_ts[ts]
        valid_exps = [e for e in exps_by_ts[ts] if (e - ts.date()).days >= min_dte_days]
        if not valid_exps:
            continue
        lot = historical_lot_size(sym, ts.date()) if use_historical_lot_sizes else fixed_lot

        primary_chain: OptionChain | None = None
        secondary: dict[date, OptionChain] = {}
        for exp in valid_exps[: max(1, max_expiries_per_bar)]:
            raw_legs = chains_raw[(ts, exp)]
            if len(raw_legs) < 10:
                continue
            built = _build_single_expiry_chain(
                sym=sym,
                exch=exch,
                lot=lot,
                ts=ts,
                bar_close=bar.close,
                expiry=exp,
                raw_legs=raw_legs,
                max_moneyness_pct=max_moneyness_pct,
                estimated_half_spread_pct=estimated_half_spread_pct,
                use_liquidity_spread=use_liquidity_spread,
            )
            if built is None:
                continue
            if primary_chain is None:
                primary_chain = built
            else:
                secondary[exp] = built

        if primary_chain is None:
            continue
        primary_chain.secondary_chains = secondary

        atm_iv = round(primary_chain.atm_iv(), 4) or 0.14
        bar_vix = vix_by_day.get(ts.date(), atm_iv)
        enriched_bar = UnderlyingBar(
            timestamp=bar.timestamp,
            open=bar.open,
            high=bar.high,
            low=bar.low,
            close=bar.close,
            volume=bar.volume,
            vwap=bar.close,
            iv=bar_vix,
        )
        by_day.setdefault(ts.date(), []).append((enriched_bar, primary_chain))

    # Backfill cumulative intraday VWAP per trading day
    sessions: list[list[tuple[UnderlyingBar, OptionChain]]] = []
    for d in sorted(by_day):
        day_items = by_day[d]
        cum_pv = 0.0
        cum_vol = 0.0
        out_day: list[tuple[UnderlyingBar, OptionChain]] = []
        for b, ch in day_items:
            typical = (b.high + b.low + b.close) / 3.0
            v = max(b.volume, 1.0)
            cum_pv += typical * v
            cum_vol += v
            out_day.append(
                (
                    UnderlyingBar(
                        timestamp=b.timestamp,
                        open=b.open,
                        high=b.high,
                        low=b.low,
                        close=b.close,
                        volume=b.volume,
                        vwap=round(cum_pv / cum_vol, 2),
                        iv=b.iv,
                    ),
                    ch,
                )
            )
        sessions.append(out_day)
    return sessions
