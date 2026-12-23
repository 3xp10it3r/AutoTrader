# AutoTrader Real-Data Options Research Report (2024–2026)

This report documents our honest, strictly out-of-sample evaluation of Indian index options strategies on **real NIFTY 50, SENSEX, and India VIX historical data** (Jan 9, 2024 – Dec 23, 2026), using **FY 2026–27 Zerodha/NSE/BSE charges** (flat ₹20/order brokerage, **0.15% sell-side STT**, 0.03553% NFO / 0.0355% BFO transaction fee, SEBI fee, stamp duty, 18% GST, and bid-ask slippage).

> **Honest Verdict**: **No strategy tested here is ready for unattended LIVE capital yet.** While `weekly_vrp_condor` (pre-expiry, zero-weekend-gap) showed strong historical performance in 2024–2025 (`+₹60,986` NIFTY IS, `+₹26,110` SENSEX IS) and stayed marginally positive on SENSEX OOS (`+₹1,541`), it degraded in the low-VIX / high-realized-vol 2025–2026 NIFTY OOS regime (`-₹3,477` net after `₹4,283` charges) and turned negative under harsh 3x-slippage / IV-haircut stress testing. The research did, however, eliminate the biggest account-killing traps and established a clean foundation for live-quote paper data collection.

---

## 1. Datasets & Methodology

Reproduce the exact datasets in seconds (no API key required):

```bash
PYTHONPATH=src python3 -m autotrader.cli fetch-public-history --underlying NIFTY --interval 60m --range 730d --out data/nifty_60m_2y.csv
PYTHONPATH=src python3 -m autotrader.cli fetch-public-history --underlying NIFTY --interval 5m  --range 60d  --out data/nifty_5m_60d.csv
PYTHONPATH=src python3 -m autotrader.cli fetch-public-history --underlying SENSEX --interval 60m --range 730d --out data/sensex_60m_2y.csv
```

* **Chronological Split (zero data snooping)**:
  * **In-Sample (IS, 60%)**: `2024-01-09` → `2025-10-15` (436 trading days) — NIFTY return `+17.5%`, median India VIX `13.97%`, realized vol `13.07%`, median VRP (`VIX - RV10`) `+3.39%` (positive on 85.2% of days).
  * **Out-of-Sample (OOS, 40%)**: `2025-10-16` → `2026-12-23` (292 trading days) — NIFTY return `-0.2%`, median India VIX `13.41%`, **realized vol `13.77%` (> VIX)**, median VRP `+2.70%`.
* **Modeling Caveat**: Public feeds supply real underlying OHLCV + real 30-day **India VIX**, not tick-by-tick exchange option order books. Option chains are reconstructed via Black-Scholes with realistic Indian put skew and bid-ask spreads. Final validation MUST use real exchange option quotes (via Kite Connect `PAPER` mode or historical option chain data).
* **Sizing**: 1 lot (`NIFTY` = 65 qty, `SENSEX` = 25 qty), ₹2,00,000 capital, `15 bps` baseline slippage (`45 bps` in stress tests).

---

## 2. Empirical Results Summary

### A. Intraday Daily Baselines — Real 5-Minute NIFTY (60 Trading Days: Sep–Dec 2026)

| Strategy (1 lot NIFTY, MIS) | Trades | Win Rate | Gross P&L | 2026 Charges | Net P&L | Profit Factor | Max DD |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `orb_debit_spread` | 58 | 43.1% | **+₹3,520** | ₹7,975 | -₹4,455 | 0.86 | ₹9,868 |
| `vwap_credit_spread` | 113 | 32.7% | -₹3,068 | ₹12,017 | -₹15,085 | 0.56 | ₹16,312 |
| `iron_condor` (daily) | 57 | 19.3% | -₹18,714 | ₹11,751 | -₹30,464 | 0.04 | ₹30,464 |

