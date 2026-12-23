"""SQLite durable ledger for orders, idempotency, open structures, trades, and kill switch."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from autotrader.models import (
    ClosedTrade,
    LegRole,
    OpenStructure,
    OptionContract,
    OptionType,
    OrderFill,
    PositionLeg,
    ProductType,
    Side,
)


class TradeLedger:
    """Crash-safe SQLite store (WAL mode) backing both paper and live trading."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        cur = self._conn.cursor()
        if str(self.db_path) != ":memory:":
            cur.execute("PRAGMA journal_mode=WAL;")
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS kv_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_tag TEXT UNIQUE NOT NULL,
                order_id TEXT NOT NULL,
                intent_id TEXT NOT NULL,
                tradingsymbol TEXT NOT NULL,
                exchange TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                filled_quantity INTEGER NOT NULL,
                average_price REAL NOT NULL,
                status TEXT NOT NULL,
                charges_inr REAL NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS open_structures (
                structure_id TEXT PRIMARY KEY,
                strategy_name TEXT NOT NULL,
                underlying TEXT NOT NULL,
                expiry TEXT NOT NULL,
                entry_time TEXT NOT NULL,
                max_loss_inr REAL NOT NULL,
                target_pnl_inr REAL NOT NULL,
                stop_loss_inr REAL NOT NULL,
                legs_json TEXT NOT NULL,
                metadata_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS closed_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                structure_id TEXT NOT NULL,
                strategy_name TEXT NOT NULL,
                underlying TEXT NOT NULL,
                expiry TEXT NOT NULL,
                entry_time TEXT NOT NULL,
                exit_time TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                gross_pnl_inr REAL NOT NULL,
                total_charges_inr REAL NOT NULL,
                net_pnl_inr REAL NOT NULL,
                max_defined_loss_inr REAL NOT NULL,
                exit_reason TEXT NOT NULL,
                legs_summary TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS risk_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                severity TEXT NOT NULL,
                details_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    # --- Key-Value State & Kill Switch ---
    def set_state(self, key: str, value: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            """
            INSERT INTO kv_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, value, now),
        )
        self._conn.commit()

    def get_state(self, key: str, default: str = "") -> str:
        row = self._conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def is_kill_switch_active(self) -> bool:
        return self.get_state("kill_switch", "OFF").upper() == "ON"

    def set_kill_switch(self, active: bool, reason: str = "") -> None:
        self.set_state("kill_switch", "ON" if active else "OFF")
        self.set_state("kill_switch_reason", reason)
        self.record_risk_event(
            "KILL_SWITCH",
            "CRITICAL" if active else "INFO",
            {"active": active, "reason": reason},
        )

    # --- Idempotency & Order Recording ---
    def has_client_tag(self, client_tag: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM orders WHERE client_tag = ?", (client_tag,)
        ).fetchone()
        return row is not None

    def record_order(self, intent_id: str, fill: OrderFill) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO orders (
                client_tag, order_id, intent_id, tradingsymbol, exchange, side,
                quantity, filled_quantity, average_price, status, charges_inr,
                message, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fill.client_tag,
                fill.order_id,
                intent_id,
                fill.tradingsymbol,
                fill.exchange,
                fill.side.value,
                fill.quantity,
                fill.filled_quantity,
                fill.average_price,
                fill.status.value,
                fill.charges_inr,
                fill.message,
                fill.timestamp.isoformat(),
            ),
        )
        self._conn.commit()

    def recent_orders(self, limit: int = 25) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    # --- Open Structures Persistence (crash recovery) ---
    def save_open_structure(self, structure: OpenStructure) -> None:
        legs_payload = [
            {
                "tradingsymbol": leg.contract.tradingsymbol,
                "exchange": leg.contract.exchange,
                "underlying": leg.contract.underlying,
                "expiry": leg.contract.expiry.isoformat(),
                "strike": leg.contract.strike,
                "option_type": leg.contract.option_type.value,
                "lot_size": leg.contract.lot_size,
                "instrument_token": leg.contract.instrument_token,
                "tick_size": leg.contract.tick_size,
                "side": leg.side.value,
                "quantity": leg.quantity,
                "role": leg.role.value,
                "product": leg.product.value,
                "entry_price": leg.entry_price,
                "entry_charges_inr": leg.entry_charges_inr,
                "order_id": leg.order_id,
                "current_price": leg.current_price,
                "closed_quantity": leg.closed_quantity,
                "exit_price": leg.exit_price,
                "exit_charges_inr": leg.exit_charges_inr,
                "protective_sl_order_id": leg.protective_sl_order_id,
            }
            for leg in structure.legs
        ]
        self._conn.execute(
            """
            INSERT OR REPLACE INTO open_structures (
                structure_id, strategy_name, underlying, expiry, entry_time,
                max_loss_inr, target_pnl_inr, stop_loss_inr, legs_json, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                structure.structure_id,
                structure.strategy_name,
                structure.underlying,
                structure.expiry.isoformat(),
                structure.entry_time.isoformat(),
                structure.max_loss_inr,
                structure.target_pnl_inr,
                structure.stop_loss_inr,
                json.dumps(legs_payload),
                json.dumps(structure.metadata),
            ),
        )
        self._conn.commit()

    def delete_open_structure(self, structure_id: str) -> None:
        self._conn.execute(
            "DELETE FROM open_structures WHERE structure_id = ?", (structure_id,)
        )
        self._conn.commit()

    def load_open_structures(self) -> list[OpenStructure]:
        rows = self._conn.execute("SELECT * FROM open_structures").fetchall()
        structures: list[OpenStructure] = []
        for row in rows:
            legs_raw = json.loads(row["legs_json"])
            legs = [
                PositionLeg(
                    contract=OptionContract(
                        tradingsymbol=item["tradingsymbol"],
                        exchange=item["exchange"],
                        underlying=item["underlying"],
                        expiry=date.fromisoformat(item["expiry"]),
                        strike=float(item["strike"]),
                        option_type=OptionType(item["option_type"]),
                        lot_size=int(item["lot_size"]),
                        instrument_token=int(item.get("instrument_token", 0)),
                        tick_size=float(item.get("tick_size", 0.05)),
                    ),
                    side=Side(item["side"]),
                    quantity=int(item["quantity"]),
                    role=LegRole(item["role"]),
                    product=ProductType(item["product"]),
                    entry_price=float(item["entry_price"]),
                    entry_charges_inr=float(item["entry_charges_inr"]),
                    order_id=str(item["order_id"]),
                    current_price=float(item.get("current_price", 0.0)),
                    closed_quantity=int(item.get("closed_quantity", 0)),
                    exit_price=float(item.get("exit_price", 0.0)),
                    exit_charges_inr=float(item.get("exit_charges_inr", 0.0)),
                    protective_sl_order_id=str(item.get("protective_sl_order_id", "")),
                )
                for item in legs_raw
            ]
            structures.append(
                OpenStructure(
                    structure_id=row["structure_id"],
                    strategy_name=row["strategy_name"],
                    underlying=row["underlying"],
                    expiry=date.fromisoformat(row["expiry"]),
                    entry_time=datetime.fromisoformat(row["entry_time"]),
                    legs=legs,
                    max_loss_inr=float(row["max_loss_inr"]),
                    target_pnl_inr=float(row["target_pnl_inr"]),
                    stop_loss_inr=float(row["stop_loss_inr"]),
                    metadata=json.loads(row["metadata_json"]),
                )
            )
        return structures

    # --- Closed Trades & Daily P&L ---
    def record_closed_trade(self, trade: ClosedTrade) -> None:
        self._conn.execute(
            """
            INSERT INTO closed_trades (
                structure_id, strategy_name, underlying, expiry, entry_time, exit_time,
                trade_date, gross_pnl_inr, total_charges_inr, net_pnl_inr,
                max_defined_loss_inr, exit_reason, legs_summary
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade.structure_id,
                trade.strategy_name,
                trade.underlying,
                trade.expiry.isoformat(),
                trade.entry_time.isoformat(),
                trade.exit_time.isoformat(),
                trade.exit_time.date().isoformat(),
                trade.gross_pnl_inr,
                trade.total_charges_inr,
                trade.net_pnl_inr,
                trade.max_defined_loss_inr,
                trade.exit_reason,
                trade.legs_summary,
            ),
        )
        self._conn.commit()

    def daily_summary(self, trade_date: date) -> dict[str, Any]:
        ds = trade_date.isoformat()
        row = self._conn.execute(
            """
            SELECT
                COUNT(*) AS trade_count,
                COALESCE(SUM(gross_pnl_inr), 0.0) AS gross_pnl,
                COALESCE(SUM(total_charges_inr), 0.0) AS total_charges,
                COALESCE(SUM(net_pnl_inr), 0.0) AS net_pnl
            FROM closed_trades
            WHERE trade_date = ?
            """,
            (ds,),
        ).fetchone()
        return {
            "date": ds,
            "trade_count": int(row["trade_count"]),
            "gross_pnl_inr": round(float(row["gross_pnl"]), 2),
            "total_charges_inr": round(float(row["total_charges"]), 2),
            "net_pnl_inr": round(float(row["net_pnl"]), 2),
        }

    def recent_closed_trades(self, limit: int = 25) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM closed_trades ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    # --- Risk Events ---
    def record_risk_event(self, event_type: str, severity: str, details: dict[str, Any]) -> None:
        self._conn.execute(
            """
            INSERT INTO risk_events (event_type, severity, details_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (event_type, severity, json.dumps(details), datetime.now(timezone.utc).isoformat()),
        )
        self._conn.commit()

    def recent_risk_events(self, limit: int = 25) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM risk_events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [
            {
                "id": r["id"],
                "event_type": r["event_type"],
                "severity": r["severity"],
                "details": json.loads(r["details_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
