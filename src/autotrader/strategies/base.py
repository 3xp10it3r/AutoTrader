"""Abstract base class and shared helpers for deterministic options strategies."""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from datetime import datetime, time
from typing import Any

from autotrader.models import (
    IntentAction,
    LegRole,
    MultiLegIntent,
    OpenStructure,
    OptionChain,
    OptionQuote,
    OrderLeg,
    OrderType,
    ProductType,
    Side,
    UnderlyingBar,
)


def parse_hhmm(hhmm: str) -> time:
    hh, mm = hhmm.strip().split(":")
    return time(int(hh), int(mm))


def protective_limit_price(
    quote: OptionQuote,
    side: Side,
    buffer_pct: float = 0.75,
) -> float:
    """Compute a protective LIMIT price near bid/ask to avoid market-order freak fills."""
    tick = quote.contract.tick_size
    ref = quote.ask if side == Side.BUY else quote.bid
    if ref <= 0:
        ref = quote.ltp
    delta = max(tick, ref * (buffer_pct / 100.0))
    raw = (ref + delta) if side == Side.BUY else max(tick, ref - delta)
    return quote.contract.round_to_tick(raw)


def make_client_tag(prefix: str) -> str:
    """Create a <=20-char Kite-compliant unique idempotency tag."""
    clean = "".join(ch for ch in prefix.upper() if ch.isalnum())[:8] or "AT"
    return f"{clean}{uuid.uuid4().hex[:10]}"


class BaseOptionsStrategy(ABC):
    """Base interface implemented by every deterministic options strategy."""

    name: str = "base"
    description: str = ""
    holds_overnight: bool = False
    expiry_cycle: str = "weekly"

    def __init__(
        self,
        lots: int = 1,
        product: ProductType = ProductType.MIS,
        entry_start: str = "09:25",
        entry_cutoff: str = "14:15",
        square_off_time: str = "15:12",
        limit_buffer_pct: float = 0.75,
        params: dict[str, Any] | None = None,
    ) -> None:
        self.lots = max(1, int(lots))
        self.product = product
        self.entry_start = parse_hhmm(entry_start)
        self.entry_cutoff = parse_hhmm(entry_cutoff)
        self.square_off_time = parse_hhmm(square_off_time)
        self.limit_buffer_pct = float(limit_buffer_pct)
        self.params: dict[str, Any] = dict(params or {})
        self._participant_oi_feed: Any = None

    def set_participant_oi_feed(self, feed: Any) -> None:
        """Attach strictly causal T-1 official NSE Participant-Wise OI feed."""
        self._participant_oi_feed = feed

    def reset_session(self) -> None:
        """Reset intraday state at the start of each trading session."""

    def warmup(self, daily_bars: list[UnderlyingBar]) -> None:
        """Pre-load prior daily OHLCV/VIX bars before live execution starts (prevents cold-start starvation)."""

    def on_entry_filled(self, structure: OpenStructure) -> None:
        """Called by ExecutionEngine/runner ONLY after an ENTRY intent is confirmed filled."""

    def export_state(self) -> dict[str, Any]:
        """Serialize cross-session strategy state for SQLite persistence across daily Kite restarts."""
        return {}

    def restore_state(self, state: dict[str, Any]) -> None:
        """Restore persisted strategy state on daemon startup."""

    def in_entry_window(self, ts: datetime) -> bool:
        t = ts.time().replace(second=0, microsecond=0)
        return self.entry_start <= t <= self.entry_cutoff

    def should_time_square_off(self, ts: datetime) -> bool:
        t = ts.time().replace(second=0, microsecond=0)
        return t >= self.square_off_time

    def build_exit_intent(
        self,
        structure: OpenStructure,
        chain: OptionChain,
        reason: str,
    ) -> MultiLegIntent:
        """Construct an EXIT intent closing every leg of `structure` with expiry-aware protective limits."""
        legs: list[OrderLeg] = []
        for pos_leg in structure.legs:
            rem = pos_leg.remaining_quantity
            if rem <= 0:
                continue
            close_side = Side.BUY if pos_leg.side == Side.SELL else Side.SELL
            quote = chain.get_quote_for_contract(pos_leg.contract)
            if quote is not None:
                limit_px = protective_limit_price(quote, close_side, self.limit_buffer_pct)
            else:
                fallback = max(pos_leg.current_price, pos_leg.entry_price, pos_leg.contract.tick_size)
                mult = 1.02 if close_side == Side.BUY else 0.98
                limit_px = pos_leg.contract.round_to_tick(fallback * mult)

            legs.append(
                OrderLeg(
                    contract=pos_leg.contract,
                    side=close_side,
                    quantity=rem,
                    role=pos_leg.role,
                    product=pos_leg.product,
                    order_type=OrderType.LIMIT,
                    limit_price=limit_px,
                    client_tag=make_client_tag(f"EX{self.name[:4]}"),
                )
            )
        return MultiLegIntent(
            intent_id=f"exit-{uuid.uuid4().hex[:12]}",
            strategy_name=self.name,
            action=IntentAction.EXIT,
            legs=legs,
            max_defined_loss_inr=0.0,
            reason=reason,
            timestamp=chain.timestamp,
            structure_id=structure.structure_id,
        )

    @abstractmethod
    def evaluate(
        self,
        bar: UnderlyingBar,
        chain: OptionChain,
        open_structures: list[OpenStructure],
    ) -> list[MultiLegIntent]:
        """Evaluate current bar & option chain and return zero or more trade intents."""
