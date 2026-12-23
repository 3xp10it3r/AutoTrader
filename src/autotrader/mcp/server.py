"""Zero-dependency JSON-RPC 2.0 Stdio MCP Server for Antigravity.

Deliberately exposes *control-plane* tools (research, backtesting, cost calculation,
paper trading, ledger inspection, and kill-switch) while keeping real-time live
order execution exclusively inside the deterministic daemon + RiskManager.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from autotrader import __version__
from autotrader.backtest.runner import compare_strategies, run_backtest, run_walk_forward
from autotrader.config import AppConfig, load_config
from autotrader.data.fetcher import fetch_public_history
from autotrader.execution.ledger import TradeLedger
from autotrader.models import Side
from autotrader.pricing.costs import calculate_option_order_cost
from autotrader.service.daemon import AutoTraderDaemon
from autotrader.strategies.registry import list_strategies

IST = ZoneInfo("Asia/Kolkata")
PROTOCOL_VERSION = "2025-03-26"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_strategies",
        "description": "List all registered defined-risk options strategies and their active parameters.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "run_backtest",
        "description": (
            "Run an event-driven options backtest including exact 2026 Zerodha/NSE/BSE charges, "
            "0.15% STT, slippage, hedge-first execution, and risk limits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "strategy_name": {
                    "type": "string",
                    "description": "Strategy name: weekly_vrp_spread, regime_vrp_portfolio, calendar_diagonal, weekly_vrp_condor, iron_condor, etc.",
                },
                "num_days": {
                    "type": "integer",
                    "description": "Number of synthetic trading sessions when csv_path is omitted (default 30).",
                },
                "seed": {
                    "type": "integer",
                    "description": "Deterministic random seed for synthetic sessions (default 42).",
                },
                "csv_path": {
                    "type": "string",
                    "description": "Optional path to real historical intraday CSV candles.",
                },
                "param_overrides": {
                    "type": "object",
                    "description": "Optional strategy parameter overrides to test.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "compare_strategies",
        "description": "Benchmark all baseline options strategies side-by-side on the same session dataset.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "num_days": {"type": "integer", "description": "Number of sessions (default 30)."},
                "seed": {"type": "integer", "description": "Deterministic random seed (default 42)."},
                "csv_path": {"type": "string", "description": "Optional historical CSV path."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "estimate_option_cost",
        "description": (
            "Calculate exact 2026 Indian options charges (Zerodha flat INR 20 brokerage, "
            "0.15% sell-side STT, NSE/BSE txn fee, SEBI fee, stamp duty, 18% GST)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "price": {"type": "number", "description": "Option premium price per unit."},
                "quantity": {"type": "integer", "description": "Total quantity (lots * lot_size)."},
                "side": {"type": "string", "enum": ["BUY", "SELL"]},
                "exchange": {"type": "string", "enum": ["NFO", "BFO"]},
            },
            "required": ["price", "quantity", "side"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_system_status",
        "description": "Return current trading mode, kill-switch status, risk caps, and LIVE interlock check.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_ledger_report",
        "description": "Inspect open option structures, recent closed trades, daily P&L, and risk events from SQLite.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Max recent rows per section (default 15)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "run_paper_session",
        "description": "Run one full automated intraday PAPER trading session and persist fills/trades to SQLite.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "strategy_name": {"type": "string", "description": "Strategy to run in paper mode."},
                "seed": {"type": "integer", "description": "Synthetic session seed (default 101)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "set_kill_switch",
        "description": "Enable or disable the persistent emergency kill switch in SQLite.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "active": {"type": "boolean", "description": "True to halt entries, False to re-arm."},
                "reason": {"type": "string", "description": "Mandatory audit reason for toggle."},
            },
            "required": ["active", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fetch_public_history",
        "description": "Download real NIFTY/SENSEX + India VIX historical OHLCV candles to CSV (no API key needed).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "underlying": {"type": "string", "enum": ["NIFTY", "SENSEX", "BANKNIFTY"]},
                "interval": {"type": "string", "description": "5m, 15m, 60m, or 1d (default 60m)."},
                "range_str": {"type": "string", "description": "e.g. 60d, 730d, 5y (default 730d)."},
                "out_csv": {"type": "string", "description": "Destination CSV path."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "run_walk_forward",
        "description": "Run chronological In-Sample (60%) / Out-of-Sample (40%) walk-forward test on a real historical CSV.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "strategy_name": {"type": "string"},
                "csv_path": {"type": "string"},
                "train_ratio": {"type": "number", "description": "In-sample fraction (default 0.6)."},
                "param_overrides": {"type": "object"},
            },
            "required": ["strategy_name", "csv_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "sync_participant_oi",
        "description": (
            "Sync official NSE daily Participant-Wise F&O Open Interest up to T-1 and return "
            "current causal 20-day z-scores (fii_pcr_z, cli_opt_z, pro_opt_z) and crash-veto status."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sync_online": {
                    "type": "boolean",
                    "description": "Fetch missing recent days from nsearchives.nseindia.com (default false).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_execution_shortfall_report",
        "description": (
            "Return QISM 4-timestamp Implementation Shortfall metrics (mean/median/p95 bps, "
            "total INR slippage, fill latency, and <=30 bps Paper-to-Live Gate 3 status)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Max recent leg fills to aggregate (default 200)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "check_live_readiness",
        "description": (
            "Run automated Paper-to-Live Go/No-Go checklist across SEBI static IP, Dec 2026 15:45 "
            "close config, T-1 Participant OI feed, paper track record (>=20 days), and shortfall <=30 bps."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "run_real_chain_backtest",
        "description": (
            "Run a zero-look-ahead Black-76 multi-expiry backtest (and optional purged walk-forward) "
            "directly on real downloaded NSE/BSE option chain CSVs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "strategy_name": {"type": "string", "description": "e.g. multi_sleeve_portfolio, cal_protected_credit, weekly_vrp_spread, vix_crush_put_spread"},
                "spot_csv": {"type": "string"},
                "options_dir": {"type": "string"},
                "vix_csv": {"type": "string"},
                "rolling_folds": {"type": "integer", "description": "Optional >0 to run purged rolling WF."},
                "param_overrides": {"type": "object"},
            },
            "required": ["strategy_name", "spot_csv", "options_dir"],
            "additionalProperties": False,
        },
    },
]


class AutoTraderMCPServer:
    """Handles MCP JSON-RPC 2.0 requests cleanly without writing non-protocol noise to stdout."""

    def __init__(self, cfg: AppConfig | None = None) -> None:
        self.cfg = cfg or load_config()

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "list_strategies":
            return {
                "active_strategy": self.cfg.strategy.name,
                "strategies": [
                    {**item, "configured_params": self.cfg.strategy.params_for(item["name"])}
                    for item in list_strategies()
                ],
            }

        if name == "run_backtest":
            report = run_backtest(
                cfg=self.cfg,
                strategy_name=arguments.get("strategy_name"),
                num_days=int(arguments.get("num_days", 30)),
                seed=int(arguments.get("seed", 42)),
                csv_path=arguments.get("csv_path"),
                param_overrides=arguments.get("param_overrides"),
            )
            return {
                "summary": report.summary_dict(),
                "sample_trades": report.trades[:10],
            }

        if name == "compare_strategies":
            reports = compare_strategies(
                cfg=self.cfg,
                num_days=int(arguments.get("num_days", 30)),
                seed=int(arguments.get("seed", 42)),
                csv_path=arguments.get("csv_path"),
            )
            return {"comparison": [r.summary_dict() for r in reports]}

        if name == "estimate_option_cost":
            breakdown = calculate_option_order_cost(
                price=float(arguments["price"]),
                quantity=int(arguments["quantity"]),
                side=Side(str(arguments["side"]).upper()),
                exchange=str(arguments.get("exchange", self.cfg.market.exchange)).upper(),
            )
            return breakdown.__dict__

        if name == "get_system_status":
            ledger = TradeLedger(self.cfg.general.db_path)
            try:
                open_structs = ledger.load_open_structures()
                today = datetime.now(IST).date()
                return {
                    "mode": self.cfg.general.mode.value,
                    "underlying": self.cfg.market.underlying,
                    "exchange": self.cfg.market.exchange,
                    "active_strategy": self.cfg.strategy.name,
                    "kill_switch_active": ledger.is_kill_switch_active(),
                    "kill_switch_reason": ledger.get_state("kill_switch_reason", ""),
                    "open_structures_count": len(open_structs),
                    "today_summary": ledger.daily_summary(today),
                    "effective_max_daily_loss_inr": self.cfg.effective_max_daily_loss(),
                    "effective_max_risk_per_trade_inr": self.cfg.effective_max_risk_per_trade(),
                    "require_defined_risk": self.cfg.risk.require_defined_risk,
                    "live_interlock_errors": self.cfg.validate_live_interlocks(),
                }
            finally:
                ledger.close()

        if name == "get_ledger_report":
            limit = max(1, min(100, int(arguments.get("limit", 15))))
            ledger = TradeLedger(self.cfg.general.db_path)
            try:
                today = datetime.now(IST).date()
                return {
                    "kill_switch_active": ledger.is_kill_switch_active(),
                    "today_summary": ledger.daily_summary(today),
                    "open_structures": [
                        {
                            "structure_id": s.structure_id,
                            "strategy_name": s.strategy_name,
                            "underlying": s.underlying,
                            "expiry": s.expiry.isoformat(),
                            "entry_time": s.entry_time.isoformat(),
                            "max_loss_inr": s.max_loss_inr,
                            "legs": [
                                {
                                    "symbol": l.contract.tradingsymbol,
                                    "side": l.side.value,
                                    "qty": l.quantity,
                                    "entry_price": l.entry_price,
                                }
                                for l in s.legs
                            ],
                        }
                        for s in ledger.load_open_structures()
                    ],
                    "recent_closed_trades": ledger.recent_closed_trades(limit),
                    "recent_risk_events": ledger.recent_risk_events(limit),
                }
            finally:
                ledger.close()

        if name == "run_paper_session":
            paper_cfg = load_config(mode_override="PAPER")
            paper_cfg.general.db_path = self.cfg.general.db_path
            daemon = AutoTraderDaemon(paper_cfg, strategy_name=arguments.get("strategy_name"))
            try:
                return daemon.run_simulated_paper_session(seed=int(arguments.get("seed", 101)))
            finally:
                daemon.close()

        if name == "set_kill_switch":
            active = bool(arguments["active"])
            reason = str(arguments.get("reason", "")).strip() or "MCP toggle"
            ledger = TradeLedger(self.cfg.general.db_path)
            try:
                ledger.set_kill_switch(active, reason=reason)
                return {"kill_switch_active": ledger.is_kill_switch_active(), "reason": reason}
            finally:
                ledger.close()

        if name == "fetch_public_history":
            return fetch_public_history(
                underlying=str(arguments.get("underlying", "NIFTY")),
                interval=str(arguments.get("interval", "60m")),
                range_str=str(arguments.get("range_str", "730d")),
                out_csv=str(arguments.get("out_csv", "data/nifty_60m_2y.csv")),
            )

        if name == "run_walk_forward":
            return run_walk_forward(
                cfg=self.cfg,
                strategy_name=str(arguments["strategy_name"]),
                csv_path=str(arguments["csv_path"]),
                train_ratio=float(arguments.get("train_ratio", 0.6)),
                param_overrides=arguments.get("param_overrides"),
            )

        if name == "sync_participant_oi":
            from autotrader.data.oi_analytics import ParticipantOIFeed

            feed = ParticipantOIFeed(csv_path=self.cfg.general.participant_oi_csv_path)
            sync_res: dict[str, Any] = {"status": "cached_only", "days_added": 0}
            if bool(arguments.get("sync_online", False)):
                sync_res = feed.sync_recent()
            today = datetime.now(IST).date()
            sig = feed.get_signal(today)
            allowed, veto_reason = feed.check_vol_explosion_veto(today)
            return {
                "sync": sync_res,
                "total_days": len(feed),
                "latest_date": feed.latest_date.isoformat() if feed.latest_date else None,
                "short_vol_allowed_today": allowed,
                "veto_reason": veto_reason,
                "t_minus_1_signal": sig.__dict__ if sig is not None else None,
            }

        if name == "get_execution_shortfall_report":
            limit = max(1, min(1000, int(arguments.get("limit", 200))))
            ledger = TradeLedger(self.cfg.general.db_path)
            try:
                return ledger.execution_shortfall_summary(limit=limit)
            finally:
                ledger.close()

        if name == "check_live_readiness":
            from pathlib import Path
            from autotrader.data.instruments import exchange_fno_close_time
            from autotrader.data.oi_analytics import ParticipantOIFeed
            from autotrader.strategies.base import parse_hhmm

            today = datetime.now(IST).date()
            ledger = TradeLedger(self.cfg.general.db_path)
            try:
                shortfall = ledger.execution_shortfall_summary(limit=200)
                kill_active = ledger.is_kill_switch_active()
            finally:
                ledger.close()

            rec_dir = Path(self.cfg.execution.recorder_dir)
            if not rec_dir.is_absolute():
                rec_dir = self.cfg.repo_root / rec_dir
            recorded_days = len(list(rec_dir.glob("*.csv"))) if rec_dir.exists() else 0

            oi_feed = ParticipantOIFeed(csv_path=self.cfg.general.participant_oi_csv_path)
            req_close = exchange_fno_close_time(today)
            cfg_close = parse_hhmm(self.cfg.market.market_close)
            gates = {
                "defined_risk_enforced": self.cfg.risk.require_defined_risk,
                "market_close_covers_sebi_cas_2_0": cfg_close >= req_close,
                "kill_switch_disarmed": not kill_active,
                "participant_oi_loaded": len(oi_feed) >= 25,
                "paper_recorded_days_gte_20": recorded_days >= 20,
                "execution_shortfall_under_30_bps": bool(shortfall["gate_under_30_bps"]),
                "sebi_live_interlocks_clear": len(self.cfg.validate_live_interlocks()) == 0,
            }
            return {
                "ready_for_live": all(gates.values()),
                "current_mode": self.cfg.general.mode.value,
                "active_strategy": self.cfg.strategy.name,
                "recorded_paper_files": recorded_days,
                "participant_oi_days": len(oi_feed),
                "shortfall_summary": {k: v for k, v in shortfall.items() if k != "recent"},
                "gates": gates,
                "live_interlock_errors": self.cfg.validate_live_interlocks(),
            }

        if name == "run_real_chain_backtest":
            from autotrader.backtest.runner import run_real_chain_backtest, run_rolling_walk_forward
            from autotrader.data.option_chains import load_real_option_sessions

            real_sessions = load_real_option_sessions(
                spot_csv=str(arguments["spot_csv"]),
                option_csv_dir=str(arguments["options_dir"]),
                underlying=self.cfg.market.underlying,
                exchange=self.cfg.market.exchange,
                lot_size=self.cfg.market.lot_size,
                vix_csv=arguments.get("vix_csv"),
            )
            folds = int(arguments.get("rolling_folds", 0))
            if folds > 0:
                return run_rolling_walk_forward(
                    cfg=self.cfg,
                    strategy_name=str(arguments["strategy_name"]),
                    real_sessions=real_sessions,
                    num_folds=folds,
                    param_overrides=arguments.get("param_overrides"),
                )
            rep = run_real_chain_backtest(
                cfg=self.cfg,
                strategy_name=str(arguments["strategy_name"]),
                real_sessions=real_sessions,
                param_overrides=arguments.get("param_overrides"),
            )
            return {"summary": rep.summary_dict(), "sample_trades": rep.trades[:10]}

        raise ValueError(f"Unknown tool: {name}")

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method", "")
        req_id = req.get("id")
        params = req.get("params") or {}

        # Notifications (no id) require no response
        if req_id is None:
            return None

        try:
            if method == "initialize":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "autotrader-mcp", "version": __version__},
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}}
            if method == "tools/call":
                tool_name = str(params.get("name", ""))
                tool_args = params.get("arguments") or {}
                output = self.call_tool(tool_name, tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(output, indent=2)}],
                        "isError": False,
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    "isError": True,
                },
            }

    def serve_stdio(self) -> None:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                sys.stdout.write(json.dumps(err_resp) + "\n")
                sys.stdout.flush()
                continue

            resp = self.handle_request(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()


def main() -> None:
    server = AutoTraderMCPServer()
    server.serve_stdio()


if __name__ == "__main__":
    main()
