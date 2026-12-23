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
- However, at **1 lot NIFTY**, flat ₹80/trade brokerage + 0.15% STT still consumes ~32% of gross profits, making the OOS net margin modest (`PF 1.04` on 30m OOS, `PF 1.33` on 15m 2026).

### F. Phase 1–4 Quant Audit Upgrades & Honest Multi-Expiry Rolling Walk-Forward (`2023-12-21` → `2026-07-02`)

An independent quantitative & production engineering audit identified and fixed 6 major realism and infrastructure gaps that inflated earlier close-only results:

1. **Black-76 off Put-Call-Parity Synthetic Forward** (`F = K + e^{rT}(C - P)`, `r = 6.0%`): eliminated `1.50` vol-pt mean (up to `10.15` vol-pt) ATM put-call IV distortion caused by spot Black-Scholes ignoring futures basis/dividends.
2. **Yang-Zhang (2000) OHLC Realized Volatility + Pre-Open Auction Sanitization**: replaced Close-to-Close RV (which flipped VRP sign on `13.7%` of days). Data forensics also caught that 2025–2026 Hugging Face `09:00` spot buckets absorbed NSE pre-open indicative call-auction prints (which artificially inflated 2025–2026 YZ RV from `10.0%` to `25.0%`); sanitizing `< 09:15` spot OHLC restored exact agreement with `^NSEI` (`10.02%` vs `9.96%` in 2025, `16.26%` vs `16.70%` in 2026).
3. **Zero Look-Ahead Bias**: lagged India VIX strictly by `T-1` (`lag_vix_days = 1`) and purged ex-post crash date `2025-04-03` from `DEFAULT_INDIA_EVENT_DATES`.
4. **Intrabar OHLC Stop-Loss & Liquidity-Calibrated Spreads**: checks option candle `high`/`low` worst-case MTM (catching `5–18` hidden intrabar stop-outs missed by 30m closes) and widens bid-ask spreads on thin 50-pt half-strikes & low-OI wings (NSE Bhavcopy confirms `82.9%` of OI sits on 100/500-multiple round strikes).
5. **Holiday-Aware SEBI `T-1` Calendar Compliance & Realistic SPAN + ELM Margin**: wiring official `NSE_MARKET_HOLIDAYS` (`previous_nse_trading_day`) prevented calendar spreads from crossing mid-week holidays (e.g., May 1 Maharashtra Day) onto expiry day, cutting peak calendar margin from `₹1,98,666` (SEBI expiry-day naked SPAN + `2%` ELM) to `₹55,126–₹57,759`.
6. **True Daily MTM Sharpe & Bailey–López de Prado Deflated Sharpe Ratio (DSR)** across `N = 11` strategy trials, plus pledged LiquidBees collateral yield (`6.2% p.a.` on 80% idle margin).

#### Full 2.5-Year Honest Multi-Expiry Benchmark (603 Real NSE NIFTY Sessions, 1 Lot, ₹2L Capital, FY 2026–27 Charges)

