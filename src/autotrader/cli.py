"""Command-line interface for AutoTrader research, paper runs, live daemon, auth, and MCP."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

from autotrader.backtest.runner import (
    compare_strategies,
    run_backtest,
    run_real_chain_backtest,
    run_rolling_walk_forward,
    run_walk_forward,
)
from autotrader.broker.kite import build_kite_login_url, exchange_kite_request_token
from autotrader.config import load_config
from autotrader.data.fetcher import fetch_kite_history, fetch_public_history
from autotrader.data.oi_analytics import download_nse_participant_oi
from autotrader.data.option_chains import (
    download_hf_option_chains,
    download_nse_bhavcopy,
    load_real_option_sessions,
)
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

    p_pub = sub.add_parser(
        "fetch-public-history",
        help="Download real NIFTY/SENSEX + India VIX historical OHLCV candles (no API key needed)",
    )
    p_pub.add_argument("--underlying", default="NIFTY", help="NIFTY, SENSEX, or BANKNIFTY")
    p_pub.add_argument("--interval", default="60m", help="5m, 15m, 60m, or 1d")
    p_pub.add_argument("--range", dest="range_str", default="730d", help="e.g. 60d, 730d, 5y")
    p_pub.add_argument("--out", default="data/nifty_60m_2y.csv", help="Output CSV path")

    p_bhav = sub.add_parser(
        "fetch-nse-bhavcopy",
        help="Download official NSE India UDiFF F&O Bhavcopy daily option chain CSVs",
    )
    p_bhav.add_argument("--underlying", default="NIFTY", help="NIFTY or BANKNIFTY")
    p_bhav.add_argument("--from-date", required=True, help="YYYY-MM-DD (>= 2024-01-01)")
    p_bhav.add_argument("--to-date", required=True, help="YYYY-MM-DD")
    p_bhav.add_argument("--out", default="data/nse_bhavcopy/nifty_bhavcopy.csv")

    p_poi = sub.add_parser(
        "fetch-participant-oi",
        help="Download official NSE daily Participant-Wise F&O Open Interest (FII/DII/Pro/Client)",
    )
    p_poi.add_argument("--from-date", required=True, help="YYYY-MM-DD")
    p_poi.add_argument("--to-date", required=True, help="YYYY-MM-DD")
    p_poi.add_argument("--out", default="data/nse_participant_oi.csv")

    p_hf = sub.add_parser(
        "fetch-hf-options",
        help="Download real 1-minute NSE/BSE option chains from Hugging Face and export CSVs",
    )
    p_hf.add_argument("--underlying", default="NIFTY", help="NIFTY, BANKNIFTY, or SENSEX")
    p_hf.add_argument("--from-expiry", default="2026-01-01", help="YYYY-MM-DD")
    p_hf.add_argument("--to-expiry", default="2026-07-31", help="YYYY-MM-DD")
    p_hf.add_argument("--bar-minutes", type=int, default=15, help="1, 5, or 15")
    p_hf.add_argument("--out-dir", default="data/real_options/NIFTY")

    p_kh = sub.add_parser(
        "fetch-kite-history",
        help="Download official historical candles via Zerodha Kite Connect v3 API",
    )
    p_kh.add_argument("--token", type=int, required=True, help="Kite instrument_token (e.g. 256265 for NIFTY 50)")
    p_kh.add_argument("--from-date", required=True, help="YYYY-MM-DD")
    p_kh.add_argument("--to-date", required=True, help="YYYY-MM-DD")
    p_kh.add_argument("--interval", default="5minute", help="minute, 5minute, 15minute, 60minute, day")
    p_kh.add_argument("--out", default="data/kite_history.csv", help="Output CSV path")

    p_bt = sub.add_parser("backtest", help="Backtest one strategy with 2026 Indian F&O costs")
    p_bt.add_argument("--strategy", default=None, help="Strategy name")
    p_bt.add_argument("--days", type=int, default=30, help="Number of synthetic sessions")
    p_bt.add_argument("--seed", type=int, default=42, help="Synthetic RNG seed")
    p_bt.add_argument("--csv", default=None, help="Path to real historical intraday CSV")

    p_rbt = sub.add_parser(
        "backtest-real-options",
        help="Backtest directly on REAL downloaded NSE option chain CSVs (Black-76 + intrabar OHLC)",
    )
    p_rbt.add_argument("--strategy", required=True, help="Strategy name")
    p_rbt.add_argument("--spot-csv", required=True, help="Spot CSV exported by fetch-hf-options")
    p_rbt.add_argument("--options-dir", required=True, help="Directory with expiry option CSVs")
    p_rbt.add_argument("--vix-csv", default=None, help="Optional India VIX CSV (lagged T-1)")
    p_rbt.add_argument("--historical-lots", action="store_true", help="Use historical NSE lot sizes")

    p_rwf = sub.add_parser(
        "rolling-walk-forward",
        help="Run purged rolling multi-fold walk-forward on real NSE option chain CSVs",
    )
    p_rwf.add_argument("--strategy", required=True, help="Strategy name")
    p_rwf.add_argument("--spot-csv", required=True, help="Spot CSV exported by fetch-hf-options")
    p_rwf.add_argument("--options-dir", required=True, help="Directory with expiry option CSVs")
    p_rwf.add_argument("--vix-csv", default=None, help="Optional India VIX CSV (lagged T-1)")
    p_rwf.add_argument("--folds", type=int, default=4, help="Number of OOS folds")

    p_cmp = sub.add_parser("compare", help="Compare all strategies side-by-side")
    p_cmp.add_argument("--days", type=int, default=30)
    p_cmp.add_argument("--seed", type=int, default=42)
    p_cmp.add_argument("--csv", default=None)

    p_wf = sub.add_parser(
        "walk-forward",
        help="Run chronological In-Sample / Out-of-Sample walk-forward test on real CSV data",
    )
    p_wf.add_argument("--strategy", required=True, help="Strategy name")
    p_wf.add_argument("--csv", required=True, help="Path to real historical CSV")
    p_wf.add_argument("--train-ratio", type=float, default=0.6, help="In-sample fraction (default 0.6)")

    p_paper = sub.add_parser("paper", help="Run a simulated automated PAPER trading session")
    p_paper.add_argument("--strategy", default=None)
    p_paper.add_argument("--seed", type=int, default=101)

    p_prec = sub.add_parser(
        "paper-record",
        help="Run PAPER trading on LIVE Kite multi-expiry quotes while recording real bid/ask & OI",
    )
    p_prec.add_argument("--strategy", default=None)
    p_prec.add_argument("--max-cycles", type=int, default=None)

    p_live = sub.add_parser("live", help="Start autonomous LIVE Kite loop (requires safety interlocks)")
    p_live.add_argument("--strategy", default=None)
    p_live.add_argument("--max-cycles", type=int, default=None)

    sub.add_parser("status", help="Show system mode, kill switch, open positions, and risk caps")

    p_soi = sub.add_parser(
        "sync-participant-oi",
        help="Sync official NSE Participant-Wise OI up to T-1 and print current z-scores & crash veto",
    )
    p_soi.add_argument("--online", action="store_true", help="Fetch missing recent days from NSE archives")

    p_sf = sub.add_parser(
        "shortfall-report",
        help="Show QISM 4-timestamp Implementation Shortfall summary from SQLite ledger",
    )
    p_sf.add_argument("--limit", type=int, default=200)

    sub.add_parser(
        "live-readiness",
        help="Run automated Paper-to-Live Go/No-Go readiness checklist",
    )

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

    if args.command == "fetch-public-history":
        _print_json(
            fetch_public_history(
                underlying=args.underlying,
                interval=args.interval,
                range_str=args.range_str,
                out_csv=args.out,
            )
        )
        return 0

    if args.command == "fetch-nse-bhavcopy":
        _print_json(
            download_nse_bhavcopy(
                from_date=date.fromisoformat(args.from_date),
                to_date=date.fromisoformat(args.to_date),
                underlying=args.underlying,
                out_csv=args.out,
            )
        )
        return 0

    if args.command == "fetch-participant-oi":
        _print_json(
            download_nse_participant_oi(
                from_date=date.fromisoformat(args.from_date),
                to_date=date.fromisoformat(args.to_date),
                out_csv=args.out,
            )
        )
        return 0

    if args.command == "fetch-hf-options":
        _print_json(
            download_hf_option_chains(
                underlying=args.underlying,
                from_expiry=args.from_expiry,
                to_expiry=args.to_expiry,
                out_dir=args.out_dir,
                bar_minutes=args.bar_minutes,
            )
        )
        return 0

    if args.command == "fetch-kite-history":
        _print_json(
            fetch_kite_history(
                cfg=cfg,
                instrument_token=args.token,
                from_date=date.fromisoformat(args.from_date),
                to_date=date.fromisoformat(args.to_date),
                interval=args.interval,
                out_csv=args.out,
            )
        )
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

    if args.command == "backtest-real-options":
        real_sessions = load_real_option_sessions(
            spot_csv=args.spot_csv,
            option_csv_dir=args.options_dir,
            underlying=cfg.market.underlying,
            exchange=cfg.market.exchange,
            lot_size=cfg.market.lot_size,
            vix_csv=args.vix_csv,
            use_historical_lot_sizes=bool(args.historical_lots),
        )
        report = run_real_chain_backtest(
            cfg=cfg,
            strategy_name=args.strategy,
            real_sessions=real_sessions,
        )
        _print_json(report.summary_dict())
        return 0

    if args.command == "rolling-walk-forward":
        real_sessions = load_real_option_sessions(
            spot_csv=args.spot_csv,
            option_csv_dir=args.options_dir,
            underlying=cfg.market.underlying,
            exchange=cfg.market.exchange,
            lot_size=cfg.market.lot_size,
            vix_csv=args.vix_csv,
        )
        _print_json(
            run_rolling_walk_forward(
                cfg=cfg,
                strategy_name=args.strategy,
                real_sessions=real_sessions,
                num_folds=args.folds,
            )
        )
        return 0

    if args.command == "compare":
        reports = compare_strategies(cfg=cfg, num_days=args.days, seed=args.seed, csv_path=args.csv)
        _print_json([r.summary_dict() for r in reports])
        return 0

    if args.command == "walk-forward":
        _print_json(
            run_walk_forward(
                cfg=cfg,
                strategy_name=args.strategy,
                csv_path=args.csv,
                train_ratio=args.train_ratio,
            )
        )
        return 0

    if args.command == "paper":
        paper_cfg = load_config(config_path=args.config, mode_override="PAPER")
        daemon = AutoTraderDaemon(paper_cfg, strategy_name=args.strategy)
        try:
            _print_json(daemon.run_simulated_paper_session(seed=args.seed))
        finally:
            daemon.close()
        return 0

    if args.command == "paper-record":
        paper_cfg = load_config(config_path=args.config, mode_override="PAPER")
        daemon = AutoTraderDaemon(paper_cfg, strategy_name=args.strategy)
        try:
            _print_json(daemon.run_kite_paper_recorder(max_cycles=args.max_cycles))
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

    if args.command == "sync-participant-oi":
        _print_json(AutoTraderMCPServer(cfg).call_tool("sync_participant_oi", {"sync_online": bool(args.online)}))
        return 0

    if args.command == "shortfall-report":
        _print_json(AutoTraderMCPServer(cfg).call_tool("get_execution_shortfall_report", {"limit": args.limit}))
        return 0

    if args.command == "live-readiness":
        _print_json(AutoTraderMCPServer(cfg).call_tool("check_live_readiness", {}))
        return 0

    if args.command == "mcp":
        AutoTraderMCPServer(cfg).serve_stdio()
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
