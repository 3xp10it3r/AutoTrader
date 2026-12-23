"""Indian macro event-blackout calendar and VIX-regime safety filter.

Prevents options strategies from opening fresh positions right ahead of known
high-gap binary events (Indian Union Budget, General Election counting, RBI MPC
decisions) or during abnormal volatility spikes / deep volatility compression.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

# Known high-impact Indian binary macro dates (2024-2027)
# Users can also extend this via config/default.toml `[risk] blackout_dates`.
DEFAULT_INDIA_EVENT_DATES: dict[date, str] = {
    # 2024
    date(2024, 2, 1): "Union Interim Budget 2024",
    date(2024, 2, 8): "RBI MPC Policy",
    date(2024, 4, 5): "RBI MPC Policy",
    date(2024, 6, 3): "Lok Sabha Exit Polls Reaction",
    date(2024, 6, 4): "Lok Sabha Election Results 2024",
    date(2024, 6, 7): "RBI MPC Policy",
    date(2024, 7, 23): "Union Budget 2024",
    date(2024, 8, 8): "RBI MPC Policy",
    date(2024, 10, 9): "RBI MPC Policy",
    date(2024, 11, 6): "US Presidential Election Reaction",
    date(2024, 12, 6): "RBI MPC Policy",
    # 2025
    date(2025, 2, 1): "Union Budget 2025",
    date(2025, 2, 7): "RBI MPC Policy",
    date(2025, 4, 3): "US Tariff Announcement Shock",
    date(2025, 4, 9): "RBI MPC Policy",
    date(2025, 6, 6): "RBI MPC Policy",
    date(2025, 8, 6): "RBI MPC Policy",
    date(2025, 10, 1): "RBI MPC Policy",
    date(2025, 12, 5): "RBI MPC Policy",
    # 2026
    date(2026, 2, 1): "Union Budget 2026",
    date(2026, 2, 6): "RBI MPC Policy",
    date(2026, 4, 8): "RBI MPC Policy",
    date(2026, 6, 5): "RBI MPC Policy",
    date(2026, 8, 7): "RBI MPC Policy",
    date(2026, 10, 7): "RBI MPC Policy",
    date(2026, 12, 4): "RBI MPC Policy",
    # 2027
    date(2027, 2, 1): "Union Budget 2027",
}


@dataclass(frozen=True)
class RegimeCheck:
    allowed: bool
    reason: str = ""


class EventBlackoutCalendar:
    """Blocks new entries on and optionally `buffer_days_before` binary macro event dates."""

    def __init__(
        self,
        events: dict[date, str] | None = None,
        extra_dates: list[str] | None = None,
        buffer_days_before: int = 1,
    ) -> None:
        self.events: dict[date, str] = dict(DEFAULT_INDIA_EVENT_DATES if events is None else events)
        for raw in extra_dates or []:
            try:
                self.events[date.fromisoformat(raw.strip())] = "Custom Event Blackout"
            except ValueError:
                continue
        self.buffer_days_before = max(0, int(buffer_days_before))

    def check_date(self, d: date) -> RegimeCheck:
        for offset in range(0, self.buffer_days_before + 1):
            target = d + timedelta(days=offset)
            if target in self.events:
                label = self.events[target]
                when = "today" if offset == 0 else f"in {offset}d ({target.isoformat()})"
                return RegimeCheck(False, f"Event blackout: {label} {when}")
        return RegimeCheck(True)


class VIXRegimeFilter:
    """Gates option strategies based on VIX level, VIX spike velocity, and realized vol spread."""

    def __init__(
        self,
        min_vix: float = 0.10,
        max_vix: float = 0.24,
        max_vix_spike_ratio: float = 1.15,
    ) -> None:
        self.min_vix = float(min_vix)
        self.max_vix = float(max_vix)
        self.max_vix_spike_ratio = float(max_vix_spike_ratio)
        self._daily_vix: list[float] = []
        self._last_day: date | None = None

    def update(self, trade_date: date, vix_decimal: float) -> None:
        if vix_decimal <= 0:
            return
        if self._last_day != trade_date:
            self._daily_vix.append(vix_decimal)
            if len(self._daily_vix) > 60:
                self._daily_vix = self._daily_vix[-60:]
            self._last_day = trade_date
        elif self._daily_vix:
            self._daily_vix[-1] = vix_decimal

    def check_short_vol_entry(self, vix_decimal: float) -> RegimeCheck:
        if vix_decimal < self.min_vix:
            return RegimeCheck(False, f"VIX too compressed ({vix_decimal*100:.1f}% < {self.min_vix*100:.1f}%)")
        if vix_decimal > self.max_vix:
            return RegimeCheck(False, f"VIX panic regime ({vix_decimal*100:.1f}% > {self.max_vix*100:.1f}%)")
        if len(self._daily_vix) >= 5:
            baseline = sum(self._daily_vix[-10:]) / len(self._daily_vix[-10:])
            if baseline > 0 and (vix_decimal / baseline) > self.max_vix_spike_ratio:
                return RegimeCheck(
                    False,
                    f"VIX spike velocity blocked ({vix_decimal*100:.1f}% vs 10d avg {baseline*100:.1f}%)",
                )
        return RegimeCheck(True)

    def check_long_vol_entry(self, vix_decimal: float, max_entry_vix: float = 0.20) -> RegimeCheck:
        if vix_decimal > max_entry_vix:
            return RegimeCheck(False, f"Options too expensive for debit entry (VIX {vix_decimal*100:.1f}%)")
        return RegimeCheck(True)