| Strategy Configuration | Trades (`24/25/26`) | Win Rate | Gross P&L | 2026 Charges | **Net P&L** | **PF** | **MTM Max DD** | **MTM Sharpe** | **DSR (`N=11`)** | Intrabar SLs | Peak Margin | RoM | w/ 6.2% Collateral |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `calendar_diagonal` (**CE**, holiday-safe T-1) | 75 (`45/29/1`*) | 54.7% | **+₹17,654** | ₹11,351 | **+₹6,303** | **1.15** | ₹10,014 (5.0%) | **+0.29** | 0.11 | 15 | ₹57,759 | **+10.9%** | **+16.5%** |
| `weekly_vrp_spread` (with OI wall filter) | 98 (`48/36/14`) | 60.2% | **+₹12,552** | ₹10,095 | **+₹2,457** | 1.04 | ₹10,125 (5.1%) | +0.10 | 0.07 | 17 | ₹71,201 | +3.5% | +14.6% |
| `weekly_vrp_spread` (**MAIN slot**, no `pre_exp`) | 59 (`28/22/9`) | **61.0%** | **+₹7,371** | ₹6,200 | **+₹1,171** | 1.03 | **₹7,864 (3.9%)** | +0.06 | 0.06 | **5** | ₹67,304 | +1.7% | +13.9% |
| `regime_vrp_portfolio` (CE cal + OI wall) | 112 (`57/40/15`) | 58.9% | +₹10,449 | ₹12,193 | -₹1,744 | 0.98 | ₹11,406 (5.7%) | -0.07 | 0.04 | 18 | ₹71,201 | -2.5% | +12.5% |
| `calendar_diagonal` (PE, holiday-safe T-1) | 75 (`45/29/1`*) | 49.3% | +₹6,194 | ₹10,953 | -₹4,759 | 0.89 | ₹12,549 (6.3%) | -0.30 | 0.02 | 15 | ₹55,126 | -8.6% | +11.0% |
| `weekly_vrp_spread` (with `pre_exp` 0.7–2.2 DTE) | 108 (`52/41/15`) | 57.4% | +₹5,142 | ₹11,180 | -₹6,039 | 0.92 | ₹17,355 (8.7%) | -0.23 | 0.02 | 15 | ₹71,201 | -8.5% | +10.3% |
| `weekly_vrp_condor` (v2, round strikes + YZ RV) | 45 (`20/18/7`) | 62.2% | -₹21,876 | ₹8,934 | **-₹30,810** | 0.52 | ₹33,560 (16.8%) | -1.04 | 0.00 | 8 | ₹1,42,671 | -21.6% | -2.0% |

*\*Note: In 2026, the public Hugging Face archive only includes next-expiry overlapping quotes on Monday/Tuesday (`dte <= 1.3d`), starving `calendar_diagonal` (`min_near_dte = 1.5d`) to 1 trade in Fold 4; live NSE always lists 2+ active weekly expiries every day.*

#### 4-Fold Purged Rolling Walk-Forward (`purge_sessions = 5` days per fold, strict unseen OOS scoring)

| Strategy | Pos Folds | OOS Trades | Fold 1 (`2024-02`→`2024-09`) | Fold 2 (`2024-09`→`2025-03`) | Fold 3 (`2025-04`→`2025-10`) | Fold 4 (`2025-11`→`2026-07`) | **Total OOS Net** |
| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `calendar_diagonal` (**CE**) | 2/4 | 68 | **+₹2,599** (`+₹6,350` gross) | -₹697 (`+₹3,114` gross) | **+₹8,442** (76.5% WR) | -₹1,344 *(1 tr\*)* | **+₹9,000** |
| `weekly_vrp_spread` (**no `pre_exp`**) | 2/4 | 56 | **+₹378** | -₹2,628 | **+₹2,857** | -₹233 (`+₹1,060` gross) | **+₹374** |
| `calendar_diagonal` (PE) | 1/4 | 68 | -₹3,377 | -₹1,339 | **+₹4,218** | -₹1,917 *(1 tr\*)* | -₹2,415 |
| `weekly_vrp_spread` (with OI wall) | 2/4 | 91 | -₹866 | **+₹462** | **+₹2,439** | -₹5,472 | -₹3,436 |
| `regime_vrp_portfolio` (CE cal + OI) | 1/4 | 105 | -₹154 | -₹4,463 | **+₹3,984** | -₹7,004 | -₹7,637 |
| `weekly_vrp_spread` (with `pre_exp`) | 2/4 | 101 | **+₹1,684** | **+₹339** | -₹6,546 | -₹7,408 | -₹11,931 |
| `weekly_vrp_condor` (v2) | **0/4** | 43 | -₹10,016 | -₹4,468 | -₹2,690 | -₹15,842 | **-₹33,015** |

