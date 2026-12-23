"""Multi-leg Hedge-First Execution Engine with idempotency, rollback, and reconciliation.

Error-prevention invariants:
1. Every intent passes hard deterministic RiskManager checks before touching any broker.
2. Idempotency: client_tag is verified in SQLite ledger before submission (zero double orders).
3. ENTRY sequencing: protective BUY hedge wings execute and COMPLETE *before* any SHORT leg is sent.
4. Partial-fill rollback: if any entry leg fails/times out, filled legs are immediately unwound
   (closing shorts first, then protective hedges) so no naked/broken spread is ever left open.
5. EXIT sequencing: SHORT legs are closed *before* protective BUY hedges to avoid margin spikes.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from autotrader.broker.base import BrokerAdapter
from autotrader.config import AppConfig
from autotrader.execution.ledger import TradeLedger
from autotrader.models import (
    ClosedTrade,
    IntentAction,
    LegRole,
    MultiLegIntent,
    OpenStructure,
    OptionChain,
    OrderFill,
    OrderLeg,
    OrderStatus,
    OrderType,
    PositionLeg,
    Side,
)
from autotrader.risk.manager import RiskManager
from autotrader.strategies.base import make_client_tag


@dataclass
class ExecutionReport:
    intent_id: str
    action: IntentAction
    success: bool
    fills: list[OrderFill] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    rolled_back: bool = False
    opened_structure: OpenStructure | None = None
    closed_trade: ClosedTrade | None = None


class ExecutionEngine:
    """Orchestrates risk-checked, hedge-first, rollback-safe multi-leg option execution."""

    def __init__(
        self,
        cfg: AppConfig,
        broker: BrokerAdapter,
        risk_manager: RiskManager,
        ledger: TradeLedger,
        sleep_fn: Callable[[float], None] = time.sleep,
        alert_fn: Callable[[str, dict], None] | None = None,
        max_fill_polls: int | None = None,
    ) -> None:
        self.cfg = cfg
        self.broker = broker
        self.risk = risk_manager
        self.ledger = ledger
        self._sleep = sleep_fn
        self._alert = alert_fn
        self._max_fill_polls = max_fill_polls
        self.open_structures: list[OpenStructure] = self.ledger.load_open_structures()

    def _notify(self, title: str, payload: dict) -> None:
        if self._alert is not None:
            try:
                self._alert(title, payload)
            except Exception:  # noqa: BLE001
                pass

    def _wait_for_fill(self, initial: OrderFill) -> OrderFill:
        if initial.status in (OrderStatus.COMPLETE, OrderStatus.REJECTED, OrderStatus.CANCELLED):
            return initial
        poll_interval = 0.25
        timeout_sec = max(0, self.cfg.execution.leg_fill_timeout_seconds)
        max_polls = (
            self._max_fill_polls
            if self._max_fill_polls is not None
            else max(1, int(timeout_sec / poll_interval))
        )
        deadline = time.monotonic() + timeout_sec
        current = initial
        polls = 0
        while polls < max_polls and time.monotonic() < deadline:
            polls += 1
            self._sleep(poll_interval)
            current = self.broker.get_order_status(initial.order_id)
            if current.status in (OrderStatus.COMPLETE, OrderStatus.REJECTED, OrderStatus.CANCELLED):
                return current
        # Timeout / unfilled — cancel unfilled remainder to avoid ghost fills later
        self.broker.cancel_order(initial.order_id)
        return self.broker.get_order_status(initial.order_id)

    def _submit_leg(self, intent_id: str, leg: OrderLeg, now: datetime) -> OrderFill:
        if leg.client_tag and self.ledger.has_client_tag(leg.client_tag):
            raise RuntimeError(f"Duplicate idempotency client_tag blocked: {leg.client_tag}")
        self.risk.record_submitted(1, now)
        initial = self.broker.place_order(
            leg, market_protection_pct=self.cfg.risk.market_protection_pct
        )
        final = self._wait_for_fill(initial)
        self.ledger.record_order(intent_id, final)
        return final

    def _rollback_filled_legs(
        self,
        intent_id: str,
        filled_pairs: list[tuple[OrderLeg, OrderFill]],
        now: datetime,
    ) -> list[OrderFill]:
        """Unwind partially completed entries — ALWAYS close SHORT legs before LONG/HEDGE legs."""
        shorts_first = sorted(
            filled_pairs,
            key=lambda pair: 0 if pair[0].side == Side.SELL else 1,
        )
        rollback_fills: list[OrderFill] = []
        for orig_leg, orig_fill in shorts_first:
            if orig_fill.filled_quantity <= 0:
                continue
            close_side = Side.BUY if orig_leg.side == Side.SELL else Side.SELL
            # Use a wide protective limit / protected market to guarantee immediate unwind
            mult = 1.05 if close_side == Side.BUY else 0.95
            limit_px = orig_leg.contract.round_to_tick(
                max(orig_leg.contract.tick_size, orig_fill.average_price * mult)
            )
            unwind_leg = OrderLeg(
                contract=orig_leg.contract,
                side=close_side,
                quantity=orig_fill.filled_quantity,
                role=orig_leg.role,
                product=orig_leg.product,
                order_type=OrderType.LIMIT,
                limit_price=limit_px,
                client_tag=make_client_tag("RB"),
            )
            rb_fill = self._submit_leg(f"{intent_id}-rb", unwind_leg, now)
            rollback_fills.append(rb_fill)
        return rollback_fills

    def execute_intent(
        self,
        intent: MultiLegIntent,
        chain: OptionChain | None = None,
        now: datetime | None = None,
    ) -> ExecutionReport:
        ts = now or intent.timestamp
        daily = self.ledger.daily_summary(ts.date())
        check = self.risk.evaluate_intent(
            intent=intent,
            chain=chain,
            open_structures=self.open_structures,
            daily_realized_pnl=daily["net_pnl_inr"],
            trades_today=daily["trade_count"],
            kill_switch_active=self.ledger.is_kill_switch_active(),
            now=ts,
        )
        if not check.allowed:
            self.ledger.record_risk_event(
                "INTENT_BLOCKED",
                "WARN",
                {
                    "intent_id": intent.intent_id,
                    "strategy": intent.strategy_name,
                    "action": intent.action.value,
                    "violations": check.violations,
                },
            )
            return ExecutionReport(
                intent_id=intent.intent_id,
                action=intent.action,
                success=False,
                errors=check.violations,
            )

        if intent.action == IntentAction.ENTRY:
            return self._execute_entry(intent, ts)
        return self._execute_exit(intent, ts)

    def _execute_entry(self, intent: MultiLegIntent, ts: datetime) -> ExecutionReport:
        # CRITICAL: Execute BUY / HEDGE legs FIRST, then SELL / SHORT legs!
        ordered_legs = sorted(
            intent.legs,
            key=lambda l: (0 if l.side == Side.BUY else 1, 0 if l.role == LegRole.HEDGE else 1),
        )
        filled_pairs: list[tuple[OrderLeg, OrderFill]] = []
        all_fills: list[OrderFill] = []

        for leg in ordered_legs:
            try:
                fill = self._submit_leg(intent.intent_id, leg, ts)
            except Exception as exc:  # noqa: BLE001
                errors = [f"Order error on {leg.contract.tradingsymbol}: {exc}"]
                rb_fills = self._rollback_filled_legs(intent.intent_id, filled_pairs, ts)
                self.ledger.record_risk_event(
                    "PARTIAL_ENTRY_ROLLBACK",
                    "ERROR",
                    {"intent_id": intent.intent_id, "errors": errors, "unwound_legs": len(rb_fills)},
                )
                self._notify("PARTIAL_ENTRY_ROLLBACK", {"intent_id": intent.intent_id, "errors": errors})
                return ExecutionReport(
                    intent_id=intent.intent_id,
                    action=IntentAction.ENTRY,
                    success=False,
                    fills=all_fills + rb_fills,
                    errors=errors,
                    rolled_back=bool(filled_pairs),
                )

            all_fills.append(fill)
            if fill.status != OrderStatus.COMPLETE or fill.filled_quantity != leg.quantity:
                errors = [
                    f"Leg {leg.contract.tradingsymbol} did not complete: {fill.status.value} ({fill.message})"
                ]
                if fill.filled_quantity > 0:
                    filled_pairs.append((leg, fill))
                rb_fills = self._rollback_filled_legs(intent.intent_id, filled_pairs, ts)
                self.ledger.record_risk_event(
                    "PARTIAL_ENTRY_ROLLBACK",
                    "ERROR",
                    {"intent_id": intent.intent_id, "errors": errors, "unwound_legs": len(rb_fills)},
                )
                self._notify("PARTIAL_ENTRY_ROLLBACK", {"intent_id": intent.intent_id, "errors": errors})
                return ExecutionReport(
                    intent_id=intent.intent_id,
                    action=IntentAction.ENTRY,
                    success=False,
                    fills=all_fills + rb_fills,
                    errors=errors,
                    rolled_back=bool(filled_pairs),
                )
            filled_pairs.append((leg, fill))

        # All legs filled cleanly — persist OpenStructure
        pos_legs = [
            PositionLeg(
                contract=leg.contract,
                side=leg.side,
                quantity=fill.filled_quantity,
                role=leg.role,
                product=leg.product,
                entry_price=fill.average_price,
                entry_charges_inr=fill.charges_inr,
                order_id=fill.order_id,
                current_price=fill.average_price,
            )
            for leg, fill in filled_pairs
        ]
        first = pos_legs[0].contract
        structure = OpenStructure(
            structure_id=f"str-{uuid.uuid4().hex[:10]}",
            strategy_name=intent.strategy_name,
            underlying=first.underlying,
            expiry=first.expiry,
            entry_time=ts,
            legs=pos_legs,
            max_loss_inr=intent.max_defined_loss_inr,
            target_pnl_inr=intent.target_pnl_inr,
            stop_loss_inr=intent.stop_loss_inr,
            metadata=dict(intent.metadata),
        )
        self.open_structures.append(structure)
        self.ledger.save_open_structure(structure)
        self._notify("ENTRY_FILLED", {"structure_id": structure.structure_id, "reason": intent.reason})
        return ExecutionReport(
            intent_id=intent.intent_id,
            action=IntentAction.ENTRY,
            success=True,
            fills=all_fills,
            opened_structure=structure,
        )

    def _execute_exit(self, intent: MultiLegIntent, ts: datetime) -> ExecutionReport:
        structure = next(
            (s for s in self.open_structures if s.structure_id == intent.structure_id), None
        )
        # CRITICAL: On EXIT, close SHORT legs FIRST (BUY back shorts), then SELL protective hedges!
        ordered_legs = sorted(
            intent.legs,
            key=lambda l: (0 if l.side == Side.BUY else 1, 0 if l.role == LegRole.SHORT else 1),
        )
        fills: list[OrderFill] = []
        errors: list[str] = []

        for leg in ordered_legs:
            try:
                fill = self._submit_leg(intent.intent_id, leg, ts)
                fills.append(fill)
                if fill.filled_quantity > 0 and structure is not None:
                    # Immediately record filled exit quantity so retries NEVER double-close this leg!
                    for pos_leg in structure.legs:
                        if (
                            pos_leg.contract.tradingsymbol == leg.contract.tradingsymbol
                            and pos_leg.remaining_quantity > 0
                        ):
                            add_qty = min(pos_leg.remaining_quantity, fill.filled_quantity)
                            prev_qty = pos_leg.closed_quantity
                            new_qty = prev_qty + add_qty
                            if new_qty > 0:
                                pos_leg.exit_price = (
                                    pos_leg.exit_price * prev_qty + fill.average_price * add_qty
                                ) / new_qty
                            pos_leg.closed_quantity = new_qty
                            pos_leg.exit_charges_inr += fill.charges_inr
                            break
                    self.ledger.save_open_structure(structure)

                if fill.status != OrderStatus.COMPLETE:
                    errors.append(
                        f"Exit leg {leg.contract.tradingsymbol} incomplete: {fill.status.value} ({fill.message})"
                    )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"Exit error on {leg.contract.tradingsymbol}: {exc}")

        if errors:
            self.ledger.record_risk_event(
                "EXIT_INCOMPLETE",
                "CRITICAL",
                {"intent_id": intent.intent_id, "structure_id": intent.structure_id, "errors": errors},
            )
            self._notify("EXIT_INCOMPLETE", {"structure_id": intent.structure_id, "errors": errors})
            return ExecutionReport(
                intent_id=intent.intent_id,
                action=IntentAction.EXIT,
                success=False,
                fills=fills,
                errors=errors,
            )

        closed_trade: ClosedTrade | None = None
        if structure is not None and all(l.remaining_quantity == 0 for l in structure.legs):
            gross_pnl = 0.0
            total_charges = 0.0
            parts: list[str] = []
            for pos_leg in structure.legs:
                gross_pnl += pos_leg.realized_pnl()
                total_charges += pos_leg.entry_charges_inr + pos_leg.exit_charges_inr
                parts.append(
                    f"{pos_leg.side.value} {pos_leg.contract.tradingsymbol}@{pos_leg.entry_price:.2f}->{pos_leg.exit_price:.2f}"
                )

            net_pnl = gross_pnl - total_charges
            closed_trade = ClosedTrade(
                structure_id=structure.structure_id,
                strategy_name=structure.strategy_name,
                underlying=structure.underlying,
                expiry=structure.expiry,
                entry_time=structure.entry_time,
                exit_time=ts,
                gross_pnl_inr=round(gross_pnl, 2),
                total_charges_inr=round(total_charges, 2),
                net_pnl_inr=round(net_pnl, 2),
                max_defined_loss_inr=round(structure.max_loss_inr, 2),
                exit_reason=intent.reason,
                legs_summary="; ".join(parts),
            )
            self.ledger.record_closed_trade(closed_trade)
            self.ledger.delete_open_structure(structure.structure_id)
            self.open_structures = [
                s for s in self.open_structures if s.structure_id != structure.structure_id
            ]
            self._notify(
                "EXIT_FILLED",
                {
                    "structure_id": structure.structure_id,
                    "net_pnl_inr": closed_trade.net_pnl_inr,
                    "reason": intent.reason,
                },
            )

        return ExecutionReport(
            intent_id=intent.intent_id,
            action=IntentAction.EXIT,
            success=True,
            fills=fills,
            closed_trade=closed_trade,
        )

    def emergency_flatten_all(
        self,
        chain: OptionChain | None = None,
        reason: str = "EMERGENCY_KILL_SWITCH",
        now: datetime | None = None,
    ) -> list[ExecutionReport]:
        """Activate kill switch and immediately flatten every open option structure (shorts first)."""
        self.ledger.set_kill_switch(True, reason=reason)
        ts = now or (chain.timestamp if chain else datetime.now(timezone.utc))
        reports: list[ExecutionReport] = []
        for structure in list(self.open_structures):
            legs: list[OrderLeg] = []
            for pos_leg in structure.legs:
                rem = pos_leg.remaining_quantity
                if rem <= 0:
                    continue
                close_side = Side.BUY if pos_leg.side == Side.SELL else Side.SELL
                ref = pos_leg.current_price or pos_leg.entry_price
                if chain is not None:
                    q = chain.get_quote(pos_leg.contract.strike, pos_leg.contract.option_type)
                    if q is not None:
                        ref = q.ask if close_side == Side.BUY else q.bid
                mult = 1.05 if close_side == Side.BUY else 0.95
                limit_px = pos_leg.contract.round_to_tick(max(pos_leg.contract.tick_size, ref * mult))
                legs.append(
                    OrderLeg(
                        contract=pos_leg.contract,
                        side=close_side,
                        quantity=rem,
                        role=pos_leg.role,
                        product=pos_leg.product,
                        order_type=OrderType.LIMIT,
                        limit_price=limit_px,
                        client_tag=make_client_tag("FLAT"),
                    )
                )
            if not legs:
                continue
            intent = MultiLegIntent(
                intent_id=f"flat-{uuid.uuid4().hex[:10]}",
                strategy_name=structure.strategy_name,
                action=IntentAction.EXIT,
                legs=legs,
                max_defined_loss_inr=0.0,
                reason=reason,
                timestamp=ts,
                structure_id=structure.structure_id,
            )
            reports.append(self.execute_intent(intent, chain=chain, now=ts))
        return reports

    def reconcile_positions(self) -> dict[str, tuple[int, int]]:
        """Compare expected local open quantities against broker net positions.

        Returns a dict of mismatches: {tradingsymbol: (local_qty, broker_qty)}.
        Triggers kill switch if a real mismatch is detected!
        """
        expected: dict[str, int] = {}
        for structure in self.open_structures:
            for leg in structure.legs:
                rem = leg.remaining_quantity
                if rem <= 0:
                    continue
                signed = rem if leg.side == Side.BUY else -rem
                expected[leg.contract.tradingsymbol] = expected.get(leg.contract.tradingsymbol, 0) + signed
        expected = {k: v for k, v in expected.items() if v != 0}
        actual = self.broker.get_net_positions()

        mismatches: dict[str, tuple[int, int]] = {}
        for sym in set(expected) | set(actual):
            exp_q = expected.get(sym, 0)
            act_q = actual.get(sym, 0)
            if exp_q != act_q:
                mismatches[sym] = (exp_q, act_q)

        if mismatches:
            self.ledger.set_kill_switch(
                True,
                reason=f"Position reconciliation mismatch: {mismatches}",
            )
            self.ledger.record_risk_event(
                "RECONCILIATION_MISMATCH",
                "CRITICAL",
                {"mismatches": {k: list(v) for k, v in mismatches.items()}},
            )
            self._notify("RECONCILIATION_MISMATCH", {"mismatches": mismatches})
        return mismatches
