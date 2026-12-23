---
name: research-strategy
description: >-
  Use this skill when the user wants to discover, compare, tune, or validate
  Indian options strategies using backtesting, cost sensitivity, and regime stress tests.
---

# Options Strategy Research & Validation Runbook

Follow these steps whenever evaluating or creating a new options strategy in `AutoTrader`:

1. **List Current Baselines**:
   - Call the `list_strategies` MCP tool (or run `PYTHONPATH=src python3 -m autotrader.cli strategies`).
2. **Download / Refresh Real Exchange Option Data & Institutional OI**:
   - Real NSE/BSE intraday option chains: `PYTHONPATH=src python3 -m autotrader.cli fetch-hf-options --underlying NIFTY --from-expiry 2024-01-01 --to-expiry 2026-07-31 --bar-minutes 30 --out-dir data/real_options/NIFTY_30m`
   - Official NSE Bhavcopy: `PYTHONPATH=src python3 -m autotrader.cli fetch-nse-bhavcopy --underlying NIFTY --days 30`
   - Official NSE Participant-Wise OI (FII/DII/Pro/Client): `PYTHONPATH=src python3 -m autotrader.cli fetch-participant-oi --days 20`
3. **Run Honest Real-Chain & Purged Rolling Walk-Forward Validation**:
   - Never rely on Black-Scholes reconstructed chains or a single IS/OOS split.
   - Run `PYTHONPATH=src python3 -m autotrader.cli backtest-real-options --strategy <name> --options-dir data/real_options/NIFTY_30m --vix-csv data/nifty_60m_2y.csv --bar-suffix 30m`
   - Run purged chronological rolling walk-forward: `PYTHONPATH=src python3 -m autotrader.cli rolling-walk-forward --strategy <name> --options-dir data/real_options/NIFTY_30m --vix-csv data/nifty_60m_2y.csv --bar-suffix 30m --folds 4 --purge-days 5`
   - Inspect **Net P&L**, **True Daily MTM Sharpe**, **Deflated Sharpe Ratio (DSR)**, **Return on Peak Margin**, **Intrabar OHLC SL Triggers**, **Total Charges % of Gross**, and **Positive OOS Folds**.
4. **Cost, Liquidity & Margin Realism Check**:
   - Use `estimate_option_cost` to verify how much of the target profit per trade is consumed by ₹20/leg brokerage + 0.15% STT + exchange fees + GST.
   - Prefer liquid 100/500-multiple round strikes (carrying ~83% of NSE OI) over thin 50-pt half-strikes.
   - Enforce SEBI `T-1` pre-expiry exits on any calendar/diagonal spread (zero expiry-day margin offset + `+2%` expiry ELM).
5. **Run Live Kite Paper Recording Before Risking Real Capital**:
   - Run `PYTHONPATH=src python3 -m autotrader.cli paper-record --strategy <name> --record-dir data/recorded` for 3–4 weeks against real Kite bid/ask quotes and verify zero reconciliation mismatches and positive net expectancy.
6. **Report Honestly**:
   - Present metrics clearly in a Markdown table. Flag overfitting risks (low DSR), drawdown tail risk, and any regime where the strategy underperforms.

