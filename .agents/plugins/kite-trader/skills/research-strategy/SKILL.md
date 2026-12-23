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
2. **Run Side-by-Side Comparison**:
   - Call `compare_strategies` across at least 60 sessions (or pass the user's real historical CSV via `csv_path`).
   - Compare **Net P&L**, **Total Charges % of Gross P&L**, **Max Drawdown**, **Profit Factor**, **Expectancy**, and **Blocked Intents**.
3. **Out-of-Sample & Seed Stress Test**:
   - Never judge a strategy from a single seed or single month.
   - Run `run_backtest` on at least 3 disjoint seeds (e.g. `seed=42`, `seed=108`, `seed=999`) or split real historical CSV data into an in-sample tuning period and a held-out out-of-sample test period.
4. **Cost & Slippage Check**:
   - Use `estimate_option_cost` to verify how much of the target profit per trade is consumed by ₹20/leg brokerage + 0.15% STT + exchange fees + GST (note: a 4-leg Iron Condor costs ₹160+ in brokerage alone across entry+exit!).
   - Reject strategies whose average gross win is less than 3x round-trip costs.
5. **Run Paper Simulation**:
   - Run `run_paper_session` on the strongest candidate and inspect `get_ledger_report` to verify zero reconciliation mismatches and clean risk-event behavior.
6. **Report Honestly**:
   - Present metrics clearly in a Markdown table. Flag overfitting risks, drawdown tail risk, and any regime where the strategy underperforms.
