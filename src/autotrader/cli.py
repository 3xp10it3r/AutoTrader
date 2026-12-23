"""Command-line interface for AutoTrader research, paper runs, live daemon, auth, and MCP."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from autotrader.backtest.runner import compare_strategies, run_backtest
from autotrader.broker.kite import build_kite_login_url, exchange_kite_request_token
from autotrader.config import load_config
from autotrader.execution.ledger import TradeLedger
from autotrader.mcp.server import AutoTraderMCPServer
from autotrader.service.daemon import AutoTraderDaemon
from autotrader.strategies.registry import list_strategies

IST = ZoneInfo("Asia/Kolkata")


def _print_json(data: object) -> None:
    print(json.dumps(data, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="autotrader",
        description="Deterministic Indian Options AutoTrader for Zerodha Kite & Antigravity",
    )
    parser.add_argument("--config", default=None, help="Path to TOML config file")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("strategies", help="List available defined-risk options strategies")

    p_bt = sub.add_parser("backtest", help="Backtest one strategy with 2026 Indian F&O costs")
    p_bt.add_argument("--strategy", default=None, help="Strategy name")
    p_bt.add_argument("--days", type=int, default=30, help="Number of synthetic sessions")
    p_bt.add_argument("--seed", type=int, default=42, help="Synthetic RNG seed")
    p_bt.add_argument("--csv", default=None, help="Path to real historical intraday CSV")

    p_cmp = sub.add_parser("compare", help="Compare all strategies side-by-side")
    p_cmp.add_argument("--days", type=int, default=30)
    p_cmp.add_argument("--seed", type=int, default=42)
    p_cmp.add_argument("--csv", default=None)

    p_paper = sub.add_parser("paper", help="Run a simulated automated PAPER trading session")
    p_paper.add_argument("--strategy", default=None)
    p_paper.add_argument("--seed", type=int, default=101)

    p_live = sub.add_parser("live", help="Start autonomous LIVE Kite loop (requires safety interlocks)")
    p_live.add_argument("--strategy", default=None)
    p_live.add_argument("--max-cycles", type=int, default=None)

    sub.add_parser("status", help="Show system mode, kill switch, open positions, and risk caps")

    p_ks = sub.add_parser("kill-switch", help="Activate or deactivate emergency kill switch")
    ks_group = p_ks.add_mutually_exclusive_group(required=True)
    ks_group.add_argument("--on", action="store_true", help="Activate kill switch")
    ks_group.add_argument("--off", action="store_true", help="Deactivate kill switch")
    p_ks.add_argument("--reason", required=True, help="Audit reason")

    sub.add_parser("auth-url", help="Print Zerodha Kite daily OAuth login URL")

    p_ex = sub.add_parser("auth-exchange", help="Exchange Kite request_token for daily access_token")
    p_ex.add_argument("--request-token", required=True)

    sub.add_parser("mcp", help="Start stdio MCP server for Antigravity")

    args = parser.parse_args(argv)
    cfg = load_config(config_path=args.config)

    if args.command == "strategies":
        _print_json(list_strategies())
        return 0

    if args.command == "backtest":
        report = run_backtest(
            cfg=cfg,
            strategy_name=args.strategy,
            num_days=args.days,
            seed=args.seed,
            csv_path=args.csv,
        )
        _print_json(report.summary_dict())
        return 0

    if args.command == "compare":
        reports = compare_strategies(cfg=cfg, num_days=args.days, seed=args.seed, csv_path=args.csv)
        _print_json([r.summary_dict() for r in reports])
        return 0

    if args.command == "paper":
        paper_cfg = load_config(config_path=args.config, mode_override="PAPER")
        daemon = AutoTraderDaemon(paper_cfg, strategy_name=args.strategy)
        try:
            _print_json(daemon.run_simulated_paper_session(seed=args.seed))
        finally:
            daemon.close()
        return 0

    if args.command == "live":
        live_cfg = load_config(config_path=args.config, mode_override="LIVE")
        daemon = AutoTraderDaemon(live_cfg, strategy_name=args.strategy)
        try:
            _print_json(daemon.run_live_loop(max_cycles=args.max_cycles))
        finally:
            daemon.close()
        return 0

    if args.command == "status":
        ledger = TradeLedger(cfg.general.db_path)
        try:
            today = datetime.now(IST).date()
            _print_json(
                {
                    "mode": cfg.general.mode.value,
                    "underlying": cfg.market.underlying,
                    "strategy": cfg.strategy.name,
                    "kill_switch": ledger.is_kill_switch_active(),
                    "open_structures": len(ledger.load_open_structures()),
                    "today": ledger.daily_summary(today),
                    "live_interlock_errors": cfg.validate_live_interlocks(),
                }
            )
        finally:
            ledger.close()
        return 0

    if args.command == "kill-switch":
        ledger = TradeLedger(cfg.general.db_path)
        try:
            ledger.set_kill_switch(active=bool(args.on), reason=args.reason)
            _print_json({"kill_switch": ledger.is_kill_switch_active(), "reason": args.reason})
        finally:
            ledger.close()
        return 0

    if args.command == "auth-url":
        print(build_kite_login_url(cfg.kite.api_key))
        return 0

    if args.command == "auth-exchange":
        data = exchange_kite_request_token(
            api_key=cfg.kite.api_key,
            api_secret=cfg.kite.api_secret,
            request_token=args.request_token,
        )
        print("Session authenticated successfully for user_id:", data.get("user_id"))
        print("Save KITE_ACCESS_TOKEN into your local .env (valid until ~06:00 AM IST tomorrow):")
        print(data.get("access_token", ""))
        return 0

    if args.command == "mcp":
        AutoTraderMCPServer(cfg).serve_stdio()
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
