#!/usr/bin/env python3
"""Codex PreToolUse hook guard for the dual-model Orchestrator.

Blocks mutating tool calls and mutating shell commands while a managed
orchestrator session is in PLAN or PLAN_REVIEW phase. Fails open on
unmanaged sessions, EXECUTE phase, or router unavailability.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from orchestrator_router import load_config, tool_invocation_is_mutating

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "router_config.json"

DENY_MESSAGE = (
    "[Plan Mode] Editing tools and mutating commands are refused while plan mode is on. "
    "Finish read-only investigation and call mcp__orchestrator__exit_plan_mode(plan=...) "
    "to hand off to the execution model."
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Codex Orchestrator PreToolUse Guard")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    args, _ = parser.parse_known_args()

    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    if not isinstance(payload, dict):
        return 0

    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return 0

    try:
        cfg = load_config(Path(args.config))
        port = int(cfg["port"])
    except Exception:
        return 0

    url = f"http://127.0.0.1:{port}/hook/phase?session_id={urllib.parse.quote(session_id.strip())}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=0.4) as resp:
            if resp.status != 200:
                return 0
            state = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return 0

    if not isinstance(state, dict) or not state.get("managed"):
        return 0
    if state.get("phase") not in ("PLAN", "PLAN_REVIEW"):
        return 0

    tool_name = str(payload.get("tool_name") or "")
    norm = tool_name.lower().split(".")[-1]
    if norm in ("exit_plan_mode", "mcp__orchestrator__exit_plan_mode"):
        return 0

    tool_input = payload.get("tool_input")
    if tool_invocation_is_mutating(tool_name, tool_input):
        deny_payload = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": DENY_MESSAGE,
            }
        }
        print(json.dumps(deny_payload, ensure_ascii=False))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
