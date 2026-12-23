#!/usr/bin/env python3
"""Antigravity PostToolUse audit logger writing sanitized JSONL events."""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SECRET_REDACT_RE = re.compile(
    r"(KITE_(?:API_KEY|API_SECRET|ACCESS_TOKEN)\s*=\s*)([^\s\"']+)",
    re.IGNORECASE,
)


def _sanitize(text: str) -> str:
    return SECRET_REDACT_RE.sub(r"\1[REDACTED]", text)


def _audit_log_path() -> Path:
    plugin_root = Path(os.environ.get("PLUGIN_ROOT", ".")).resolve()
    repo_root = plugin_root.parents[2] if plugin_root.name == "kite-trader" else plugin_root
    return repo_root / "logs" / "audit.jsonl"


def main() -> int:
    try:
        raw = sys.stdin.read().strip()
        payload: dict[str, Any] = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        payload = {}

    tool_call = payload.get("toolCall") or {}
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": payload.get("hookEventName", "PostToolUse"),
        "tool": str(tool_call.get("name", "")),
        "error": str(payload.get("error", "")),
        "summary": _sanitize(json.dumps(tool_call.get("args") or {}, default=str))[:500],
    }

    try:
        log_path = _audit_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except OSError:
        pass

    # Strict protojson PostToolUse contract: return empty object to leave tool output untouched.
    sys.stdout.write("{}\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
