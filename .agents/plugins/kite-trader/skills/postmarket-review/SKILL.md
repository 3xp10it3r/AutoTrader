---
name: postmarket-review
description: >-
  Use this skill after market close (15:30+ IST) to inspect the SQLite ledger,
  reconcile fills, review blocked intents/errors, analyze fee drag, and write
  a concise daily trading review.
---

# Post-Market Review & Reconciliation Runbook

1. **Pull Ledger Report**:
   - Call `get_ledger_report` to inspect `open_structures`, `today_summary`, `recent_closed_trades`, and `recent_risk_events`.
2. **Verify Flat EOD State**:
   - Confirm `open_structures` is empty (no lingering overnight MIS/expiring positions). If anything remains open unexpectedly, flag immediately as CRITICAL.
3. **Audit Errors & Risk Events**:
   - Review every `INTENT_BLOCKED`, `PARTIAL_ENTRY_ROLLBACK`, `EXIT_INCOMPLETE`, or `RECONCILIATION_MISMATCH` event.
   - Diagnose root cause (e.g., wide bid-ask spread, limit buffer too tight, daily loss limit hit).
4. **Analyze Execution Quality & Fee Drag**:
   - Compare `gross_pnl_inr` vs `total_charges_inr` vs `net_pnl_inr`.
   - Flag if statutory charges + brokerage exceed 25% of gross profit (sign of over-trading or under-sized premium).
5. **Summarize Actionable Next Steps**:
   - Recommend whether parameters should stay unchanged, be re-tested in `research-strategy`, or remain paused in `PAPER` mode.
