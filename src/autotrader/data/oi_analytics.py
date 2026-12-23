"""NSE Option Chain Open Interest (OI), Max Pain, PCR, GEX, and Participant-Wise Flow Analytics.

Provides:
1. Real-time / historical chain OI analytics (`analyze_option_chain_oi`):
   - Call OI resistance wall & Put OI support wall
   - Max Pain expiry level
   - OI-based PCR (`pcr_oi`) and Volume-based PCR (`pcr_volume`)
   - Bar-over-bar Change-in-OI buildup imbalance (CE vs PE fresh writing)
   - Inferred dealer Gamma Exposure (`net_gex_inr`) and `gamma_flip_strike`
     (NOTE: dealer sign in India is inferred, not directly measured; use as a supporting filter).
2. Official NSE daily Participant-Wise F&O Open Interest downloader
   (`nsearchives.nseindia.com/content/nsccl/fao_participant_oi_DDMMYYYY.csv`)
   tracking FII, DII, Pro, and Client positioning in Index Futures & Index Options.
"""

from __future__ import annotations

import csv
import io
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from autotrader.models import OptionChain, OptionType

NSE_PARTICIPANT_OI_URL = (
    "https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_{ddmmyyyy}.csv"
)


@dataclass(frozen=True)
class ChainOIAnalytics:
    total_ce_oi: int
    total_pe_oi: int
    pcr_oi: float
    pcr_volume: float
    call_oi_wall: float | None
    call_oi_wall_oi: int
    put_oi_wall: float | None
    put_oi_wall_oi: int
    max_pain_strike: float | None
    round_100_oi_share_pct: float
    net_gex_inr: float
    gamma_flip_strike: float | None
    ce_oi_change: int = 0
    pe_oi_change: int = 0

    @property
    def is_positive_gamma_regime(self) -> bool:
        return self.net_gex_inr >= 0.0


def classify_oi_regime(price_delta: float, oi_delta: int) -> str:
    """Classify the 4 canonical Indian F&O price-OI positioning regimes."""
    if price_delta > 0 and oi_delta > 0:
        return "LONG_BUILDUP"
    if price_delta < 0 and oi_delta > 0:
        return "SHORT_BUILDUP"
    if price_delta > 0 and oi_delta < 0:
        return "SHORT_COVERING"
    if price_delta < 0 and oi_delta < 0:
        return "LONG_UNWINDING"
    return "NEUTRAL"


