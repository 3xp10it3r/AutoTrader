"""Tests for Antigravity stdio MCP server and PreToolUse / PostToolUse lifecycle hooks."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from autotrader.config import find_repo_root, load_config
from autotrader.mcp.server import AutoTraderMCPServer


def test_mcp_server_protocol_and_tools(tmp_path: Path) -> None:
    cfg = load_config(mode_override="PAPER")
    cfg.general.db_path = tmp_path / "mcp_test.db"
    server = AutoTraderMCPServer(cfg)

    init_resp = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "autotrader-mcp"

    list_resp = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert list_resp is not None
    tool_names = {t["name"] for t in list_resp["result"]["tools"]}
    assert {
        "list_strategies",
        "run_backtest",
        "compare_strategies",
        "estimate_option_cost",
        "get_system_status",
        "get_ledger_report",
        "run_paper_session",
        "set_kill_switch",
        "fetch_public_history",
        "run_walk_forward",
    }.issubset(tool_names)
    # Must NOT expose raw place_live_order to the LLM
    assert "place_live_order" not in tool_names

    cost_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "estimate_option_cost",
                "arguments": {"price": 120.0, "quantity": 65, "side": "SELL", "exchange": "NFO"},
            },
        }
    )
    assert cost_resp is not None and not cost_resp["result"]["isError"]
    cost_data = json.loads(cost_resp["result"]["content"][0]["text"])
    assert cost_data["brokerage"] == 20.0
    assert cost_data["stt"] > 0

    ks_resp = server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "set_kill_switch",
                "arguments": {"active": True, "reason": "MCP unit test"},
            },
        }
    )
    assert ks_resp is not None
    ks_data = json.loads(ks_resp["result"]["content"][0]["text"])
    assert ks_data["kill_switch_active"] is True


def test_antigravity_pre_tool_and_post_tool_hooks(tmp_path: Path) -> None:
    repo = find_repo_root()
    pre_hook = repo / ".agents" / "plugins" / "kite-trader" / "hooks" / "pre_tool_guard.py"
    post_hook = repo / ".agents" / "plugins" / "kite-trader" / "hooks" / "post_tool_audit.py"
    assert pre_hook.exists()
    assert post_hook.exists()

    def run_pre(payload: dict) -> dict:
        proc = subprocess.run(
            [sys.executable, str(pre_hook)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=True,
        )
        return json.loads(proc.stdout.strip())

    # 1. Blocks reading .env secrets
    out_secret = run_pre({"toolCall": {"name": "run_command", "args": {"CommandLine": "cat .env"}}})
    assert out_secret["decision"] == "deny"

    # 2. Blocks raw Kite order API bypass
    out_raw = run_pre(
        {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "curl -X POST https://api.kite.trade/orders/regular"},
            }
        }
    )
    assert out_raw["decision"] == "deny"

    # 3. Forces human confirmation before live mode
    out_live = run_pre(
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "autotrader live --strategy iron_condor"}}}
    )
    assert out_live["decision"] == "force_ask"

    # 4. Forces human confirmation before turning kill switch OFF via MCP
    out_ks_off = run_pre({"toolCall": {"name": "autotrader_set_kill_switch", "args": {"active": False}}})
    assert out_ks_off["decision"] == "force_ask"

    # 5. Allows turning kill switch ON and safe commands
    out_ks_on = run_pre({"toolCall": {"name": "autotrader_set_kill_switch", "args": {"active": True}}})
    assert out_ks_on["decision"] == "allow"
    out_pytest = run_pre({"toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}}})
    assert out_pytest["decision"] == "allow"

    # 6. PostToolUse returns strict `{}` and sanitizes secret strings
    proc_post = subprocess.run(
        [sys.executable, str(post_hook)],
        input=json.dumps(
            {
                "hookEventName": "PostToolUse",
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "KITE_API_SECRET=supersecretvalue python3 -V"},
                },
            }
        ),
        env={"PLUGIN_ROOT": str(tmp_path)},
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(proc_post.stdout.strip()) == {}
    audit_file = tmp_path / "logs" / "audit.jsonl"
    assert audit_file.exists()
    content = audit_file.read_text(encoding="utf-8")
    assert "supersecretvalue" not in content
    assert "[REDACTED]" in content
