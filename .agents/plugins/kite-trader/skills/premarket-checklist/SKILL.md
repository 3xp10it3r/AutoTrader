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
   - Confirm `mode` (`PAPER` vs `LIVE`), `kill_switch_active`, `open_structures_count == 0`, and check `live_interlock_errors`.
2. **Daily Kite Session Authentication (LIVE mode)**:
   - Remember Kite access tokens expire around **06:00 AM IST** daily.
   - Run `PYTHONPATH=src python3 -m autotrader.cli auth-url` to generate the Zerodha OAuth login link.
   - Have the user log in on Kite with 2FA/TOTP and run `auth-exchange --request-token <TOKEN>` locally to update `KITE_ACCESS_TOKEN` in `.env` (never print or paste secrets into chat!).
3. **SEBI Static IP Verification (LIVE mode)**:
   - Confirm the host running `autotrader live` has public egress IP matching `AUTOTRADER_EXPECTED_STATIC_IP` registered under `developers.kite.trade` → *Profile → IP Whitelist*.
4. **Expiry & Event Awareness**:
   - Verify today's expiry schedule (NIFTY weekly Tuesday / SENSEX weekly Thursday, shifted to prior day on holidays).
   - Check for major macro events (RBI policy, Union Budget, India VIX spike > 25) and recommend keeping `kill_switch` ON or switching to `PAPER` on extreme event days.
5. **Run Test Suite Before Any Code Change Goes Live**:
   - Run `pytest -q` and confirm 100% pass before starting the daemon.