**Key takeaway**: Even when `orb_debit_spread` generated **positive gross edge (+₹3,520)**, 58 intraday trades racked up **₹7,975 in FY 2026–27 brokerage + 0.15% STT + taxes**, wiping out the edge. High-frequency daily intraday trading on 1 lot is structurally crushed by Indian F&O friction.

### B. 0-DTE Expiry-Day-Only Intraday Iron Condor (Zero Overnight Risk)

| Dataset | Window | Trades | Win Rate | Gross P&L | 2026 Charges | Net P&L | PF |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| NIFTY 60m | IS (89 exp days) | 89 | 52.8% | -₹93,220 | ₹17,139 | **-₹1,10,359** | 0.24 |
| NIFTY 60m | OOS (60 exp days) | 59 | 55.9% | -₹43,089 | ₹11,340 | **-₹54,429** | 0.32 |
| NIFTY 5m | Sep–Dec 2026 (10 exp days) | 10 | 10.0% | -₹13,286 | ₹1,922 | **-₹15,208** | 0.04 |
| SENSEX 60m | OOS (58 exp days) | 58 | 37.9% | -₹1,03,136 | ₹11,191 | **-₹1,14,327** | 0.11 |

**Key takeaway**: **Never run mechanical 0-DTE expiry-day short condors.** Tiny 0-DTE credits cannot absorb expiry-day gamma spikes.

### C. Multi-Day Positional (`NRML`) Walk-Forward & Cross-Index Validation (728 Trading Days)

| Strategy | Index & Split | Trades | Win Rate | Gross P&L | 2026 Charges | Net P&L | PF | Max DD |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `weekly_vrp_condor` (pre-expiry, no-weekend) | **NIFTY IS** (2024–25) | 49 | 93.9% | +₹70,473 | ₹9,487 | **+₹60,986** | 6.57 | ₹6,696 |
| `weekly_vrp_condor` (pre-expiry, no-weekend) | **NIFTY OOS** (2025–26) | 22 | 72.7% | +₹806 | ₹4,283 | **-₹3,477** | 0.88 | ₹12,747 |
| `weekly_vrp_condor` (pre-expiry, no-weekend) | **SENSEX IS** (2024–25) | 51 | 84.3% | +₹36,026* | ~₹9,916 | **+₹26,110** | 1.65 | ₹14,946 |
| `weekly_vrp_condor` (pre-expiry, no-weekend) | **SENSEX OOS** (2025–26) | 24 | 75.0% | +₹6,200* | ~₹4,659 | **+₹1,541** | 1.06 | ₹8,559 |
| `weekly_vrp_condor` (pre-expiry, no-weekend) | **NIFTY OOS Stress** (45bps + 0.85x IV) | 11 | 63.6% | -₹4,228 | ₹2,141 | **-₹6,369** | 0.63 | ₹10,158 |
| `swing_trend_debit` | **NIFTY IS** (2024–25) | 52 | 42.3% | +₹21,466 | ₹6,909 | **+₹14,557** | 1.15 | ₹12,272 |
| `swing_trend_debit` | **NIFTY OOS** (2025–26) | 31 | 32.3% | -₹1,541 | ₹4,140 | **-₹5,680** | 0.91 | ₹17,891 |
| `monthly_vrp_condor` (18–35 DTE, 200pt wing) | **NIFTY IS / OOS** | 20 / 11 | 75% / 55% | +₹1,199 / -₹8,990 | ₹4,588 / ₹2,759 | -₹3,389 / -₹11,748 | 0.84 / 0.38 | ₹19,352 / ₹16,045 |

*(Weekly positional strategies held across weekends suffered their top 5 worst losses on Monday morning gaps—e.g. Aug 5, 2024 Yen-carry crash, Nov 25, 2024 election gap, Apr 7, 2025 tariff crash—proving why `exit_before_weekend = true` is a mandatory structural guardrail for short options.)*

### D. Real 2026 NSE Exchange Option Chain Backtest (Zero Black-Scholes Price Reconstruction)

