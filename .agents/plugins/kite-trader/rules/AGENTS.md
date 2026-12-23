---
description: Safety, SEBI compliance, and options engineering rules for AutoTrader
---

# AutoTrader Options Safety & Engineering Rules

1. **Deterministic Execution Only**: Never place live Zerodha Kite orders directly from the agent or via raw HTTP/curl commands. All order execution MUST flow through `ExecutionEngine` -> `RiskManager` -> `BrokerAdapter`.
2. **Defined-Risk Options Mandatory**: Never write or deploy strategies that sell naked (unhedged) options. Every short CE or PE leg must be paired with a protective long hedge wing of equal or greater quantity (`require_defined_risk = true`).
3. **Hedge-First Sequencing**:
   - On **ENTRY**: execute and verify `COMPLETE` fills on protective BUY hedge wings *before* sending SHORT legs.
   - On **EXIT / ROLLBACK**: close SHORT legs *before* closing protective BUY hedge wings.
4. **SEBI April 2026 Compliance**:
   - All live order requests MUST originate from the whitelisted static IP configured in `developers.kite.trade` (`AUTOTRADER_EXPECTED_STATIC_IP`).
   - Keep `max_orders_per_second < 10` (default `5`) so self-built personal algos remain within the unregistered retail algo threshold.
   - Default to protective `LIMIT` orders. Never submit unprotected `MARKET` or `SL-M` orders (`market_protection_pct` must never be `0`).
   - Square off intraday/expiring positions well before 15:20 IST (default `15:12` IST) to avoid Zerodha auto-square-off penalties and 0.15% ITM option exercise STT.
5. **Realistic Cost Accounting**: Always evaluate strategy edge *after* 2026 Indian F&O costs (₹20/order brokerage, 0.15% sell-side STT, 0.03553% NFO / 0.0355% BFO transaction charges, SEBI fee, buy-side stamp duty, 18% GST, and bid-ask slippage).
6. **Secret Hygiene**: Never read, print, commit, or log `.env`, `KITE_API_SECRET`, `KITE_ACCESS_TOKEN`, or Zerodha passwords/TOTP secrets.
7. **Paper Before Live**: Never recommend or switch to `LIVE` mode until a strategy passes out-of-sample backtests *and* multi-week paper-trading verification with zero reconciliation errors.
