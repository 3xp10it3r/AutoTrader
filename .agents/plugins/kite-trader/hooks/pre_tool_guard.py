#!/usr/bin/env python3
"""Antigravity PreToolUse safety hook for AutoTrader.

Enforces three hard rules:
1. DENY shell commands attempting to dump Kite credentials/secrets (.env, KITE_API_SECRET, etc.)
   or bypass the deterministic engine by calling api.kite.trade/orders directly.
2. FORCE_ASK explicit human approval before launching `autotrader live`.
3. FORCE_ASK explicit human approval before turning the kill switch OFF (`active: false`).
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

DENY_CMD_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\b(cat|head|tail|less|more|sed|awk|grep|printenv|env)\b[^\n]*(\.env\b|KITE_API_SECRET|KITE_ACCESS_TOKEN)", re.IGNORECASE),
        "Blocked: never print Kite secrets or .env contents to agent output.",
    ),
    (
        re.compile(r"echo\s+[^\n]*\$(KITE_API_SECRET|KITE_ACCESS_TOKEN|KITE_API_KEY)", re.IGNORECASE),
        "Blocked: never echo Kite API credentials.",
    ),
    (
        re.compile(r"api\.kite\.trade/orders", re.IGNORECASE),
        "Blocked: never call Kite order endpoints directly from the shell; use the RiskManager-guarded AutoTrader engine.",
    ),
    (
        re.compile(r"AUTOTRADER_LIVE_CONFIRM\s*=", re.IGNORECASE),
        "Blocked: agent cannot inject AUTOTRADER_LIVE_CONFIRM inline; user must set it explicitly in their own environment.",
    ),
]

FORCE_ASK_CMD_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\bautotrader\b[^\n]*\blive\b", re.IGNORECASE),
        "Starting LIVE Zerodha Kite options trading requires explicit human confirmation.",
    ),
    (
        re.compile(r"\bautotrader\b[^\n]*\bkill-switch\b[^\n]*--off\b", re.IGNORECASE),
        "Disabling the emergency kill switch requires explicit human confirmation.",
    ),
]


def evaluate_hook_payload(payload: dict[str, Any]) -> dict[str, str]:
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name", ""))
    args = tool_call.get("args") or {}

    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        for pattern, reason in DENY_CMD_PATTERNS:
            if pattern.search(cmd):
                return {"decision": "deny", "reason": reason}
        for pattern, reason in FORCE_ASK_CMD_PATTERNS:
            if pattern.search(cmd):
                return {"decision": "force_ask", "reason": reason}

    if "set_kill_switch" in tool_name:
        if args.get("active") is False:
            return {
                "decision": "force_ask",
                "reason": "Disabling the persistent kill switch via MCP requires explicit human confirmation.",
            }

    return {"decision": "allow"}


def main() -> int:
    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        payload = {}

    result = evaluate_hook_payload(payload)
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
