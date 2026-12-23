"""Live multi-expiry Kite Option Chain & Quote Paper Recorder.

Captures real exchange bid/ask depth, LTP, OI, volume, Black-76 forward, IV, Greeks,
and India VIX into daily date-partitioned CSV files while running PAPER (or LIVE) mode.
Eliminates synthetic spread assumptions and enables exact bid/ask replay validation.
"""

from __future__ import annotations

import csv
from datetime import date, datetime
from pathlib import Path

from autotrader.models import OptionChain

RECORDER_FIELDNAMES = [
    "timestamp",
    "underlying",
    "spot",
    "forward",
    "vix",
    "expiry",
    "dte_days",
    "strike",
    "option_type",
    "tradingsymbol",
    "ltp",
    "bid",
    "ask",
    "spread_pct",
    "oi",
    "volume",
    "iv",
    "delta",
    "gamma",
    "theta",
    "vega",
]


class LiveOptionChainRecorder:
    """Append-only CSV recorder for multi-expiry option chain snapshots."""

    def __init__(
        self,
        out_dir: str | Path = "data/recorded",
        min_interval_seconds: int = 30,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.min_interval_seconds = max(0, int(min_interval_seconds))
        self._last_recorded_ts: datetime | None = None
        self.snapshots_written = 0
        self.rows_written = 0

    def path_for_day(self, underlying: str, day: date) -> Path:
        return self.out_dir / f"{underlying.upper()}_{day.isoformat()}_live_chain.csv"

    def record(self, chain: OptionChain, vix: float = 0.0) -> int:
        """Persist primary and all secondary expiry chains to today's CSV. Returns rows written."""
        if (
            self._last_recorded_ts is not None
            and self.min_interval_seconds > 0
            and (chain.timestamp - self._last_recorded_ts).total_seconds() < self.min_interval_seconds
        ):
            return 0

        target = self.path_for_day(chain.underlying, chain.timestamp.date())
        file_exists = target.exists() and target.stat().st_size > 0

        chains_to_dump = [chain, *chain.secondary_chains.values()]
        rows: list[list[object]] = []
        ts_iso = chain.timestamp.isoformat()
        for ch in chains_to_dump:
            dte = round(ch.dte_days(), 4)
            fwd = ch.forward_price if ch.forward_price > 0 else ch.spot_price
            for (_strike, _ot), q in sorted(ch.quotes.items()):
                rows.append(
                    [
                        ts_iso,
                        ch.underlying,
                        round(ch.spot_price, 2),
                        round(fwd, 2),
                        round(vix, 4),
                        ch.expiry.isoformat(),
                        dte,
                        q.contract.strike,
                        q.contract.option_type.value,
                        q.contract.tradingsymbol,
                        q.ltp,
                        q.bid,
                        q.ask,
                        round(q.spread_pct, 3),
                        q.oi,
                        q.volume,
                        q.iv,
                        q.delta,
                        q.gamma,
                        q.theta,
                        q.vega,
                    ]
                )

        if not rows:
            return 0

        with target.open("a", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            if not file_exists:
                w.writerow(RECORDER_FIELDNAMES)
            w.writerows(rows)

        self._last_recorded_ts = chain.timestamp
        self.snapshots_written += 1
        self.rows_written += len(rows)
        return len(rows)