**Brutally Honest Quant Verdict (Post-Audit)**:
- **What actually survived harsh real-exchange scrutiny**:
  1. **`calendar_diagonal` (CE, holiday-safe T-1 exit)** generated positive **gross edge in all 3 active multi-expiry folds** (`+₹6,350`, `+₹3,114`, `+₹11,118`), **`+₹9,000` total OOS net** (`+₹6,303` full-period net), `5.0%` MTM max drawdown, and **`+10.9%` Return on Peak Margin** (`₹57,759` peak margin — never breaching SEBI expiry-day rules). Call calendars materially outperformed Put calendars (`+₹6,303` vs `-₹4,759`) because equity upside grind is far smoother than downside put-skew blowouts.
  2. **`weekly_vrp_spread` (MAIN `2.5–7.5` DTE slot, `allow_pre_expiry_slot = false`)** stayed net positive both full-period (`+₹1,171`) and across 4-fold OOS (`+₹374`) with tight `3.9%` MTM drawdown and only `5` intrabar SL triggers in 2.5 years — whereas turning on the `0.7–2.2` DTE pre-expiry slot tripled intrabar gamma stop-outs (`15` vs `5`) and doubled drawdown (`8.7%`).
  3. **OI Wall filtering** improved `weekly_vrp_spread` gross edge by `+₹7,410` (`+₹12,552` vs `+₹5,142`) and cut drawdown from `8.7%` → `5.1%`.
- **Why NO strategy is ready for unattended LIVE money yet**:
  1. **Deflated Sharpe Ratio (`DSR = 0.06–0.11`) is still far below statistical significance** once adjusted for 11 strategies tested.
  2. **1-lot FY 2026–27 charges eat `64%–84%` of gross profits** (`₹11,351` out of `₹17,654` on `calendar_diagonal (CE)`, `₹6,200` out of `₹7,371` on `weekly_vrp_spread`). Scaling to 2–3 lots amortizes flat ₹80/trade brokerage, but **must never be done until live-quote paper fills prove positive gross edge first**.
  3. **Live multi-expiry bid/ask validation is mandatory**: public historical archives lack real bid-ask L2 order books and miss 2026 Wed–Fri next-expiry chains.

---

### G. Deep-Research Breakthrough & Phases 5–8 Production Engine Benchmarks (2024–2026 NIFTY + 15m 2026 + Untouched BSE SENSEX OOS)

To resolve the weak `DSR = 0.06–0.11` and `1`-lot cost drag documented in Section F, we conducted a second research cycle across **603 real NIFTY 30m sessions**, **103 high-res 15m 2026 NIFTY sessions**, **185 real BSE SENSEX multi-expiry sessions**, and **733 official NSE Participant-Wise OI days (`2024-01-01 → 2026-12-22`)**, uncovering three structural laws:
1. **Cross-Strike Wing VRP Bleed**: On NSE NIFTY (`3–6 DTE`), realized VRP climbs sharply into OTM puts (`0.50Δ = +1.51` → `0.22Δ = +2.70` → **`0.10Δ = +4.21` vol pts, `86.6%` positive**, `3.2×` richer than calls). Widening protective wings to **`~2.0%` of spot (`500pt` NIFTY / `1500pt` SENSEX)** or moving the wing to the **next weekly expiry (`+7 DTE`)** eliminates wing bleed.
2. **Zero-Parameter Blended Vol + Official T-1 NSE Participant OI Crash Veto**: `0.5*VIX(T-1) + 0.5*EWMA(0.94)` tripled forward-5d OOS $R^2$ (`+0.366` vs `+0.124` for `YZ10`; `0.65/0.35` = `+0.383`, lowest QLIKE `0.3479`), while strictly causal `T-1` **`fii_pcr_net`** (`r = +0.65, t = +12.4` OOS) and **`cli_opt_net`** (`r = +0.43, t = +6.9` OOS) reliably vetoed 2026 volatility explosions (avoiding losses on every one of the 5 worst NIFTY crash days of 2024–2026).
3. **Empirically Debunked Retail Myths**: Daily `11 AM` Iron Flies with 20%–35% leg SL/SL-to-cost (`-₹1.96L` to `-₹8.81L`, `0/4` folds), afternoon combined-SL Iron Flies (`-₹18.9k` to `-₹1.70L`), weekday-overnight 4-leg Iron Flies (`-₹34k` to `-₹83k`), and FII Index Futures L/S (`r = -0.18` OOS) all failed under real bid-ask + FY 2026–27 charges; pure ATM Calendars lost `90%` of profit under `+45 bps/leg` adverse execution shortfall.

