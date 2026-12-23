"""Deterministic PaperBroker simulating fills, bid-ask slippage, and 2026 Indian F&O costs."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from autotrader.broker.base import BrokerAdapter, BrokerError
from autotrader.models import (
    OptionChain,
    OrderFill,
    OrderLeg,
    OrderStatus,
    OrderType,
    Side,
)
from autotrader.pricing.costs import apply_slippage, calculate_option_order_cost


class PaperBroker(BrokerAdapter):
    """Simulated broker with exact Zerodha 2026 cost calculation and failure injection hooks."""

    def __init__(
        self,
        initial_cash: float = 200_000.0,
        slippage_bps: float = 15.0,
        fail_symbols: set[str] | None = None,
        fail_on_call_numbers: set[int] | None = None,
    ) -> None:
        self.cash = float(initial_cash)
        self.slippage_bps = float(slippage_bps)
        self.fail_symbols: set[str] = set(fail_symbols or set())
        self.fail_on_call_numbers: set[int] = set(fail_on_call_numbers or set())
        self._current_chain: OptionChain | None = None
        self._orders: dict[str, OrderFill] = {}
        self._net_positions: dict[str, int] = {}
        self._call_count = 0
        self.execution_log: list[OrderFill] = []

    def update_chain(self, chain: OptionChain) -> None:
        self._current_chain = chain

    def get_option_chain(self) -> OptionChain:
        if self._current_chain is None:
            raise BrokerError("PaperBroker has no OptionChain loaded.")
        return self._current_chain

    def place_order(self, leg: OrderLeg, market_protection_pct: int = -1) -> OrderFill:
        self._call_count += 1
        ts = self._current_chain.timestamp if self._current_chain else datetime.now(timezone.utc)
        order_id = f"PAPER-{uuid.uuid4().hex[:10].upper()}"

        if (
            leg.contract.tradingsymbol in self.fail_symbols
            or self._call_count in self.fail_on_call_numbers
        ):
            rejected = OrderFill(
                order_id=order_id,
                client_tag=leg.client_tag,
                tradingsymbol=leg.contract.tradingsymbol,
                exchange=leg.contract.exchange,
                side=leg.side,
                quantity=leg.quantity,
                filled_quantity=0,
                average_price=0.0,
                status=OrderStatus.REJECTED,
                charges_inr=0.0,
                timestamp=ts,
                message="Simulated broker rejection (RMS / margin / price band).",
            )
            self._orders[order_id] = rejected
            self.execution_log.append(rejected)
            return rejected

        # Determine realistic fill price from current chain bid/ask + adverse slippage
        quote = (
            self._current_chain.get_quote(leg.contract.strike, leg.contract.option_type)
            if self._current_chain is not None
            else None
        )
        if quote is not None:
            ref_price = quote.ask if leg.side == Side.BUY else quote.bid
            if ref_price <= 0:
                ref_price = quote.ltp
            fill_price = apply_slippage(ref_price, leg.side, self.slippage_bps, leg.contract.tick_size)
        else:
            fill_price = max(leg.limit_price, leg.contract.tick_size)

        # Enforce LIMIT price ceiling/floor faithfully
        if leg.order_type == OrderType.LIMIT and leg.limit_price > 0:
            if leg.side == Side.BUY and fill_price > leg.limit_price:
                unfilled = OrderFill(
                    order_id=order_id,
                    client_tag=leg.client_tag,
                    tradingsymbol=leg.contract.tradingsymbol,
                    exchange=leg.contract.exchange,
                    side=leg.side,
                    quantity=leg.quantity,
                    filled_quantity=0,
                    average_price=0.0,
                    status=OrderStatus.OPEN,
                    charges_inr=0.0,
                    timestamp=ts,
                    message=f"BUY limit {leg.limit_price:.2f} below market fill {fill_price:.2f}.",
                )
                self._orders[order_id] = unfilled
                self.execution_log.append(unfilled)
                return unfilled
            if leg.side == Side.SELL and fill_price < leg.limit_price:
                unfilled = OrderFill(
                    order_id=order_id,
                    client_tag=leg.client_tag,
                    tradingsymbol=leg.contract.tradingsymbol,
                    exchange=leg.contract.exchange,
                    side=leg.side,
                    quantity=leg.quantity,
                    filled_quantity=0,
                    average_price=0.0,
                    status=OrderStatus.OPEN,
                    charges_inr=0.0,
                    timestamp=ts,
                    message=f"SELL limit {leg.limit_price:.2f} above market fill {fill_price:.2f}.",
                )
                self._orders[order_id] = unfilled
                self.execution_log.append(unfilled)
                return unfilled

        charges = calculate_option_order_cost(
            price=fill_price,
            quantity=leg.quantity,
            side=leg.side,
            exchange=leg.contract.exchange,
        ).total

        signed_qty = leg.quantity if leg.side == Side.BUY else -leg.quantity
        new_pos = self._net_positions.get(leg.contract.tradingsymbol, 0) + signed_qty
        if new_pos == 0:
            self._net_positions.pop(leg.contract.tradingsymbol, None)
        else:
            self._net_positions[leg.contract.tradingsymbol] = new_pos

        if leg.side == Side.BUY:
            self.cash -= fill_price * leg.quantity + charges
        else:
            self.cash += fill_price * leg.quantity - charges

        fill = OrderFill(
            order_id=order_id,
            client_tag=leg.client_tag,
            tradingsymbol=leg.contract.tradingsymbol,
            exchange=leg.contract.exchange,
            side=leg.side,
            quantity=leg.quantity,
            filled_quantity=leg.quantity,
            average_price=fill_price,
            status=OrderStatus.COMPLETE,
            charges_inr=charges,
            timestamp=ts,
            message="Filled (PaperBroker)",
        )
        self._orders[order_id] = fill
        self.execution_log.append(fill)
        return fill

    def get_order_status(self, order_id: str) -> OrderFill:
        if order_id not in self._orders:
            raise BrokerError(f"Unknown paper order_id: {order_id}")
        return self._orders[order_id]

    def cancel_order(self, order_id: str) -> bool:
        fill = self._orders.get(order_id)
        if fill is None or fill.status in (OrderStatus.COMPLETE, OrderStatus.REJECTED):
            return False
        self._orders[order_id] = OrderFill(
            order_id=fill.order_id,
            client_tag=fill.client_tag,
            tradingsymbol=fill.tradingsymbol,
            exchange=fill.exchange,
            side=fill.side,
            quantity=fill.quantity,
            filled_quantity=fill.filled_quantity,
            average_price=fill.average_price,
            status=OrderStatus.CANCELLED,
            charges_inr=fill.charges_inr,
            timestamp=fill.timestamp,
            message="Cancelled (PaperBroker)",
        )
        return True

    def get_net_positions(self) -> dict[str, int]:
        return dict(self._net_positions)

    def get_available_margin(self) -> float:
        return round(self.cash, 2)

    def health_check(self) -> dict[str, Any]:
        return {
            "ok": True,
            "broker": "PaperBroker",
            "available_cash_inr": round(self.cash, 2),
            "open_symbols": len(self._net_positions),
        }
