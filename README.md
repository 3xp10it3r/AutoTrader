# AutoTrader — Deterministic Indian Options Engine + Antigravity Plugin

A safety-first, fully automated Indian options trading framework for **Zerodha Kite Connect v3**, designed to be researched, monitored, and controlled from inside **Antigravity** via a bundled MCP server, lifecycle hooks, rules, and operational skills.

> **Important disclaimer**: No automated tool guarantees profit—especially in F&O/options, where leverage, gamma, and transaction costs are unforgiving. This system eliminates common *engineering and execution errors* (naked short legs, double orders, partial-fill orphans, forgotten stop-losses, SEBI rejections) and locks execution to **`PAPER` mode by default** so you can backtest and paper-trade thoroughly before risking real capital.

---

## Architecture: Why Errors Stay Low

```text
┌─────────────────────────────────────────────────────────────────────────┐
│                    Antigravity Control Plane                            │
│  .agents/plugins/kite-trader/                                           │
│   ├─ mcp_config.json   -> autotrader stdio MCP (research/monitor/kill)  │
│   ├─ hooks.json        -> PreToolUse guard (blocks secrets/raw orders)  │
│   ├─ rules/AGENTS.md   -> Always-on defined-risk & SEBI rules           │
│   └─ skills/           -> research-strategy, premarket, postmarket      │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ Control & Audit (NEVER real-time orders)
                                ▼
┌─────────────────────────────────────────────────────────────────────────┐
│             Deterministic Options Engine (src/autotrader/)              │
│  Strategy -> Hard RiskManager -> Hedge-First ExecutionEngine -> Broker  │
│                                      │                                  │
│                          SQLite WAL Ledger (idempotency + kill switch)  │
└─────────────────────────────────────────────────────────────────────────┘
```

### Core Error-Prevention Invariants
1. **LLM never fires raw live orders**: Real-time tick/bar evaluation, risk checks, and multi-leg sequencing run purely in deterministic Python code.
2. **Hedge-First / Unwind-Short-First Execution**:
   - On **entry**, protective BUY hedge wings are placed and confirmed `COMPLETE` *before* any SHORT leg is submitted (guarantees Zerodha hedge margin benefit & zero naked exposure).
   - If any entry leg rejects or times out, **automatic partial-fill rollback** immediately unwinds already-filled legs (closing shorts first, then hedges).
   - On **exit / emergency flatten**, SHORT legs close *before* protective BUY hedges.