Downloaded directly from public real-price archives:
* **Hugging Face (`thetrademarkk/india-index-options-1m`)**: 26 real 2026 NIFTY weekly/monthly expiries (`2026-01-06` → `2026-07-28`, **607,291** real 15m option rows + **4,132** spot bars, **103 trading sessions**).
* **Official NSE UDiFF F&O Bhavcopy (`nsearchives.nseindia.com`)**: 35 official daily exchange archives (`2026-11-01` → `2026-12-22`, **72,596** option rows).

Replaying strategies directly on **actual NSE traded option prices** (solving IV & Greeks from real market option prices):

| Strategy (1 lot NIFTY, real 2026 NSE option prices) | Trades | Win Rate | Gross P&L | 2026 Charges | Net P&L | PF | Max DD |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `swing_trend_debit` *(sample too small)* | 2 | 50.0% | +₹5,278 | ₹301 | +₹4,977 | 2.55 | ₹3,214 |
| `weekly_vrp_spread` | 10 | 60.0% | -₹5,145 | ₹1,111 | -₹6,256 | 0.43 | ₹7,970 |
| `weekly_vrp_condor` | 6 | 50.0% | -₹12,386 | ₹1,252 | -₹13,638 | 0.24 | ₹15,313 |
| `vwap_credit_spread` (MIS) | 161 | 50.9% | -₹1,736 | ₹16,860 | -₹18,595 | 0.66 | ₹19,457 |
| `iron_condor` (MIS) | 96 | 44.8% | -₹4,735 | ₹19,668 | -₹24,403 | 0.41 | ₹25,291 |
| `orb_debit_spread` (MIS) | 92 | 31.5% | -₹29,120 | ₹11,926 | -₹41,046 | 0.50 | ₹46,350 |

**Critical discovery**: Comparing Section C (30-day VIX proxy) against Section D (real 2026 exchange option prices) shows that **actual short-dated NSE weekly options trade at tighter implied volatility than 30-day India VIX**. Any strategy MUST be developed and validated on **real exchange option chain prices**, never on VIX-reconstructed Black-Scholes prices alone.

### E. Full 2.5-Year Real Exchange Option Chain Walk-Forward Study (`2023-12-21` → `2026-07-02`, 2.64M Rows)

Using 130 real NIFTY expiries (`2,017,292` rows, 603 trading sessions) and 34 real BSE SENSEX expiries (`626,390` rows, 185 trading sessions) from Hugging Face (`thetrademarkk/india-index-options-1m`) aligned with real India VIX and protected by `EventBlackoutCalendar` (RBI MPC, Union Budget, Election dates):

1. **In-Sample Discovery (`2023-12-21` → `2025-06-05`, 361 real NSE sessions)**:
   - Every mechanical weekly debit spread (`orb_debit_spread`, `swing_trend_debit`, `trend_pullback_debit`) lost `-₹30,119` to `-₹48,660` (28%–37% win rates).
   - Daily intraday credit strategies lost `-₹45,282` to `-₹90,115` (`₹40k–₹66k` in charges alone).
   - **Key Anatomy Breakthrough**: In `weekly_vrp_spread`, `BEAR_CALL` spreads in downtrends earned `+₹7,843` (`86.7%` win rate), while `BULL_PUT` suffered from an unfavorable `60% target / 1.75x SL` asymmetry (`AvgLoss/AvgWin = 4.2x`). Fixing the payoff geometry (`SL = 1.0x`, `target = 0.80`, `wing = 250–300 pts`, `exit_before_weekend = True`, `allow_bear_calls = True`) produced a broad profitable parameter plateau (`+₹4,588` to `+₹14,047` across all 6 neighboring configurations).

2. **Untouched Out-of-Sample & Stress Validation of Locked Winner `C5`**
   (`weekly_vrp_spread`: `short_delta=0.22`, `wing=250`, `SL=1.0x`, `target=0.80`, `min_vrp=0.01`, `exit_before_weekend=True`, `enable_event_blackout=True`, 1 lot):