def analyze_option_chain_oi(
    chain: OptionChain,
    prev_chain: OptionChain | None = None,
) -> ChainOIAnalytics:
    """Compute OI walls, Max Pain, PCR, round-strike clustering, and inferred GEX from a chain."""
    ce_by_strike: dict[float, int] = {}
    pe_by_strike: dict[float, int] = {}
    total_ce_oi = 0
    total_pe_oi = 0
    total_ce_vol = 0
    total_pe_vol = 0
    round_100_oi = 0

    # GEX proxy: assumes dealers net long calls / short puts (standard convention; inferred proxy!)
    gex_by_strike: dict[float, float] = {}
    spot = chain.spot_price

    for (strike, opt_type), q in chain.quotes.items():
        oi = max(0, int(q.oi))
        vol = max(0, int(q.volume))
        if round(strike) % 100 == 0:
            round_100_oi += oi
        if opt_type == OptionType.CE:
            ce_by_strike[strike] = oi
            total_ce_oi += oi
            total_ce_vol += vol
            gex_contrib = q.gamma * oi * spot * spot * 0.01
            gex_by_strike[strike] = gex_by_strike.get(strike, 0.0) + gex_contrib
        else:
            pe_by_strike[strike] = oi
            total_pe_oi += oi
            total_pe_vol += vol
            gex_contrib = -q.gamma * oi * spot * spot * 0.01
            gex_by_strike[strike] = gex_by_strike.get(strike, 0.0) + gex_contrib

    total_oi = total_ce_oi + total_pe_oi
    pcr_oi = round(total_pe_oi / total_ce_oi, 4) if total_ce_oi > 0 else 1.0
    pcr_vol = round(total_pe_vol / total_ce_vol, 4) if total_ce_vol > 0 else 1.0
    round_share = round(round_100_oi / total_oi * 100.0, 2) if total_oi > 0 else 0.0

    # Call OI resistance wall (>= spot - 50) & Put OI support wall (<= spot + 50)
    above_ce = [(s, oi) for s, oi in ce_by_strike.items() if s >= spot - 50.0 and oi > 0]
    below_pe = [(s, oi) for s, oi in pe_by_strike.items() if s <= spot + 50.0 and oi > 0]
    call_wall, call_wall_oi = max(above_ce, key=lambda x: x[1]) if above_ce else (None, 0)
    put_wall, put_wall_oi = max(below_pe, key=lambda x: x[1]) if below_pe else (None, 0)

    # Max Pain: strike minimizing total intrinsic payout to option buyers
    strikes = sorted(set(ce_by_strike) | set(pe_by_strike))
    max_pain: float | None = None
    if strikes and total_oi > 0:
        best_payout = float("inf")
        for cand in strikes:
            ce_pay = sum(max(0.0, cand - k) * oi for k, oi in ce_by_strike.items())
            pe_pay = sum(max(0.0, k - cand) * oi for k, oi in pe_by_strike.items())
            tot = ce_pay + pe_pay
            if tot < best_payout:
                best_payout = tot
                max_pain = cand

    net_gex = round(sum(gex_by_strike.values()), 2)

    # Gamma flip: strike where cumulative strike GEX crosses zero closest to spot
    gamma_flip: float | None = None
    if gex_by_strike:
        sorted_k = sorted(gex_by_strike)
        cum = 0.0
        prev_cum = 0.0
        prev_k = sorted_k[0]
        flips: list[float] = []
        for idx, k in enumerate(sorted_k):
            cum += gex_by_strike[k]
            if idx > 0 and (prev_cum < 0 <= cum or prev_cum > 0 >= cum):
                flips.append(0.5 * (prev_k + k))
            prev_cum = cum
            prev_k = k
        if flips:
            gamma_flip = round(min(flips, key=lambda x: abs(x - spot)), 2)

    ce_oi_chg = 0
    pe_oi_chg = 0
    if prev_chain is not None and prev_chain.expiry == chain.expiry:
        prev_ce = sum(q.oi for (_, ot), q in prev_chain.quotes.items() if ot == OptionType.CE)
        prev_pe = sum(q.oi for (_, ot), q in prev_chain.quotes.items() if ot == OptionType.PE)
        ce_oi_chg = total_ce_oi - prev_ce
        pe_oi_chg = total_pe_oi - prev_pe

    return ChainOIAnalytics(
        total_ce_oi=total_ce_oi,
        total_pe_oi=total_pe_oi,
        pcr_oi=pcr_oi,
        pcr_volume=pcr_vol,
        call_oi_wall=call_wall,
        call_oi_wall_oi=call_wall_oi,
        put_oi_wall=put_wall,
        put_oi_wall_oi=put_wall_oi,
        max_pain_strike=max_pain,
        round_100_oi_share_pct=round_share,
        net_gex_inr=net_gex,
        gamma_flip_strike=gamma_flip,
        ce_oi_change=ce_oi_chg,
        pe_oi_change=pe_oi_chg,
    )