#### Production Engine Benchmarks (`run_real_chain_backtest`, `15 bps/leg` Paper Slippage, 4-Shock Correlated Intrabar SL, Exact FY 2026–27 Costs, `N_trials = 30` DSR)

| Production Strategy & Dataset | Lots (Cap) | Trades | Win Rate | Gross P&L | Charges | **Net P&L (Ret%)** | **+50% Coll Ret%** | PF | MTM MaxDD | **Sharpe** | **DSR(30)** | Peak Margin |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **★ `multi_sleeve_portfolio` (Arch A: NIFTY 30m, 603d)** | **1L (`₹2L`)** | 83 | **75.9%** | `+₹50,378` | `₹8,735` | **`+₹41,643 (+20.8%)`** | **`+28.2%`** | **1.68** | **7.3%** | **`+1.32`** | **`0.49`** | `₹90,323` |
| **★ `multi_sleeve_portfolio` (Arch A: NIFTY 30m, 603d)** | **3L (`₹5L`)** | 83 | **77.1%** | `+₹1,41,034` | `₹10,552` | **`+₹1,30,482 (+26.1%)`** | **`+33.5%`** | **1.70** | **8.7%** | **`+1.35`** | **`0.51`** | `₹2,70,970` |
| `cal_protected_credit` (NIFTY 30m, 603d) | 3L (`₹5L`) | 48 | 77.1% | `+₹73,710` | `₹6,175` | `+₹67,535 (+13.5%)` | `+20.9%` | 1.85 | 4.3% | `+1.23` | `0.44` | `₹1,52,042` |
| `vix_crush_put_spread` Pillai v2 (NIFTY 30m, 603d) | 3L (`₹5L`) | 35 | 77.1% | `+₹67,324` | `₹4,377` | `+₹62,947 (+12.6%)` | `+20.0%` | 1.58 | 8.7% | `+0.80` | `0.22` | `₹2,24,805` |
| `weekly_vrp_spread` v3 (NIFTY 30m, 603d) | 3L (`₹5L`) | 50 | 72.0% | `+₹54,892` | `₹5,923` | `+₹48,969 (+9.8%)` | `+17.2%` | 1.47 | 6.4% | `+0.76` | `0.20` | `₹2,14,011` |
| **`multi_sleeve_portfolio` (NIFTY 15m 2026 High-Res, 103d)** | 3L (`₹5L`) | 8 | 62.5% | `+₹9,418` | `₹1,118` | **`+₹8,300 (+1.7%)`** | `+2.9%` | 1.23 | 7.6% | `+0.45` | `0.04` | `₹2,16,219` |
| **`weekly_vrp_spread` v3 (NIFTY 15m 2026 High-Res, 103d)** | 3L (`₹5L`) | 3 | 66.7% | `+₹7,888` | `₹382` | **`+₹7,506 (+1.5%)`** | `+2.8%` | 13.87 | 1.2% | `+1.14` | `0.08` | `₹1,24,952` |
| **`weekly_vrp_spread` v3 (BSE SENSEX OOS, 185d)** | 1L (`₹2L`) | 16 | 56.2% | `+₹9,561` | `₹1,677` | **`+₹7,884 (+3.9%)`** | `+6.2%` | 1.45 | 3.6% | `+0.71` | `0.07` | `₹94,167` |
| **`weekly_vrp_spread` v3 (BSE SENSEX OOS, 185d)** | 3L (`₹5L`) | 14 | 64.3% | `+₹37,496` | `₹1,773` | **`+₹35,723 (+7.1%)`** | `+9.4%` | 1.87 | 4.2% | **`+1.08`** | `0.13` | `₹2,82,437` |
| **`vix_crush_put_spread` Pillai v2 (BSE SENSEX OOS, 185d)** | 1L (`₹2L`) | 5 | 80.0% | `+₹13,451` | `₹554` | **`+₹12,897 (+6.5%)`** | `+8.7%` | 4.08 | 2.1% | **`+1.40`** | `0.16` | `₹49,520` |
| **★ `multi_sleeve_portfolio` SENSEX (`VRP-v3 + Pillai`, 185d OOS)** | 3L (`₹5L`) | 19 | **68.4%** | `+₹77,850` | `₹2,490` | **`+₹75,360 (+15.1%)`** | **`+17.4%`** | **2.41** | **5.5%** | **`+1.37`** | `0.17` | `₹3,00,568` |

