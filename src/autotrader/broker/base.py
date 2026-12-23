"""Abstract broker adapter interface shared by PaperBroker and KiteLiveBroker."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from autotrader.models import OptionChain, OrderFill, OrderLeg


class BrokerError(RuntimeError):
    """Raised when a broker API call fails or violates safety invariants."""


class BrokerAdapter(ABC):
    """Unified broker contract so backtesting, paper trading, and live execution run identical code."""

    @abstractmethod
    def place_order(self, leg: OrderLeg, market_protection_pct: int = -1) -> OrderFill:
        """Submit a single order leg and return the initial OrderFill/status."""

    @abstractmethod
    def get_order_status(self, order_id: str) -> OrderFill:
        """Fetch latest status/fill details for a previously submitted order."""

    @abstractmethod
    def cancel_order(self, order_id: str) -> bool:
        """Cancel an open/pending order."""

    @abstractmethod
    def get_net_positions(self) -> dict[str, int]:
        """Return broker net open quantities keyed by tradingsymbol (positive=LONG, negative=SHORT)."""

    @abstractmethod
    def get_available_margin(self) -> float:
        """Return available cash/collateral margin in INR."""

    @abstractmethod
    def get_option_chain(self) -> OptionChain:
        """Return the current OptionChain snapshot."""

    def health_check(self) -> dict[str, Any]:
        return {"ok": True, "broker": self.__class__.__name__}
