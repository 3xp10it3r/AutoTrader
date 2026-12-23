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
    high: float = 0.0
    low: float = 0.0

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
    forward_price: float = 0.0
    secondary_chains: dict[date, OptionChain] = field(default_factory=dict)

    def get_quote(self, strike: float, option_type: OptionType) -> OptionQuote | None:
        return self.quotes.get((float(strike), option_type))

    def get_chain_for_expiry(self, target_expiry: date) -> OptionChain | None:
        """Return the chain matching `target_expiry` (primary or secondary), else None."""
        if self.expiry == target_expiry:
            return self
        return self.secondary_chains.get(target_expiry)

    def get_quote_for_contract(self, contract: OptionContract) -> OptionQuote | None:
        """Strictly expiry-aware quote lookup so multi-expiry structures never mis-mark."""
        target_chain = self.get_chain_for_expiry(contract.expiry)
        if target_chain is None:
            return None
        q = target_chain.get_quote(contract.strike, contract.option_type)
        if q is not None and q.contract.expiry == contract.expiry:
            return q
        return None

    def available_expiries(self) -> list[date]:
        return sorted({self.expiry, *self.secondary_chains.keys()})

    def strikes(self) -> list[float]:
        return sorted({k[0] for k in self.quotes})

    def nearest_strike(self, target_price: float, step: int | None = None) -> float:
        avail = self.strikes()
        if not avail:
            if step and step > 0:
                return float(round(target_price / step) * step)
            return round(target_price)
        return min(avail, key=lambda s: abs(s - target_price))

    def atm_iv(self) -> float:
        """Compute clean Black-76 ATM implied volatility around spot/forward."""
        ref = self.forward_price if self.forward_price > 0 else self.spot_price
        if ref <= 0 or not self.quotes:
            return 0.0
        atm = self.nearest_strike(ref)
        ivs: list[float] = []
        for ot in (OptionType.CE, OptionType.PE):
            q = self.get_quote(atm, ot)
            if q is not None and 0.03 < q.iv < 1.50:
                ivs.append(q.iv)
        if ivs:
            return sum(ivs) / len(ivs)
        # Fallback: nearest 2% strikes with valid IV
        near = [
            q.iv
            for q in self.quotes.values()
            if abs(q.contract.strike - ref) / ref <= 0.015 and 0.03 < q.iv < 1.50
        ]
        return (sum(near) / len(near)) if near else 0.0

    def find_by_delta(
        self,
        option_type: OptionType,
        target_abs_delta: float,
        min_ltp: float = 2.0,
        prefer_round_strikes: bool = False,
        round_step: float = 100.0,
        max_delta_deviation: float = 0.04,
        min_oi: int = 0,
        min_volume: int = 0,
        max_spread_pct: float | None = None,
    ) -> OptionQuote | None:
        """Select option quote nearest `target_abs_delta`, optionally preferring liquid round strikes.

        On NSE NIFTY chains, 100- and 500-multiple strikes carry ~83% of all open interest
        with far tighter live bid-ask spreads than 50-pt half-strikes.
        """
        candidates = [
            q
            for (_, opt_type), q in self.quotes.items()
            if opt_type == option_type
            and q.ltp >= min_ltp
            and q.oi >= min_oi
            and q.volume >= min_volume
            and (max_spread_pct is None or q.spread_pct <= max_spread_pct)
        ]
        if not candidates:
            # Relax OI/volume if dataset had sparse ticks, still obeying min_ltp
            candidates = [
                q
                for (_, opt_type), q in self.quotes.items()
                if opt_type == option_type and q.ltp >= min_ltp
            ]
        if not candidates:
            return None

        best_any = min(candidates, key=lambda q: abs(abs(q.delta) - target_abs_delta))
        if not prefer_round_strikes or round_step <= 0:
            return best_any

        round_candidates = [
            q
            for q in candidates
            if round(q.contract.strike) % int(round_step) == 0
            and abs(abs(q.delta) - target_abs_delta) <= max_delta_deviation
        ]
        if not round_candidates:
            return best_any
        # Pick closest delta among liquid round strikes (tie-break by higher OI)
        return min(
            round_candidates,
            key=lambda q: (abs(abs(q.delta) - target_abs_delta), -q.oi),
        )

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
        """Verify every short option type (CE/PE) is covered by >= protective BUY quantity
        at an expiry >= the short expiry (supports verticals, condors, iron flies, calendars & diagonals).
        """
        if self.action == IntentAction.EXIT:
            return True
        for opt_type in (OptionType.CE, OptionType.PE):
            shorts = [
                leg
                for leg in self.legs
                if leg.contract.option_type == opt_type and leg.side == Side.SELL
            ]
            if not shorts:
                continue
            longs = [
                leg
                for leg in self.legs
                if leg.contract.option_type == opt_type and leg.side == Side.BUY
            ]
            short_qty = sum(l.quantity for l in shorts)
            long_qty = sum(l.quantity for l in longs)
            if long_qty < short_qty:
                return False
            # For calendar/diagonal protection, every long cover must expire on or after the short leg
            latest_short_exp = max(l.contract.expiry for l in shorts)
            valid_cover_qty = sum(l.quantity for l in longs if l.contract.expiry >= latest_short_exp)
            if valid_cover_qty < short_qty:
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
    protective_sl_order_id: str = ""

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
        """Strictly expiry-aware Mark-to-Market PnL (net of accrued entry/exit charges)."""
        gross = 0.0
        charges = 0.0
        for leg in self.legs:
            charges += leg.entry_charges_inr + leg.exit_charges_inr
            if leg.remaining_quantity <= 0:
                gross += leg.realized_pnl()
                continue
            quote = chain.get_quote_for_contract(leg.contract)
            if quote is not None:
                # Conservative exit mark: bid to close a LONG, ask to close a SHORT.
                mark = quote.bid if leg.side == Side.BUY else quote.ask
                if mark <= 0:
                    mark = quote.ltp
                leg.current_price = mark
            gross += leg.unrealized_pnl()
        return gross - charges

    def worst_intrabar_mtm(self, chain: OptionChain) -> float:
        """Evaluate worst realistic correlated intrabar MTM using option bar high/low candles.

        Evaluates four physically consistent correlated market shocks:
        1. Rally shock: CE hits bar high while PE hits bar low.
        2. Crash shock: PE hits bar high while CE hits bar low.
        3. Vol-Up shock: all legs hit bar high together (same-type adverse vertical/vol spike).
        4. Vol-Down shock: all legs hit bar low together (vol crush / long-option bleed).
        Never returns a value better than close-of-bar MTM.
        """
        close_mtm = self.mark_to_market(chain)
        charges = sum(leg.entry_charges_inr + leg.exit_charges_inr for leg in self.legs)
        has_ohlc = False
        gross_rally = 0.0
        gross_crash = 0.0
        gross_high_shock = 0.0
        gross_low_shock = 0.0

        for leg in self.legs:
            if leg.remaining_quantity <= 0:
                realized = leg.realized_pnl()
                gross_rally += realized
                gross_crash += realized
                gross_high_shock += realized
                gross_low_shock += realized
                continue
            quote = chain.get_quote_for_contract(leg.contract)
            if quote is not None and quote.high > 0 and quote.low > 0:
                has_ohlc = True
                half_spr = (
                    max(0.0, (quote.ask - quote.bid) / 2.0)
                    if (quote.ask > 0 and quote.bid > 0)
                    else 0.0
                )
                hi_raw = max(quote.high, quote.ltp)
                lo_raw = min(quote.low, quote.ltp) if quote.low > 0 else quote.ltp
                hi_mark = hi_raw + half_spr if leg.side == Side.SELL else max(0.05, hi_raw - half_spr)
                lo_mark = lo_raw + half_spr if leg.side == Side.SELL else max(0.05, lo_raw - half_spr)
                is_ce = leg.contract.option_type == OptionType.CE
                gross_rally += leg.unrealized_pnl(hi_mark if is_ce else lo_mark)
                gross_crash += leg.unrealized_pnl(lo_mark if is_ce else hi_mark)
                gross_high_shock += leg.unrealized_pnl(hi_mark)
                gross_low_shock += leg.unrealized_pnl(lo_mark)
            else:
                u = leg.unrealized_pnl()
                gross_rally += u
                gross_crash += u
                gross_high_shock += u
                gross_low_shock += u

        if not has_ohlc:
            return close_mtm
        return min(
            close_mtm,
            gross_rally - charges,
            gross_crash - charges,
            gross_high_shock - charges,
            gross_low_shock - charges,
        )

    def net_greeks(self, chain: OptionChain) -> dict[str, float]:
        """Compute net position Greeks (per-unit scaled by signed remaining lot count)."""
        net_delta = 0.0
        net_gamma = 0.0
        net_theta = 0.0
        net_vega = 0.0
        for leg in self.legs:
            rem = leg.remaining_quantity
            if rem <= 0:
                continue
            q = chain.get_quote_for_contract(leg.contract)
            if q is None:
                continue
            sign = 1.0 if leg.side == Side.BUY else -1.0
            lots = rem / max(1, leg.contract.lot_size)
            net_delta += sign * q.delta * lots
            net_gamma += sign * q.gamma * lots
            net_theta += sign * q.theta * rem
            net_vega += sign * q.vega * rem
        return {
            "delta_per_lot": round(net_delta, 4),
            "gamma_per_lot": round(net_gamma, 6),
            "theta_inr_per_day": round(net_theta, 2),
            "vega_inr_per_pct": round(net_vega, 2),
        }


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
