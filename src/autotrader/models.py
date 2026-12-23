"""Core domain models for Indian options trading, pricing, execution, and risk."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any


class TradingMode(str, Enum):
    PAPER = "PAPER"
    LIVE = "LIVE"


class OptionType(str, Enum):
    CE = "CE"
    PE = "PE"


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(str, Enum):
    LIMIT = "LIMIT"
    SL = "SL"
    MARKET = "MARKET"


class ProductType(str, Enum):
    MIS = "MIS"
    NRML = "NRML"


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    OPEN = "OPEN"
    PARTIAL = "PARTIAL"
    COMPLETE = "COMPLETE"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


class LegRole(str, Enum):
    HEDGE = "HEDGE"   # Protective long wing — MUST execute BEFORE short legs on entry
    SHORT = "SHORT"   # Short option leg — MUST unwind BEFORE hedge legs on exit
    LONG = "LONG"     # Directional long option leg


class IntentAction(str, Enum):
    ENTRY = "ENTRY"
    EXIT = "EXIT"


@dataclass(frozen=True)
class OptionContract:
    tradingsymbol: str
    exchange: str
    underlying: str
    expiry: date
    strike: float
    option_type: OptionType
    lot_size: int
    instrument_token: int = 0
    tick_size: float = 0.05

    def round_to_tick(self, price: float) -> float:
        if price <= self.tick_size:
            return self.tick_size
        ticks = round(price / self.tick_size)
        return round(max(ticks * self.tick_size, self.tick_size), 4)


@dataclass(frozen=True)
class OptionQuote:
    contract: OptionContract
    ltp: float
    bid: float
    ask: float
    iv: float
    delta: float
    gamma: float
    theta: float
    vega: float
    oi: int = 0
    volume: int = 0
    timestamp: datetime | None = None

    @property
    def mid_price(self) -> float:
        if self.bid > 0 and self.ask > 0:
            return (self.bid + self.ask) / 2.0
        return self.ltp

    @property
    def spread_pct(self) -> float:
        mid = self.mid_price
        if mid <= 0:
            return 100.0
        if self.bid <= 0 or self.ask <= 0:
            return 0.0
        return max(0.0, (self.ask - self.bid) / mid * 100.0)


@dataclass
class OptionChain:
    underlying: str
    spot_price: float
    expiry: date
    timestamp: datetime
    quotes: dict[tuple[float, OptionType], OptionQuote] = field(default_factory=dict)

    def get_quote(self, strike: float, option_type: OptionType) -> OptionQuote | None:
        return self.quotes.get((float(strike), option_type))

    def strikes(self) -> list[float]:
        return sorted({k[0] for k in self.quotes})

    def nearest_strike(self, target_price: float, step: int | None = None) -> float:
        avail = self.strikes()
        if not avail:
            if step and step > 0:
                return float(round(target_price / step) * step)
            return round(target_price)
        return min(avail, key=lambda s: abs(s - target_price))

    def find_by_delta(
        self,
        option_type: OptionType,
        target_abs_delta: float,
        min_ltp: float = 2.0,
    ) -> OptionQuote | None:
        candidates = [
            q
            for (_, opt_type), q in self.quotes.items()
            if opt_type == option_type and q.ltp >= min_ltp
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda q: abs(abs(q.delta) - target_abs_delta))

    def dte_days(self) -> float:
        expiry_dt = datetime(
            self.expiry.year,
            self.expiry.month,
            self.expiry.day,
            15,
            30,
            tzinfo=self.timestamp.tzinfo,
        )
        delta_sec = max(0.0, (expiry_dt - self.timestamp).total_seconds())
        return delta_sec / 86400.0


@dataclass(frozen=True)
class UnderlyingBar:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    vwap: float = 0.0
    iv: float = 0.14


@dataclass(frozen=True)
class OrderLeg:
    contract: OptionContract
    side: Side
    quantity: int
    role: LegRole
    product: ProductType = ProductType.MIS
    order_type: OrderType = OrderType.LIMIT
    limit_price: float = 0.0
    trigger_price: float = 0.0
    client_tag: str = ""

    @property
    def estimated_notional(self) -> float:
        return abs(self.quantity * self.limit_price)


@dataclass(frozen=True)
class MultiLegIntent:
    intent_id: str
    strategy_name: str
    action: IntentAction
    legs: list[OrderLeg]
    max_defined_loss_inr: float
    reason: str
    timestamp: datetime
    target_pnl_inr: float = 0.0
    stop_loss_inr: float = 0.0
    structure_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def has_short_legs(self) -> bool:
        return any(leg.side == Side.SELL for leg in self.legs)

    def is_defined_risk(self) -> bool:
        """Verify every short option type (CE/PE) has at least equal protective BUY quantity."""
        if self.action == IntentAction.EXIT:
            return True
        for opt_type in (OptionType.CE, OptionType.PE):
            short_qty = sum(
                leg.quantity
                for leg in self.legs
                if leg.contract.option_type == opt_type and leg.side == Side.SELL
            )
            long_qty = sum(
                leg.quantity
                for leg in self.legs
                if leg.contract.option_type == opt_type and leg.side == Side.BUY
            )
            if short_qty > 0 and long_qty < short_qty:
                return False
        return self.max_defined_loss_inr > 0


@dataclass(frozen=True)
class OrderFill:
    order_id: str
    client_tag: str
    tradingsymbol: str
    exchange: str
    side: Side
    quantity: int
    filled_quantity: int
    average_price: float
    status: OrderStatus
    charges_inr: float
    timestamp: datetime
    message: str = ""


@dataclass
class PositionLeg:
    contract: OptionContract
    side: Side
    quantity: int
    role: LegRole
    product: ProductType
    entry_price: float
    entry_charges_inr: float
    order_id: str
    current_price: float = 0.0
    closed_quantity: int = 0
    exit_price: float = 0.0
    exit_charges_inr: float = 0.0

    @property
    def remaining_quantity(self) -> int:
        return max(0, self.quantity - self.closed_quantity)

    def unrealized_pnl(self, price: float | None = None) -> float:
        rem = self.remaining_quantity
        if rem <= 0:
            return self.realized_pnl()
        mark = self.current_price if price is None else price
        if self.side == Side.BUY:
            return (mark - self.entry_price) * rem
        return (self.entry_price - mark) * rem

    def realized_pnl(self) -> float:
        if self.closed_quantity <= 0:
            return 0.0
        if self.side == Side.BUY:
            return (self.exit_price - self.entry_price) * self.closed_quantity
        return (self.entry_price - self.exit_price) * self.closed_quantity


@dataclass
class OpenStructure:
    structure_id: str
    strategy_name: str
    underlying: str
    expiry: date
    entry_time: datetime
    legs: list[PositionLeg]
    max_loss_inr: float
    target_pnl_inr: float
    stop_loss_inr: float
    metadata: dict[str, Any] = field(default_factory=dict)

    def total_entry_charges(self) -> float:
        return sum(leg.entry_charges_inr for leg in self.legs)

    def net_entry_credit(self) -> float:
        """Positive for net credit structures (condors/credit spreads), negative for debits."""
        cashflow = 0.0
        for leg in self.legs:
            if leg.side == Side.SELL:
                cashflow += leg.entry_price * leg.quantity
            else:
                cashflow -= leg.entry_price * leg.quantity
        return cashflow

    def mark_to_market(self, chain: OptionChain) -> float:
        gross = 0.0
        charges = 0.0
        for leg in self.legs:
            charges += leg.entry_charges_inr + leg.exit_charges_inr
            if leg.remaining_quantity <= 0:
                gross += leg.realized_pnl()
                continue
            quote = chain.get_quote(leg.contract.strike, leg.contract.option_type)
            if quote is not None:
                # Conservative exit mark: bid to close a LONG, ask to close a SHORT.
                mark = quote.bid if leg.side == Side.BUY else quote.ask
                if mark <= 0:
                    mark = quote.ltp
                leg.current_price = mark
            gross += leg.unrealized_pnl()
        return gross - charges


@dataclass(frozen=True)
class ClosedTrade:
    structure_id: str
    strategy_name: str
    underlying: str
    expiry: date
    entry_time: datetime
    exit_time: datetime
    gross_pnl_inr: float
    total_charges_inr: float
    net_pnl_inr: float
    max_defined_loss_inr: float
    exit_reason: str
    legs_summary: str
