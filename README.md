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
3. **Hard `RiskManager` + Broker-Side Resting Exchange `SL-L`**:
   - Defined-risk check (`require_defined_risk = true`) blocks all naked short options (supporting verticals, condors, iron flies, and forward-covered calendars/diagonals).
   - Daily loss circuit breaker (`max_daily_loss_inr` & `max_daily_loss_pct`), per-trade max risk cap, max lots, max open positions, max trades/day, bid-ask spread liquidity filter, ex-ante macro event blackouts, pre-trade Kite `POST /margins/basket` check, and automatic exchange quantity-freeze slicing.
   - Places exchange-resting disaster `SL-L` buyback orders on short legs in `LIVE` mode (protecting against VPS disconnects) and escalates emergency rollbacks to SEBI-protected `MARKET` (`market_protection = -1`) if limits stall.
   - Auto square-off at **15:15 IST** (ahead of Zerodha's `15:26` F&O MIS square-off), calendar-aware **SEBI CAS 2.0 `15:45 IST` continuous F&O monitoring** (effective Dec 7, 2026), and mandatory holiday-safe **T-1** exit on calendar/diagonal spreads before near-leg expiry.
4. **SEBI April 2026 Retail Algo Compliance & Deep-Research Quant Core**:
   - **Black-76 pricing off put-call-parity synthetic forward** (`F = K + e^(rT)(C - P)`), zero-parameter **Blended Vol Forecast (`0.5*VIX + 0.5*EWMA94`)**, **Yang-Zhang OHLC RV**, `% of spot` wide protective wings (`2.0%`), multi-expiry surfaces, round-strike (100/500-multiple) liquidity selection, **strictly causal `T-1` official NSE Participant-Wise OI crash veto (`fii_pcr_z`, `cli_opt_z`)**, **4-shock correlated intrabar MTM**, **QISM 4-timestamp Implementation Shortfall telemetry**, and automatic 60-day startup warmup.
   - Verifies egress public IP matches `AUTOTRADER_EXPECTED_STATIC_IP`, enforces `< 10 orders/sec`, and enforces non-zero `market_protection`.
5. **Exact FY 2026–27 Zerodha / NSE / BSE Cost Model**:
   - Flat ₹20/order brokerage, **0.15% sell-side STT** (Apr 1, 2026 Budget revision), 0.03553% NFO / 0.0355% BFO transaction fee, SEBI turnover fee, 0.003% buy-side stamp duty, 18% GST, liquidity-tiered spreads, and bid-ask slippage.

---

## Included Defined-Risk Strategies & Real-Data Research

`AutoTrader` ships with 13 transparent, strictly defined-risk templates (intraday `MIS` and multi-day positional `NRML`) plus an honest real-data study in [docs/RESEARCH_REPORT.md](docs/RESEARCH_REPORT.md):

| Strategy | Mode | Regime | Structure | Risk Profile |
| :--- | :--- | :--- | :--- | :--- |
| **`multi_sleeve_portfolio` (Default Arch A)** | NRML | Orthogonal 2-Sleeve | Concurrent `cal_protected_credit` + `vix_crush_put_spread` Pillai v2 (`+0.02` wkly corr, `4/4` WF folds) | Strictly defined-risk (`2%` wings, SEBI T-1) |
| **`cal_protected_credit`** | NRML | Positive Blended VRP + Calm OI | SELL near-wk `0.22Δ` round-strike / BUY next-wk `2.0%` OTM wing (holiday-safe SEBI T-1 exit) | Capped at diagonal spread risk |
| **`vix_crush_put_spread` (Pillai v2)** | NRML | High-VIX / 3d-Dip Stabilization | `2.0%`-wide Bull Put spread gated by VIX stabilization, SMA50 support, & T-1 FII OI veto | Capped at wing width minus credit |
| **`weekly_vrp_spread` (v3)** | NRML | Positive Blended VRP + Trend | `2.0%` wide-wing Bull Put / Bear Call (NIFTY + SENSEX cross-index validated) + T-1 OI veto | Capped at wing width minus credit |
| `calendar_diagonal` | NRML | Inverted VRP / Backwardation | Long-vega `%`-of-spot SELL near weekly / BUY next weekly (mandatory SEBI T-1 exit) | Capped near net debit paid |
| `regime_vrp_portfolio` | NRML | Adaptive 3-Regime | Routes between VRP Credit Spread, Long-Vega Calendar (T-1 exit), & Cash | Strictly defined-risk / Cash |
| `weekly_vrp_condor` | NRML | Low-trend, True VRP > 0 | Pre-expiry Iron Condor (Yang-Zhang RV + optional leg-wise SL) | Capped at wing width minus credit |
| `monthly_vrp_condor` | NRML | Low-gamma monthly | 18–35 DTE Iron Condor, exits by 7 DTE | Capped at wing width minus credit |
| `swing_trend_debit` | NRML | Breakout + low VIX | Multi-day Bull Call / Bear Put debit spread | Capped at net debit paid |
| `trend_pullback_debit` | NRML | Pullback trend | EMA(8/21) pullback vertical debit spread | Capped at net debit paid |
| `iron_condor` | MIS | Intraday range | Short OTM CE + PE (~0.16Δ) + protective wings | Capped at wing width minus credit |
| `orb_debit_spread` | MIS | Intraday breakout | Opening Range Breakout vertical debit spread | Capped at net debit paid |
| `vwap_credit_spread` | MIS | Intraday trend | EMA(9/21) + VWAP credit spread | Capped at wing width minus credit |

---

## Quick Start (Zero Risk, Real NIFTY/SENSEX + India VIX Data)

Requires **Python 3.12+** (zero third-party dependencies needed for backtesting, historical fetching, paper trading, tests, and MCP server; optional `pyarrow` for Hugging Face parquet export and `kiteconnect` for `KiteTicker` WebSocket).

```bash
# 1. Run full test suite (38 unit + integration tests)
PYTHONPATH=src pytest -v

# 2. Sync official T-1 NSE Participant-Wise OI & check Paper-to-Live readiness gates
PYTHONPATH=src python3 -m autotrader.cli sync-participant-oi --online
PYTHONPATH=src python3 -m autotrader.cli live-readiness
PYTHONPATH=src python3 -m autotrader.cli shortfall-report

# 3. Download REAL historical NSE/BSE multi-expiry option chain CSVs & run honest purged walk-forward
PYTHONPATH=src python3 -m autotrader.cli fetch-hf-options --underlying NIFTY --from-expiry 2026-01-01 --to-expiry 2026-07-31 --bar-minutes 15 --out-dir data/real_options/NIFTY
PYTHONPATH=src python3 -m autotrader.cli backtest-real-options --strategy multi_sleeve_portfolio --spot-csv data/real_options/NIFTY/NIFTY_spot_15m.csv --options-dir data/real_options/NIFTY --vix-csv data/nifty_60m_2y.csv
PYTHONPATH=src python3 -m autotrader.cli rolling-walk-forward --strategy multi_sleeve_portfolio --spot-csv data/real_options/NIFTY_30m/NIFTY_spot_30m.csv --options-dir data/real_options/NIFTY_30m --vix-csv data/nifty_60m_2y.csv --folds 4

# 4. Run PAPER trading on LIVE Kite multi-expiry quotes while recording real bid/ask depth & OI
PYTHONPATH=src python3 -m autotrader.cli paper-record --strategy multi_sleeve_portfolio

# 5. Run a simulated offline PAPER session & inspect status
PYTHONPATH=src python3 -m autotrader.cli paper --strategy multi_sleeve_portfolio
PYTHONPATH=src python3 -m autotrader.cli status
```

Optional editable install (`autotrader` command on `PATH`):
```bash
pip install -e .
```

---

## Using Inside Antigravity

When you open this repository in Antigravity, `.agents/plugins/kite-trader/` is discovered automatically and provides:
- **MCP Server (`autotrader`)**: Lets Antigravity call `list_strategies`, `compare_strategies`, `run_backtest`, `run_real_chain_backtest`, `run_walk_forward`, `sync_participant_oi`, `get_execution_shortfall_report`, `check_live_readiness`, `estimate_option_cost`, `run_paper_session`, `get_system_status`, `get_ledger_report`, and `set_kill_switch`.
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
5. **Start Automated Live Daemon (1 lot minimum first, only after multi-week `paper-record` validation!)**:
   ```bash
   PYTHONPATH=src python3 -m autotrader.cli live --strategy weekly_vrp_spread
   ```
6. **Emergency Kill Switch** (anytime from CLI or Antigravity MCP):
   ```bash
   PYTHONPATH=src python3 -m autotrader.cli kill-switch --on --reason "Manual halt"
   ```