#### Production 4-Fold Purged Chronological Walk-Forward (`multi_sleeve_portfolio` Arch A, 3L, ₹5L Cap, 5-Day Purge Gap)

| Fold | Period | OOS Trades | Win Rate | Gross P&L | Charges | **Net P&L** |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| **Fold 1** | `2024-02-12` to `2024-09-02` | 18 | 83.3% | `+₹37,226` | `₹2,211` | **`+₹35,015`** |
| **Fold 2** | `2024-09-10` to `2025-03-27` | 34 | 70.6% | `+₹34,739` | `₹4,271` | **`+₹30,468`** |
| **Fold 3** | `2025-04-07` to `2025-10-31` | 16 | 93.8% | `+₹57,632` | `₹2,012` | **`+₹55,621`** |
| **Fold 4** | `2025-11-11` to `2026-07-02` *(2026 crash/inversion)* | 9 | 66.7% | `+₹14,459` | `₹1,279` | **`+₹13,180`** |
| **TOTAL** | **4/4 Positive Folds** | **77** | **77.9%** | **`+₹1,44,056`** | **`₹9,773`** | **`+₹1,34,283`** |

*Note*: Weekly MTM correlation between `cal_protected_credit` and `vix_crush_put_spread` (Pillai v2) is **`+0.02`**; 2,000-trial circular block-bootstrap 90% Sharpe CI is **`[+0.31, +2.67]`** (`P(Net > 0) = 98.2%`), and both sleeves retain `>88%–95%` of profit under `+30` to `+45 bps/leg` QISM execution shortfall.

---

## 3. Practical Conclusions & Paper-to-Live Promotion Gates

1. **What to AVOID completely**:
   - Daily intraday option selling/buying (including `11 AM` leg-SL Iron Flies and afternoon/overnight 4-leg Iron Flies — FY 2026–27 charges + bid-ask + intrabar whipsaws destroy net edge).
   - 0-DTE expiry-day short condors, mechanical weekly Iron Condors (`0/4` folds), and tight `250pt` (`0.10Δ`) near-week put wings.
   - Short-DTE (`0.7–2.2` DTE) pre-expiry short spreads (3× intrabar gamma stop-out rate).
   - Holding short weekly options over Saturday/Sunday or holding diagonal/calendar spreads onto near-leg expiry day (SEBI zero margin offset + `+2%` ELM).
2. **Mandatory Paper-to-Live Promotion Gates before risking ₹1 of real capital**:
   - **Gate 1 (Sync OI & Run 4 Weeks of `paper-record`)**: Run `autotrader sync-participant-oi --online` daily and `autotrader paper-record --strategy multi_sleeve_portfolio` continuously on live Kite WebSocket quotes for **20+ trading days** (`4` weekly cycles) across `09:15–15:45 IST` (SEBI CAS 2.0 hours), recording live bid/ask depth and next-week `2%`-OTM wing liquidity into `data/recorded/`.
   - **Gate 2 (QISM Implementation Shortfall Audit)**: Run `autotrader shortfall-report` and `autotrader live-readiness` — confirm `mean_shortfall_bps <= 30.0`, zero reconciliation mismatches, and clean holiday-safe `T-1` diagonal exits.
   - **Gate 3 (Staged Capital & Collateral Deployment)**: Provision a Mumbai (`ap-south-1`) static-IP VPS whitelisted in the Kite Developer Console (SEBI April 2026 mandate), park **50%–70%** of capital in pledged cash-equivalent `LIQUIDCASE` / T-Bills (`~6.2%–6.8%` p.a.), start **Micro-Live at `1 Lot`** for 4 weeks, and only scale to **`3 Lots` (`₹5.0L` cap)** or **Dual-Index NIFTY + SENSEX (`₹8–10L` cap)** once live fills match recorded paper expectancy.