| Real Exchange Option Chain Dataset | Trades | Win Rate | Gross P&L | 2026 Charges | **Net P&L** | **PF** | **Max DD** |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **NIFTY 50 In-Sample** (`2023-12`–`2025-06`, 361d, 30m) | 38 | 68.4% | +₹15,818 | ₹3,916 | **+₹11,901** | **1.36** | ₹11,361 (5.7%) |
| **NIFTY 50 Out-of-Sample** (`2025-06`–`2026-07`, 242d, 30m) | 18 | 61.1% | +₹2,525 | ₹1,923 | **+₹603** | **1.04** | ₹7,946 (4.0%) |
| **NIFTY 50 OOS 3x-Slippage Stress** (`45 bps` slippage) | 18 | 61.1% | +₹1,966 | ₹1,922 | **+₹44** | **1.00** | ₹8,336 (4.2%) |
| **NIFTY 50 High-Res 15m 2026** (`2025-12`–`2026-07`, 103d) | 10 | **70.0%** | **+₹3,156** | ₹1,089 | **+₹2,067** | **1.33** | **₹5,570 (2.8%)** |
| **Cross-Index BSE SENSEX** (`2025-08`–`2026-07`, 185d, 30m) | 7 | 57.1% | **+₹454** | ₹796 | -₹342 | 0.97 | ₹5,802 (2.9%) |

**Honest Interpretation**:
- `C5` is our **first strategy to stay positive gross across all 5 real exchange datasets** and **positive net after FY 2026–27 costs on NIFTY IS, NIFTY OOS, 3x-slippage OOS, and 15-minute 2026 NIFTY**, with tight drawdowns (`2.8%–5.7%`).
- However, at **1 lot NIFTY**, flat ₹80/trade brokerage + 0.15% STT still consumes ~32% of gross profits, making the OOS net margin modest (`PF 1.04` on 30m OOS, `PF 1.33` on 15m 2026). It is now the **recommended `PAPER` mode baseline** to run against live Zerodha Kite bid/ask quotes for 3–4 weeks before risking real capital.

---

## 3. Practical Conclusions & Path to a Real Live Edge

1. **What to AVOID completely**:
   - Daily 1-lot intraday option selling/buying (charges + slippage dominate).
   - 0-DTE expiry-day short condors (catastrophic gamma).
   - Holding short weekly options over Saturday/Sunday (weekend macro gaps blow past stop-losses).
2. **Why `weekly_vrp_condor` degraded in 2025–2026 OOS**:
   - In 2025–2026, NIFTY's realized volatility (`13.77%`) exceeded median India VIX (`13.41%`) while NIFTY chopped flat (`-0.2%`) with sharp Monday→Tuesday overnight gaps (`-₹8,227`, `-₹6,467`, `-₹5,564`).
   - Also note: NSE shifted NIFTY weekly expiry from Thursday to Tuesday in September 2025; historical pre-Sept-2025 cycles used different expiry weekdays than our uniform 2026 calendar.
3. **Next concrete steps before risking ₹1 of real capital**:
   - **Step A — Capture real live option chain data** using Kite Connect (`autotrader fetch-kite-history` + live paper sessions) to measure *actual* 1-DTE/weekly implied volatility term structure, bid-ask spreads, and skew (eliminating 30-day VIX proxy error).
   - **Step B — Add strict regime gating & event blackouts**: sit in cash when `VIX < 13.5%`, when `VIX` is spiking (`VIX / VIX_SMA10 > 1.12`), or ahead of RBI/Fed/Budget/US CPI overnight events.
   - **Step C — Run 4+ weeks of live `PAPER` trading** against real Kite quotes and confirm positive expectancy after actual bid/ask fills and 2026 charges before flipping `AUTOTRADER_MODE=LIVE`.