def download_nse_participant_oi(
    from_date: date,
    to_date: date,
    out_csv: str | Path = "data/nse_participant_oi.csv",
    timeout: int = 12,
) -> dict[str, Any]:
    """Download official NSE daily Participant-Wise F&O Open Interest CSVs (FII/DII/Pro/Client)."""
    out_path = Path(out_csv)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    records: list[dict[str, Any]] = []
    days_downloaded = 0
    days_skipped = 0

    cur = from_date
    while cur <= to_date:
        if cur.weekday() >= 5:
            cur += timedelta(days=1)
            continue
        url = NSE_PARTICIPANT_OI_URL.format(ddmmyyyy=cur.strftime("%d%m%Y"))
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AutoTrader/0.2",
                "Referer": "https://www.nseindia.com/",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
        except (urllib.error.HTTPError, urllib.error.URLError):
            days_skipped += 1
            cur += timedelta(days=1)
            continue

        lines = [ln for ln in raw_text.splitlines() if ln.strip()]
        # NSE prepends a title line before the `Client Type,...` CSV header
        header_idx = next(
            (i for i, ln in enumerate(lines) if ln.lstrip('"').startswith("Client Type")),
            -1,
        )
        if header_idx < 0:
            days_skipped += 1
            cur += timedelta(days=1)
            continue

        reader = csv.DictReader(io.StringIO("\n".join(lines[header_idx:])))
        by_client: dict[str, dict[str, int]] = {}
        for row in reader:
            cleaned = {str(k).strip(): str(v).strip() for k, v in row.items() if k is not None}
            ctype = cleaned.get("Client Type", "").upper()
            if ctype not in ("FII", "DII", "PRO", "CLIENT"):
                continue
            by_client[ctype] = {
                "fut_idx_long": int(float(cleaned.get("Future Index Long") or 0)),
                "fut_idx_short": int(float(cleaned.get("Future Index Short") or 0)),
                "opt_idx_call_long": int(float(cleaned.get("Option Index Call Long") or 0)),
                "opt_idx_call_short": int(float(cleaned.get("Option Index Call Short") or 0)),
                "opt_idx_put_long": int(float(cleaned.get("Option Index Put Long") or 0)),
                "opt_idx_put_short": int(float(cleaned.get("Option Index Put Short") or 0)),
            }

        if "FII" in by_client and "CLIENT" in by_client:
            fii = by_client["FII"]
            cli = by_client["CLIENT"]
            pro = by_client.get("PRO", {})
            dii = by_client.get("DII", {})
            fii_fut_tot = fii["fut_idx_long"] + fii["fut_idx_short"]
            cli_fut_tot = cli["fut_idx_long"] + cli["fut_idx_short"]
            records.append(
                {
                    "trade_date": cur.isoformat(),
                    "fii_fut_idx_long": fii["fut_idx_long"],
                    "fii_fut_idx_short": fii["fut_idx_short"],
                    "fii_fut_idx_net": fii["fut_idx_long"] - fii["fut_idx_short"],
                    "fii_fut_long_pct": round(fii["fut_idx_long"] / fii_fut_tot * 100.0, 2)
                    if fii_fut_tot > 0
                    else 50.0,
                    "fii_opt_call_net": fii["opt_idx_call_long"] - fii["opt_idx_call_short"],
                    "fii_opt_put_net": fii["opt_idx_put_long"] - fii["opt_idx_put_short"],
                    "client_fut_long_pct": round(cli["fut_idx_long"] / cli_fut_tot * 100.0, 2)
                    if cli_fut_tot > 0
                    else 50.0,
                    "pro_fut_idx_net": pro.get("fut_idx_long", 0) - pro.get("fut_idx_short", 0),
                    "dii_fut_idx_net": dii.get("fut_idx_long", 0) - dii.get("fut_idx_short", 0),
                }
            )
            days_downloaded += 1
        else:
            days_skipped += 1

        cur += timedelta(days=1)

    fieldnames = [
        "trade_date",
        "fii_fut_idx_long",
        "fii_fut_idx_short",
        "fii_fut_idx_net",
        "fii_fut_long_pct",
        "fii_opt_call_net",
        "fii_opt_put_net",
        "client_fut_long_pct",
        "pro_fut_idx_net",
        "dii_fut_idx_net",
    ]
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(records)

    return {
        "source": "nse_official_participant_wise_oi",
        "from_date": from_date.isoformat(),
        "to_date": to_date.isoformat(),
        "days_downloaded": days_downloaded,
        "days_skipped": days_skipped,
        "csv_path": str(out_path),
    }