3. **Hard `RiskManager` (unbypassable)**:
   - Defined-risk check (`require_defined_risk = true`) blocks all naked short options.
   - Daily loss circuit breaker (`max_daily_loss_inr` & `max_daily_loss_pct`), per-trade max risk cap, max lots, max open positions, max trades/day, bid-ask spread liquidity filter, and IST trading window.
   - Auto square-off at **15:12 IST** (ahead of Zerodha's 15:20 MIS cutoff and expiry-day 0.15% ITM exercise STT trap).
4. **SEBI April 2026 Retail Algo Compliance**:
   - Verifies egress public IP matches `AUTOTRADER_EXPECTED_STATIC_IP` before touching Kite order endpoints.
   - Enforces sliding-window rate limit (`< 10 orders/sec`, default `5 OPS`) to stay within unregistered personal algo limits.
   - Defaults to protective `LIMIT` orders and enforces non-zero `market_protection` (`-1` automatic or custom %) on any `MARKET` order.
5. **Exact FY 2026–27 Zerodha / NSE / BSE Cost Model**:
   - Flat ₹20/order brokerage, **0.15% sell-side STT** (Apr 1, 2026 Budget revision), 0.03553% NFO / 0.0355% BFO transaction fee, SEBI turnover fee, 0.003% buy-side stamp duty, 18% GST, and bid-ask slippage.

---

## Included Defined-Risk Strategies & Real-Data Research

`AutoTrader` ships with 7 transparent, strictly defined-risk templates (intraday `MIS` and multi-day positional `NRML`) plus an honest 3-year real-data walk-forward study in [docs/RESEARCH_REPORT.md](docs/RESEARCH_REPORT.md):

| Strategy | Mode | Regime | Structure | Risk Profile |
| :--- | :--- | :--- | :--- | :--- |
| `weekly_vrp_condor` | NRML | Low-trend, VIX > RV | Pre-expiry Iron Condor (no weekend exposure) | Capped at wing width minus credit |
| `weekly_vrp_spread` | NRML | Trend + VRP | 2-leg Bull Put / Bear Call credit spread | Capped at wing width minus credit |
| `monthly_vrp_condor` | NRML | Low-gamma monthly | 18–35 DTE Iron Condor, exits by 7 DTE | Capped at wing width minus credit |
| `swing_trend_debit` | NRML | Breakout + low VIX | Multi-day Bull Call / Bear Put debit spread | Capped at net debit paid |
| `iron_condor` | MIS | Intraday range | Short OTM CE + PE (~0.16Δ) + protective wings | Capped at wing width minus credit |
| `orb_debit_spread` | MIS | Intraday breakout | Opening Range Breakout vertical debit spread | Capped at net debit paid |
| `vwap_credit_spread` | MIS | Intraday trend | EMA(9/21) + VWAP credit spread | Capped at wing width minus credit |

---

## Quick Start (Zero Risk, Real NIFTY/SENSEX + India VIX Data)

Requires **Python 3.12+** (zero third-party dependencies needed for backtesting, historical fetching, paper trading, tests, and MCP server).

```bash
# 1. Run tests
pytest -v

# 2. Download real 3-year NIFTY 50 & SENSEX + India VIX historical data (no API key needed)
PYTHONPATH=src python3 -m autotrader.cli fetch-public-history --underlying NIFTY --interval 60m --range 730d --out data/nifty_60m_2y.csv
PYTHONPATH=src python3 -m autotrader.cli fetch-public-history --underlying NIFTY --interval 5m  --range 60d  --out data/nifty_5m_60d.csv

# 3. Run chronological In-Sample (60%) / Out-of-Sample (40%) walk-forward validation
PYTHONPATH=src python3 -m autotrader.cli walk-forward --strategy weekly_vrp_condor --csv data/nifty_60m_2y.csv

# 4. Compare all strategies side-by-side on real or synthetic sessions
PYTHONPATH=src python3 -m autotrader.cli compare --csv data/nifty_5m_60d.csv

# 5. Download REAL historical NSE option chain CSVs (official Bhavcopy + 1m/15m Hugging Face chains)
PYTHONPATH=src python3 -m autotrader.cli fetch-nse-bhavcopy --underlying NIFTY --from-date 2026-11-01 --to-date 2026-12-22 --out data/nse_bhavcopy/nifty_bhavcopy.csv
PYTHONPATH=src python3 -m autotrader.cli fetch-hf-options --underlying NIFTY --from-expiry 2026-01-01 --to-expiry 2026-07-31 --bar-minutes 15 --out-dir data/real_options/NIFTY
PYTHONPATH=src python3 -m autotrader.cli backtest-real-options --strategy weekly_vrp_condor --spot-csv data/real_options/NIFTY/NIFTY_spot_15m.csv --options-dir data/real_options/NIFTY

# 6. (Optional) Download official candles via Kite Connect v3 once your API token is active
PYTHONPATH=src python3 -m autotrader.cli fetch-kite-history --token 256265 --from-date 2026-01-01 --to-date 2026-12-23 --interval 5minute --out data/kite_nifty_5m.csv

# 7. Run a full automated PAPER session (persists orders, fills & P&L to data/autotrader.db)
PYTHONPATH=src python3 -m autotrader.cli paper --strategy iron_condor

# 8. Inspect live system status & SQLite ledger
PYTHONPATH=src python3 -m autotrader.cli status
```

Optional editable install (`autotrader` command on `PATH`):
```bash
pip install -e .
```

---

## Using Inside Antigravity

When you open this repository in Antigravity, `.agents/plugins/kite-trader/` is discovered automatically and provides:
- **MCP Server (`autotrader`)**: Lets Antigravity call `list_strategies`, `compare_strategies`, `run_backtest`, `estimate_option_cost`, `run_paper_session`, `get_system_status`, `get_ledger_report`, and `set_kill_switch`.
- **Lifecycle Hooks (`hooks.json`)**:
  - `PreToolUse` hard-blocks printing `.env`/Kite secrets or bypassing `RiskManager` via raw `api.kite.trade/orders` commands, and forces confirmation before `autotrader live` or disabling the kill switch.
  - `PostToolUse` writes sanitized JSONL audit entries to `logs/audit.jsonl`.
- **Skills**: Ask Antigravity to run your **research-strategy**, **premarket-checklist**, or **postmarket-review** workflow.
- **Optional Zerodha Official Hosted Read-Only Kite MCP**: Copy `.agents/plugins/kite-trader/mcp_config.kite_official.example.json` into your Antigravity MCP config to connect `https://mcp.kite.trade/mcp` for live read-only holdings/positions/margin queries inside chat.

---

## Going Live on Zerodha Kite (VPS / Static IP Checklist)

1. **Get a Static IP** (e.g., an Indian Mumbai VPS with a fixed IPv4 address) and whitelist it at `developers.kite.trade` → *Profile → IP Whitelist*.
2. **Create a Kite Connect App**:
   - *Connect plan* (₹500/month, waived via credits for active traders) if pulling live quotes & historical data from Kite.
   - *Personal plan* (Free) if sourcing market data externally and only placing orders via Kite.
3. **Configure `.env`** (copy from `.env.example`, never commit `.env`):
   - Set `KITE_API_KEY`, `KITE_API_SECRET`, `AUTOTRADER_EXPECTED_STATIC_IP`.
   - Set `AUTOTRADER_MODE=LIVE` and `AUTOTRADER_LIVE_CONFIRM=I_UNDERSTAND_LIVE_OPTIONS_RISK` **only** after passing multi-week paper trading.
4. **Daily Morning Auth (before 09:15 IST)**:
   ```bash
   PYTHONPATH=src python3 -m autotrader.cli auth-url
   # Log in via Kite 2FA, copy request_token from redirect URL:
   PYTHONPATH=src python3 -m autotrader.cli auth-exchange --request-token <TOKEN>
   # Put the resulting KITE_ACCESS_TOKEN into .env
   ```
5. **Start Automated Live Daemon (1 lot minimum first!)**:
   ```bash
   PYTHONPATH=src python3 -m autotrader.cli live --strategy iron_condor
   ```
6. **Emergency Kill Switch** (anytime from CLI or Antigravity MCP):
   ```bash
   PYTHONPATH=src python3 -m autotrader.cli kill-switch --on --reason "Manual halt"
   ```
