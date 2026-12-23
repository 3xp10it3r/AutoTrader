---
name: premarket-checklist
description: >-
  Use this skill before market open (08:30–09:10 IST) to verify Kite OAuth
  authentication, SEBI static IP compliance, instruments refresh, expiry calendar,
  and kill-switch readiness.
---

# Pre-Market Operations Checklist (08:30–09:10 IST)

Run this checklist every morning before starting automated trading:

1. **System & Interlock Check**:
   - Call `get_system_status` (or `PYTHONPATH=src python3 -m autotrader.cli status`).
   - Confirm `mode` (`PAPER` vs `LIVE`), `kill_switch_active`, `open_structures_count`, and check `live_interlock_errors`.
2. **Daily Kite Session Authentication (LIVE & Live Paper Recorder)**:
   - Remember Kite access tokens expire around **06:00 AM IST** daily.
   - Run `PYTHONPATH=src python3 -m autotrader.cli auth-url` to generate the Zerodha OAuth login link.
   - Have the user log in on Kite with 2FA/TOTP and run `auth-exchange --request-token <TOKEN>` locally to update `KITE_ACCESS_TOKEN` in `.env` (never print or paste secrets into chat!).
3. **SEBI April 2026 Static IP & Rate-Limit Verification (LIVE mode)**:
   - Confirm the host running `autotrader live` has public egress IP matching `AUTOTRADER_EXPECTED_STATIC_IP` registered under `developers.kite.trade` → *Profile → IP Whitelist*.
   - Confirm `max_orders_per_second <= 5` (strictly below the 10 OPS retail threshold) and `market_protection_pct = -1` (non-zero SEBI market protection).
4. **Warmup, Margin & Expiry / Event Awareness**:
   - Verify today's expiry schedule (NIFTY weekly Tuesday / SENSEX weekly Thursday, shifted to prior day on holidays).
   - For any open `calendar_diagonal` spread, ensure it exits by **`T-1` 14:45 IST** (zero expiry-day SEBI margin offset + `+2%` expiry ELM).
   - Verify available SPAN + collateral margin via Zerodha Kite and check `NSE:INDIA VIX` + macro event calendar (RBI MPC, Union Budget, Election dates; ex-ante blackout buffer active by default).
   - Confirm daemon startup logs show **60-day OHLC+VIX warmup** succeeded and broker-side **resting disaster `SL-L` orders** are tracked for any open short options.
5. **Run Test Suite Before Any Code Change Goes Live**:
   - Run `PYTHONPATH=src pytest -q` and confirm 100% pass before starting `paper-record` or `live`.

