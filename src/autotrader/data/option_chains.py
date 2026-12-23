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
from datetime import date, datetime, timedelta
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


def load_real_option_sessions(
    spot_csv: str | Path,
    option_csv_dir: str | Path,
    underlying: str = "NIFTY",
    exchange: str | None = None,
    lot_size: int | None = None,
    min_dte_days: int = 0,
    estimated_half_spread_pct: float = 0.0035,
    vix_csv: str | Path | None = None,
    max_moneyness_pct: float = 0.055,
    bar_suffix: str | None = None,
) -> list[list[tuple[UnderlyingBar, OptionChain]]]:
    """Load real historical spot + real exchange option CSVs into replayable sessions.

    Computes real implied volatility & Black-Scholes Greeks directly from the ACTUAL
    exchange traded option prices (NOT reconstructed from India VIX!). If `vix_csv`
    is supplied, `bar.iv` carries real India VIX while each contract `quote.iv`
    carries its own real market-implied volatility.
    """
    spec = DEFAULT_SPECS.get(underlying.upper(), DEFAULT_SPECS["NIFTY"])
    exch = exchange or str(spec["exchange"])
    lot = lot_size or int(spec["lot_size"])
    sym = underlying.upper()

    # Optional India VIX daily lookup
    vix_by_day: dict[date, float] = {}
    if vix_csv and Path(vix_csv).exists():
        with Path(vix_csv).open("r", encoding="utf-8", newline="") as fh:
            for r in csv.DictReader(fh):
                try:
                    d_v = datetime.fromisoformat(r["timestamp"]).date()
                    iv_v = float(r.get("iv") or 0.0)
                    if iv_v > 0:
                        vix_by_day[d_v] = iv_v
                except (KeyError, ValueError):
                    continue

    # 1. Load spot bars
    spot_by_ts: dict[datetime, UnderlyingBar] = {}
    with Path(spot_csv).open("r", encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            ts = datetime.fromisoformat(r["timestamp"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=IST)
            spot_by_ts[ts] = UnderlyingBar(
                timestamp=ts,
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=float(r.get("volume") or 100_000.0),
            )

    # 2. Load option rows indexed by (timestamp, expiry)
    opt_dir = Path(option_csv_dir)
    pattern = f"{sym}_*_{bar_suffix}.csv" if bar_suffix else f"{sym}_*_*.csv"
    csv_files = sorted(
        p for p in opt_dir.glob(pattern) if "_spot_" not in p.name
    )
    chains_raw: dict[tuple[datetime, date], list[tuple[float, OptionType, float, int, int]]] = {}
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
                chains_raw.setdefault((ts, exp), []).append(
                    (
                        float(r["strike"]),
                        OptionType(r["option_type"].upper()),
                        cl,
                        int(float(r.get("volume") or 0)),
                        int(float(r.get("oi") or 0)),
                    )
                )

    # Group available expiries per timestamp
    exps_by_ts: dict[datetime, list[date]] = {}
    for ts, exp in chains_raw:
        exps_by_ts.setdefault(ts, []).append(exp)
    for ts in exps_by_ts:
        exps_by_ts[ts] = sorted(set(exps_by_ts[ts]))

    # 3. Assemble day-grouped sessions with real OptionQuotes + real market-implied IV/Greeks
    by_day: dict[date, list[tuple[UnderlyingBar, OptionChain]]] = {}
    for ts in sorted(exps_by_ts):
        bar = spot_by_ts[ts]
        valid_exps = [e for e in exps_by_ts[ts] if (e - ts.date()).days >= min_dte_days]
        if not valid_exps:
            continue
        chosen_exp = valid_exps[0]
        raw_legs = chains_raw[(ts, chosen_exp)]
        if len(raw_legs) < 10:
            continue

        expiry_dt = datetime(chosen_exp.year, chosen_exp.month, chosen_exp.day, 15, 30, tzinfo=IST)
        t_years = max(1.0 / (365.0 * 24.0 * 60.0), (expiry_dt - ts).total_seconds() / (365.0 * 86400.0))

        quotes: dict[tuple[float, OptionType], OptionQuote] = {}
        atm_ivs: list[float] = []
        for strike, opt_type, close_px, vol, oi in raw_legs:
            if abs(strike - bar.close) / bar.close > max_moneyness_pct:
                continue
            contract = OptionContract(
                tradingsymbol=format_kite_option_symbol(sym, chosen_exp, strike, opt_type),
                exchange=exch,
                underlying=sym,
                expiry=chosen_exp,
                strike=strike,
                option_type=opt_type,
                lot_size=lot,
            )
            ltp = contract.round_to_tick(close_px)
            half = max(0.05, ltp * estimated_half_spread_pct)
            bid = contract.round_to_tick(max(0.05, ltp - half))
            ask = contract.round_to_tick(max(bid + 0.05, ltp + half))
            iv = implied_volatility(ltp, bar.close, strike, t_years, opt_type)
            bs = bs_price_and_greeks(bar.close, strike, t_years, max(iv, 0.05), opt_type)
            if abs(strike - bar.close) / bar.close <= 0.01 and 0.05 < iv < 0.80:
                atm_ivs.append(iv)

            quotes[(strike, opt_type)] = OptionQuote(
                contract=contract,
                ltp=ltp,
                bid=bid,
                ask=ask,
                iv=round(iv, 4),
                delta=round(bs.delta, 4),
                gamma=round(bs.gamma, 6),
                theta=round(bs.theta_per_day, 4),
                vega=round(bs.vega_per_pct, 4),
                oi=oi,
                volume=vol,
                timestamp=ts,
            )

        if not quotes:
            continue
        atm_iv = round(sum(atm_ivs) / len(atm_ivs), 4) if atm_ivs else 0.14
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
        chain = OptionChain(
            underlying=sym,
            spot_price=bar.close,
            expiry=chosen_exp,
            timestamp=ts,
            quotes=quotes,
        )
        by_day.setdefault(ts.date(), []).append((enriched_bar, chain))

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
