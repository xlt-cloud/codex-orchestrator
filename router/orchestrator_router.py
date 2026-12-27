#!/usr/bin/env python3
"""Local Responses API router that exposes an `orchestrator` model in Codex.

Features:
- Pure Python 3 standard library (no external dependencies).
- Reuses Codex's own ChatGPT Plus / OpenAI auth headers (never reads auth.json).
- Injects a virtual `Orchestrator (编排器)` model into GET /models and fallback catalog.
- Dynamically routes `orchestrator` turns between a strong Planner model and a fast
  Executor model based on conversation phase, mutating tool calls, checkpoints, and errors.
- Strips foreign `reasoning` (`encrypted_content`) items across model switches and
  auto-retries once if upstream returns a 400 reasoning/encrypted_content error.
- Passes all non-orchestrator models through untouched byte-for-byte.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import copy
import datetime
import gzip
import hashlib
import http.client
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zlib
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "router_config.json"
MODEL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
EXPERIMENT_SLUG_PREFIX = "codex_experiment:"
DYNAMIC_PAIR_RE = re.compile(r"^(?:codex_experiment:)?orchestrator-pair--([a-z0-9][a-z0-9._-]*)--([a-z0-9][a-z0-9._-]*)$")
DYNAMIC_THINK_RE = re.compile(r"^(?:codex_experiment:)?orchestrator-think--([a-z0-9][a-z0-9._-]*)$")
DYNAMIC_EXEC_RE = re.compile(r"^(?:codex_experiment:)?orchestrator-exec--([a-z0-9][a-z0-9._-]*)$")
PICKER_GROUP_MODES = ("experiments", "main")

try:
    from dashboard_ui import render_dashboard_html
except ImportError:  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from dashboard_ui import render_dashboard_html

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}

TOOL_OUTPUT_TYPES = {
    "function_call_output",
    "custom_tool_call_output",
    "local_shell_call_output",
    "computer_call_output",
}

TOOL_CALL_TYPES = {
    "function_call",
    "custom_tool_call",
    "local_shell_call",
    "computer_call",
}

MUTATING_NAMES = {
    "apply_patch", "write", "write_file", "edit", "edit_file", "delete", "delete_file",
    "remove", "remove_file", "create_file", "replace", "replace_file", "patch", "patch_file",
}
MUTATING_SHELL_RE = re.compile(
    r"(?:^|[;&|(\s])(?:sed\s+(?:-\w*i\w*|--in-place)\b|"
    r"perl\s+(?:-\w*i\w*)\b|"
    r"(?:rm|mv|cp|mkdir|touch|chmod|chown|tee|install|ln|dd|truncate|patch|rsync|wget|shred|unlink)\b|"
    r"curl\b[^|;&\n]*(?:\s-[oO]\b|\s--output\b)|"
    r"git\s+(?:-C\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s+)*(?:commit|checkout|switch|merge|rebase|reset|apply|am|push|add|stash|clean|rm|mv|restore|cherry-pick|revert|tag|branch\s+-[dDmM])\b|"
    r"(?:npm|pnpm|pip)\s+install\b|(?:yarn|uv)\s+add\b|"
    r"python(?:3)?\s+-c\s+[\s\S]*(?:\.write_text|\.write_bytes|open\([^)]*['\"][wax+]|os\.(?:remove|unlink|rename|replace|makedirs|mkdir|rmdir)|shutil\.(?:rmtree|move|copy))|"
    r"node\s+-e\s+[\s\S]*(?:writeFile|appendFile|rmSync|unlink|rename|mkdir))",
    re.I,
)
READ_ONLY_SHELL_CMD_RE = re.compile(
    r"^(?:"
    r"cat|head|tail|less|more|sed\s+-n|rg|grep|egrep|fgrep|ls|ll|find|fd|pwd|wc|stat|file|which|type|echo|printf|nl|"
    r"awk|"
    r"git\s+(?:-C\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s+)*(?:status|diff|log|show|rev-parse|branch(?!\s+-[dDmM]\b))"
    r")(?:\s|$)",
    re.I,
)
REDIRECT_RE = re.compile(r"(?<![>\-=])>>?(?![>=&])\s*([^\s&>]+)")
EXIT_CODE_RE = re.compile(
    r"^(?:(?:process )?exit code:|(?:process )?exited with code\b)[ \t]*(-?\d+)\b", re.I | re.M
)
ERROR_OUTPUT_RE = re.compile(
    r"^(?:Traceback \(most recent call last\):|FAILED(?:\b|:)|"
    r"(?:validation|verification|test|command|script) failed\b)", re.I | re.M
)
HANDOFF_MARKERS = {"[EXIT_PLAN_MODE]", "[HANDOFF_TO_EXECUTOR]", "[PLAN_REVIEW]"}
MARKDOWN_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")

VALID_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
EFFORT_ORDER = list(VALID_EFFORTS)
ALLOWED_REVIEW_REASONS = (
    "needs_decision",
    "replan_triggered",
    "blocked",
    "checkpoint",
    "ready_for_review",
)
EXIT_PLAN_TOOL_NAMES = {"exit_plan_mode", "mcp__orchestrator__exit_plan_mode"}
REVIEW_TOOL_NAMES = {"request_plan_review", "mcp__orchestrator__request_plan_review"}
HANDOFF_EXIT_SENTINEL_RE = re.compile(r"\[ORCHESTRATOR_HANDOFF:EXIT_PLAN_MODE id=([0-9a-f]{16})\]")
HANDOFF_REVIEW_SENTINEL_RE = re.compile(
    r"\[ORCHESTRATOR_HANDOFF:PLAN_REVIEW id=([0-9a-f]{16}) reason=([a-z_]+)\]"
)
JS_STRING_OR_COMMENT_RE = re.compile(
    r'"(?:\\[\s\S]|[^"\\])*"|\'(?:\\[\s\S]|[^\'\\])*\'|`(?:\\[\s\S]|[^`\\])*`|//[^\n]*|/\*[\s\S]*?\*/'
)
MCP_TOOLS = [
    {
        "name": "exit_plan_mode",
        "description": (
            "Exit read-only plan mode and hand the approved plan to the execution model on the "
            "immediate next turn. Call this as the final action of a PLAN or PLAN_REVIEW turn when "
            "ready for implementation; never combine it with file edits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "plan": {
                    "type": "string",
                    "description": (
                        "Complete, self-contained implementation plan: goal, verified files/symbols, "
                        "ordered steps, exact verification commands & pass criteria, pitfalls, and Re-plan if."
                    ),
                }
            },
            "required": ["plan"],
            "additionalProperties": False,
        },
    },
    {
        "name": "request_plan_review",
        "description": (
            "Stop execution and hand back to the stronger planning model for a read-only PLAN_REVIEW "
            "turn. Call this when hitting a Re-plan if condition, an unaddressed design choice, a "
            "blocker, 2x verification failure, or when ready for final planner review."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "enum": list(ALLOWED_REVIEW_REASONS),
                    "description": "Why execution is handing back to the planning model.",
                },
                "report": {
                    "type": "string",
                    "description": (
                        "Concise status report: what is done, modified files, exact verification "
                        "commands/exit codes/results, what remains, and what needs decision."
                    ),
                },
            },
            "required": ["reason", "report"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_orchestrator_status",
        "description": (
            "Inspect current Orchestrator (编排器) global/session models, reasoning efforts, "
            "cache mode, available catalog models, and live prompt cache hit rate stats."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "configure_orchestrator",
        "description": (
            "Freely configure the Orchestrator Thinking (planner) model, Execution model, reasoning "
            "efforts, review_interval, or cache_mode immediately without restarting Codex."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "planner_model": {"type": "string", "description": "Model slug for PLAN and PLAN_REVIEW."},
                "planner_effort": {
                    "type": "string",
                    "description": "Reasoning effort for planner ('follow_client' or specific effort like 'high', 'xhigh', 'ultra').",
                },
                "executor_model": {"type": "string", "description": "Model slug for EXECUTE."},
                "executor_effort": {"type": "string", "description": "Reasoning effort for executor (e.g. 'low', 'medium', 'high')."},
                "review_interval": {"type": "integer", "description": "Execution turns before scheduled PLAN_REVIEW (0 disables)."},
                "cache_mode": {"type": "string", "enum": ["strict_prefix", "gate_tools"]},
                "scope": {"type": "string", "enum": ["global", "session"]},
                "session_id": {"type": "string", "description": "Optional session hash/id when scope='session'."},
                "picker_menu": {
                    "type": "object",
                    "description": "Configure in-Codex model picker options (single-side switches and pair matrix).",
                    "properties": {
                        "enabled": {"type": "boolean"},
                        "group_mode": {"type": "string", "enum": ["experiments", "main"]},
                        "include_planner_switches": {"type": "boolean"},
                        "include_executor_switches": {"type": "boolean"},
                        "include_single_side_switches": {"type": "boolean"},
                        "include_pair_matrix": {"type": "boolean"},
                        "persist_single_side_selection": {"type": "boolean"},
                        "planner_candidates": {"type": "array", "items": {"type": "string"}},
                        "executor_candidates": {"type": "array", "items": {"type": "string"}},
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
    },
]

UNIFIED_ORCHESTRATOR_INSTRUCTIONS = """
<plan_execute_protocol>
You are running under Local Orchestrator (编排器), a two-phase dual-model orchestrator in this thread.
- Every new user request starts in read-only PLAN mode on the planning model. Editing tools and mutating shell commands are refused while plan mode is on.
- Match response depth to the request:
  * Pure questions, code explanations, and read-only reviews: answer directly and stop without calling exit_plan_mode.
  * Already-settled small follow-ups: briefly state the action and verification, then call exit_plan_mode immediately.
  * Complex tasks: explore read-only, then write one clear plan (goal, verified files & symbols, ordered steps, exact verification commands & pass criteria, pitfalls, Re-plan if:) and hand off for serial execution in this same thread. If the user asked to approve the plan first, present the plan and stop without calling exit_plan_mode.
- Handoff tools (check tool list / ALL_TOOLS for mcp__orchestrator__*):
  * From PLAN or PLAN_REVIEW to EXECUTE: call mcp__orchestrator__exit_plan_mode(plan="...") (in JS exec: text(await tools.mcp__orchestrator__exit_plan_mode({ plan: "..." }))). End the step without edits; the execution model runs on the next turn.
  * During EXECUTE, carry out the plan step by step and verify; immediately stop editing and call mcp__orchestrator__request_plan_review(reason="...", report="...") (in JS exec: text(await tools.mcp__orchestrator__request_plan_review({ reason: "...", report: "..." }))) on friction: hitting a Re-plan if condition, 2x verification failure, unexpected interface behavior, unsettled design decision, or blocker.
  * Only if mcp__orchestrator tools are unavailable, fall back to a standalone commentary line [EXIT_PLAN_MODE] or [PLAN_REVIEW] followed by one read-only tool call.
- A PLAN_REVIEW turn (signaled by [plan review]) is read-only on the planning model: compare execution results against the plan and any mid-turn user message, do not edit files yourself, and either call exit_plan_mode with only remaining/revised steps or report completion and stop.
- Prefer same-thread exit_plan_mode handoff over spawning an executor subagent for routine serial work; read-only researcher subagents are fine for heavy reading.
</plan_execute_protocol>""".strip()


def load_config(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def parse_proxy_url(proxy_url: str) -> tuple[str, int] | None:
    if not proxy_url:
        return None
    if "://" not in proxy_url:
        proxy_url = f"http://{proxy_url}"
    parsed = urllib.parse.urlparse(proxy_url)
    if not parsed.hostname:
        return None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return parsed.hostname, port


def detect_upstream_proxy(
    upstream_url: str, configured_proxy: str = "auto"
) -> tuple[str, int] | None:
    parsed_upstream = urllib.parse.urlparse(upstream_url)
    host = (parsed_upstream.hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        return None

    mode = (configured_proxy or "auto").strip()
    if mode.lower() in {"none", "off", "direct", ""}:
        return None
    if mode.lower() != "auto":
        return parse_proxy_url(mode)

    for env_key in (
        "ORCHESTRATOR_UPSTREAM_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            return parse_proxy_url(val)

    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["scutil", "--proxy"], text=True, stderr=subprocess.DEVNULL, timeout=2
            )
            kv: dict[str, str] = {}
            for line in out.splitlines():
                m = re.match(r"^\s*([A-Za-z0-9_]+)\s*:\s*(.+?)\s*$", line)
                if m:
                    kv[m.group(1)] = m.group(2)
            if kv.get("HTTPSEnable") == "1" and kv.get("HTTPSProxy") and kv.get("HTTPSPort"):
                return kv["HTTPSProxy"], int(kv["HTTPSPort"])
            if kv.get("HTTPEnable") == "1" and kv.get("HTTPProxy") and kv.get("HTTPPort"):
                return kv["HTTPProxy"], int(kv["HTTPPort"])
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            raise RuntimeError("proxy detection failed") from exc
    return None


def model_pairs(cfg: dict[str, Any]) -> dict[str, tuple[str, str]]:
    return {
        cfg["virtual_model_slug"]: (cfg["planner_model"], cfg["executor_model"]),
        **{slug: tuple(pair) for slug, pair in cfg.get("model_pairs", {}).items()
           if slug != cfg["virtual_model_slug"]},
    }


def normalize_picker_menu(cfg: dict[str, Any]) -> dict[str, Any]:
    raw = cfg.get("picker_menu")
    if not isinstance(raw, dict):
        return {
            "enabled": False,
            "group_mode": "experiments",
            "include_planner_switches": True,
            "include_executor_switches": False,
            "include_pair_matrix": False,
            "persist_single_side_selection": True,
            "planner_candidates": [],
            "executor_candidates": [],
        }
    gm = raw.get("group_mode", "experiments")
    if gm not in PICKER_GROUP_MODES:
        gm = "experiments"
    legacy_single = raw.get("include_single_side_switches")
    include_planner = bool(
        raw.get("include_planner_switches", legacy_single if legacy_single is not None else True)
    )
    include_executor = bool(
        raw.get("include_executor_switches", legacy_single if legacy_single is not None else False)
    )
    return {
        "enabled": bool(raw.get("enabled", True)),
        "group_mode": gm,
        "include_planner_switches": include_planner,
        "include_executor_switches": include_executor,
        "include_pair_matrix": bool(raw.get("include_pair_matrix", False)),
        "persist_single_side_selection": bool(raw.get("persist_single_side_selection", True)),
        "planner_candidates": [
            s for s in (raw.get("planner_candidates") or []) if isinstance(s, str) and MODEL_SLUG_RE.fullmatch(s)
        ],
        "executor_candidates": [
            s for s in (raw.get("executor_candidates") or []) if isinstance(s, str) and MODEL_SLUG_RE.fullmatch(s)
        ],
    }


def parse_dynamic_virtual_model(slug: str) -> tuple[str, str | None, str | None] | None:
    if not isinstance(slug, str):
        return None
    m = DYNAMIC_PAIR_RE.fullmatch(slug)
    if m:
        return "pair", m.group(1), m.group(2)
    m = DYNAMIC_THINK_RE.fullmatch(slug)
    if m:
        return "think", m.group(1), None
    m = DYNAMIC_EXEC_RE.fullmatch(slug)
    if m:
        return "exec", None, m.group(1)
    return None


def is_virtual_orchestrator_slug(slug: Any, cfg: dict[str, Any]) -> bool:
    if not isinstance(slug, str):
        return False
    return (
        slug == cfg.get("virtual_model_slug")
        or slug in cfg.get("model_pairs", {})
        or parse_dynamic_virtual_model(slug) is not None
        or slug.startswith("codex_experiment:orchestrator-")
    )


def resolve_virtual_model_pair(
    slug: Any,
    cfg: dict[str, Any],
    pairs_map: dict[str, tuple[str, str]] | None = None,
) -> tuple[str, str, str] | None:
    if not isinstance(slug, str):
        return None
    pairs = pairs_map if pairs_map is not None else model_pairs(cfg)
    default_slug = cfg.get("virtual_model_slug", "orchestrator")
    if slug == default_slug:
        p, e = pairs.get(default_slug, (cfg["planner_model"], cfg["executor_model"]))
        return p, e, "default"
    if slug in pairs:
        return pairs[slug][0], pairs[slug][1], "static_pair"
    parsed = parse_dynamic_virtual_model(slug)
    if parsed is None:
        return None
    kind, p_slug, e_slug = parsed
    if p_slug and is_virtual_orchestrator_slug(p_slug, cfg):
        return None
    if e_slug and is_virtual_orchestrator_slug(e_slug, cfg):
        return None
    if kind == "pair" and p_slug and e_slug:
        return p_slug, e_slug, "dynamic_pair"
    if kind == "think" and p_slug:
        return p_slug, cfg["executor_model"], "dynamic_think"
    if kind == "exec" and e_slug:
        return cfg["planner_model"], e_slug, "dynamic_exec"
    return None


def _short_model_name(m: dict[str, Any]) -> str:
    return (m.get("display_name") or m["slug"]).removeprefix("GPT-")


def _build_variant_entry(
    slug: str,
    display_name: str,
    description: str,
    planning: dict[str, Any],
    executing: dict[str, Any],
    cfg: dict[str, Any],
) -> dict[str, Any]:
    variant = {
        **copy.deepcopy(planning),
        "slug": slug,
        "display_name": display_name,
        "description": description,
        "priority": 0,
        "visibility": "list",
        "default_reasoning_level": cfg.get("planner_default_reasoning_effort", "high"),
        "upgrade": None,
        "availability_nux": None,
    }
    if "input_modalities" in variant:
        variant["input_modalities"] = [
            mode for mode in variant["input_modalities"]
            if mode != "audio" and mode in executing.get("input_modalities", ("text", "image"))
        ]
    for field_name in ("context_window", "max_context_window"):
        if type(planning.get(field_name)) is int and type(executing.get(field_name)) is int:
            variant[field_name] = min(planning[field_name], executing[field_name])
    return variant


def inject_virtual_model(models_list: list[dict[str, Any]], cfg: dict[str, Any]) -> dict[str, Any]:
    slug = cfg["virtual_model_slug"]
    planner_slug = cfg["planner_model"]
    pairs = model_pairs(cfg)
    filtered = [
        copy.deepcopy(m)
        for m in models_list
        if isinstance(m, dict)
        and isinstance(m.get("slug"), str)
        and not is_virtual_orchestrator_slug(m["slug"], cfg)
    ]
    by_slug = {m["slug"]: m for m in filtered}

    template: dict[str, Any] | None = None
    for m in filtered:
        if m.get("slug") == planner_slug:
            template = copy.deepcopy(m)
            break
    if template is None and filtered:
        template = copy.deepcopy(filtered[0])
    if template is None:
        template = {
            "slug": slug,
            "supported_reasoning_levels": [
                {"effort": "low", "description": "Fast responses"},
                {"effort": "medium", "description": "Balanced"},
                {"effort": "high", "description": "Deep reasoning"},
            ],
            "shell_type": "unified_exec",
            "input_modalities": ["text", "image"],
            "context_window": 272000,
            "supported_in_api": True,
        }

    template["slug"] = slug
    template["display_name"] = cfg["virtual_model_display_name"]
    template["description"] = cfg["virtual_model_description"]
    template["priority"] = 0
    template["visibility"] = "list"
    template["default_reasoning_level"] = cfg.get("planner_default_reasoning_effort", "high")
    template["upgrade"] = None
    template["availability_nux"] = None
    variants = []
    for alias, (planner, executor) in pairs.items():
        if alias == slug or planner not in by_slug or executor not in by_slug:
            continue
        planning, executing = by_slug[planner], by_slug[executor]
        if any(m.get("visibility") == "hide" or m.get("supported_in_api") is False
               for m in (planning, executing)):
            continue
        plan_name, exec_name = (m.get("display_name") or m["slug"] for m in (planning, executing))
        desc = f"{plan_name} 负责规划和复审，{exec_name} 负责执行。"
        if executor == "gpt-6-luna":
            desc += " Luna 适合范围明确、易验证的轻量执行。"
        variants.append(
            _build_variant_entry(
                alias,
                f"编排器 · {_short_model_name(planning)} → {_short_model_name(executing)}",
                desc,
                planning,
                executing,
                cfg,
            )
        )

    picker_entries: list[dict[str, Any]] = []
    pm = normalize_picker_menu(cfg)
    if pm["enabled"]:
        visible_real = [
            m for m in filtered
            if m.get("visibility") != "hide" and m.get("supported_in_api") is not False
        ]
        visible_by_slug = {m["slug"]: m for m in visible_real}

        def resolve_candidates(configured: list[str]) -> list[str]:
            if not configured:
                return [m["slug"] for m in visible_real]
            out_c: list[str] = []
            for item in configured:
                if item in visible_by_slug and item not in out_c:
                    out_c.append(item)
            return out_c

        planner_list = resolve_candidates(pm["planner_candidates"])
        executor_list = resolve_candidates(pm["executor_candidates"])
        prefix = EXPERIMENT_SLUG_PREFIX if pm["group_mode"] == "experiments" else ""
        cur_p_obj = visible_by_slug.get(cfg["planner_model"])
        cur_e_obj = visible_by_slug.get(cfg["executor_model"])

        exec_eff = cfg.get("executor_reasoning_effort", "medium")
        if pm["include_planner_switches"] and cur_e_obj is not None:
            for p in planner_list:
                p_obj = visible_by_slug[p]
                p_disp = p_obj.get("display_name") or p
                e_disp = cur_e_obj.get("display_name") or cfg["executor_model"]
                picker_entries.append(
                    _build_variant_entry(
                        f"{prefix}orchestrator-think--{p}",
                        f"编排器 · {_short_model_name(p_obj)}",
                        f"编排器（思考：{p_disp}；执行默认：{e_disp} {exec_eff}）。将常规步骤交由更快的执行模型处理。",
                        p_obj,
                        cur_e_obj,
                        cfg,
                    )
                )
        if pm["include_executor_switches"] and cur_p_obj is not None:
            for e in executor_list:
                e_obj = visible_by_slug[e]
                p_disp = cur_p_obj.get("display_name") or cfg["planner_model"]
                e_disp = e_obj.get("display_name") or e
                picker_entries.append(
                    _build_variant_entry(
                        f"{prefix}orchestrator-exec--{e}",
                        f"换执行 · {_short_model_name(e_obj)}（思考沿用 {_short_model_name(cur_p_obj)}）",
                        f"思考模型沿用当前配置 {p_disp}，切换编排器执行模型为 {e_disp}。",
                        cur_p_obj,
                        e_obj,
                        cfg,
                    )
                )

        if pm["include_pair_matrix"]:
            existing_main_pairs = set(pairs.values())
            for p in planner_list:
                for e in executor_list:
                    if pm["group_mode"] == "main" and (p, e) in existing_main_pairs:
                        continue
                    p_obj, e_obj = visible_by_slug[p], visible_by_slug[e]
                    same_tag = " (同模)" if p == e else ""
                    p_disp = p_obj.get("display_name") or p
                    e_disp = e_obj.get("display_name") or e
                    desc = f"思考：{p_disp}；执行：{e_disp}。"
                    if p == e:
                        desc += " 同模型分强度，跨阶段高缓存。"
                    elif e == "gpt-6-luna":
                        desc += " Luna 适合范围明确、易验证的轻量执行。"
                    picker_entries.append(
                        _build_variant_entry(
                            f"{prefix}orchestrator-pair--{p}--{e}",
                            f"组合 · {_short_model_name(p_obj)} → {_short_model_name(e_obj)}{same_tag}",
                            desc,
                            p_obj,
                            e_obj,
                            cfg,
                        )
                    )

    return {"models": [template, *variants, *picker_entries, *filtered]}


def _extract_text_from_item(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for c in content:
            if isinstance(c, dict):
                txt = c.get("text") or c.get("output_text") or c.get("input_text") or ""
                if isinstance(txt, str):
                    parts.append(txt)
            elif isinstance(c, str):
                parts.append(c)
        return "\n".join(parts)
    if isinstance(item.get("output"), str):
        return item["output"]
    if isinstance(item.get("text"), str):
        return item["text"]
    return ""


def _assistant_handoff(items: list[dict[str, Any]]) -> str | None:
    marker = None
    for item in items:
        if item.get("role") != "assistant" or item.get("phase") not in (None, "commentary"):
            continue
        fence = ""
        for line in _extract_text_from_item(item).splitlines():
            match = MARKDOWN_FENCE_RE.fullmatch(line)
            if fence:
                if match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not match[2].strip():
                    fence = ""
                continue
            if match and (match[1][0] == "~" or "`" not in match[2]):
                fence = match[1]
                continue
            if not line.startswith(("    ", "\t")) and line.strip() in HANDOFF_MARKERS:
                marker = line.strip()
    return marker


def outputs_have_error(trailing_outputs: list[dict[str, Any]]) -> bool:
    for item in trailing_outputs:
        raw = item.get("output", item)
        parts = ([c.get("text") for c in raw if isinstance(c, dict)]
                 if isinstance(raw, list) else [raw])
        def exit_codes(obj):
            return [obj[k] for k in ("exit_code", "returncode", "exit") if type(obj.get(k)) is int]

        def failed(obj):
            return obj.get("isError") is True or str(obj.get("status", "")).lower() in {"error", "failed"}

        if failed(item):
            return True
        codes = exit_codes(item)
        texts = []
        for part in parts:
            if isinstance(part, str):
                texts.append(part)
                try:
                    decoded = json.loads(part)
                except ValueError:
                    decoded = None
                if isinstance(decoded, dict):
                    if failed(decoded):
                        return True
                    codes.extend(exit_codes(decoded))
                else:
                    metadata = re.split(r"^(?:Output|Final output):", part, maxsplit=1, flags=re.M)[0]
                    codes.extend(int(rc) for rc in EXIT_CODE_RE.findall(metadata))
            elif isinstance(part, dict):
                if failed(part):
                    return True
                codes.extend(exit_codes(part))
        text = "\n".join(texts)
        if any(codes) or (not codes and ERROR_OUTPUT_RE.search(text)):
            return True
    return False


def command_is_mutating(command: str) -> bool:
    if not isinstance(command, str) or not command.strip():
        return False
    return MUTATING_SHELL_RE.search(command) is not None or any(
        match[1] != "/dev/null" and not match[1].isdecimal()
        for match in REDIRECT_RE.finditer(command)
    )


def _strip_js_literals(js_code: str) -> str:
    return JS_STRING_OR_COMMENT_RE.sub(" ", js_code)


def exec_js_is_mutating(js_code: str) -> bool:
    if not isinstance(js_code, str) or not js_code.strip():
        return False
    stripped = _strip_js_literals(js_code)
    if re.search(
        r"\btools\.(?:apply_patch|write|write_file|edit|edit_file|delete|delete_file|"
        r"remove|remove_file|create_file|replace|replace_file|patch|patch_file)\s*\(",
        stripped,
    ):
        return True
    string_spans = [m.span() for m in JS_STRING_OR_COMMENT_RE.finditer(js_code)]
    bracket_pattern = (
        r"""\btools\s*\[\s*["'](?:apply_patch|write|write_file|edit|edit_file|delete|delete_file|"""
        r"""remove|remove_file|create_file|replace|replace_file|patch|patch_file)["']\s*\]"""
    )
    for match in re.finditer(bracket_pattern, js_code):
        pos = match.start()
        if not any(s <= pos < e for s, e in string_spans):
            return True
    pattern = (
        r"""\btools\.exec_command\s*\(\s*\{\s*(?:["'](?:cmd|command)["']|cmd|command)\s*:\s*"""
        r"""(["'`])((?:\\[\s\S]|(?!\1)[^\\])*)\1"""
    )
    for match in re.finditer(pattern, js_code):
        pos = match.start()
        if any(s <= pos < e for s, e in string_spans):
            continue
        delimiter, command = match.groups()
        if delimiter == '"':
            try:
                command = json.loads(delimiter + command + delimiter)
            except ValueError:
                continue
        elif delimiter == "`" and "${" in command:
            command = re.sub(r"\$\{[^}]*\}", "VAR", command)
        else:
            command = command.replace("\\" + delimiter, delimiter)
        if command_is_mutating(command):
            return True
    return False


def tool_invocation_is_mutating(tool_name: str, tool_input: Any) -> bool:
    norm = str(tool_name or "").lower().split(".")[-1].split("__")[-1]
    if norm in ("exit_plan_mode", "request_plan_review", "write_stdin"):
        return False
    if norm in MUTATING_NAMES:
        return True
    args = tool_input
    if isinstance(args, str) and norm != "exec":
        try:
            args = json.loads(args)
        except ValueError:
            pass
    if isinstance(args, dict):
        if norm == "exec":
            args = args.get("code") or args.get("input") or args.get("script") or args.get("cmd") or args.get("command")
        else:
            args = args.get("cmd") or args.get("command")
    if isinstance(args, list):
        args = " ".join(map(str, args))
    if not isinstance(args, str):
        return False
    if norm == "exec":
        return exec_js_is_mutating(args)
    return command_is_mutating(args)


def has_mutating_tool_call(preceding_items: list[dict[str, Any]]) -> bool:
    for item in preceding_items:
        if item.get("type") not in TOOL_CALL_TYPES:
            continue
        raw_name = str(item.get("name", ""))
        args = item.get("arguments") or item.get("input") or item.get("action")
        if tool_invocation_is_mutating(raw_name, args):
            return True
    return False


def _shell_cmd_is_pure_inspection(command: str) -> bool:
    if not isinstance(command, str) or not command.strip():
        return False
    if command_is_mutating(command):
        return False
    segments = [seg.strip() for seg in re.split(r"(?:&&|\|\||;|\|)", command) if seg.strip()]
    if not segments:
        return False
    return all(READ_ONLY_SHELL_CMD_RE.match(seg) is not None for seg in segments)


def _extract_shell_commands(tool_name: str, tool_input: Any) -> list[str]:
    norm = str(tool_name or "").lower().split(".")[-1].split("__")[-1]
    args = tool_input
    if isinstance(args, str) and norm != "exec":
        try:
            args = json.loads(args)
        except ValueError:
            pass
    if norm == "exec":
        js_code = args
        if isinstance(js_code, dict):
            js_code = (
                js_code.get("code")
                or js_code.get("input")
                or js_code.get("script")
                or js_code.get("cmd")
                or js_code.get("command")
            )
        if not isinstance(js_code, str) or not js_code.strip():
            return []
        string_spans = [m.span() for m in JS_STRING_OR_COMMENT_RE.finditer(js_code)]
        pattern = (
            r"""\btools\.exec_command\s*\(\s*\{\s*(?:["'](?:cmd|command)["']|cmd|command)\s*:\s*"""
            r"""(["'`])((?:\\[\s\S]|(?!\1)[^\\])*)\1"""
        )
        cmds: list[str] = []
        for match in re.finditer(pattern, js_code):
            if any(s <= match.start() < e for s, e in string_spans):
                continue
            delimiter, command = match.groups()
            if delimiter == '"':
                try:
                    command = json.loads(delimiter + command + delimiter)
                except ValueError:
                    continue
            elif delimiter == "`" and "${" in command:
                command = re.sub(r"\$\{[^}]*\}", "VAR", command)
            else:
                command = command.replace("\\" + delimiter, delimiter)
            if isinstance(command, str) and command.strip():
                cmds.append(command)
        return cmds
    if norm in ("exec_command", "shell", "shell_command", "bash", "local_shell_call"):
        raw = args
        if isinstance(raw, dict):
            raw = raw.get("cmd") or raw.get("command")
        if isinstance(raw, list):
            raw = " ".join(map(str, raw))
        if isinstance(raw, str) and raw.strip():
            return [raw]
    return []


def _is_verification_success_turn(preceding_items: list[dict[str, Any]]) -> bool:
    tool_calls = [i for i in preceding_items if i.get("type") in TOOL_CALL_TYPES]
    if not tool_calls:
        return True
    for item in tool_calls:
        raw_name = str(item.get("name", ""))
        args = item.get("arguments") or item.get("input") or item.get("action")
        for cmd in _extract_shell_commands(raw_name, args):
            if not _shell_cmd_is_pure_inspection(cmd):
                return True
    return False


def contains_audio(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    for item in value:
        if not isinstance(item, dict) or not _is_user_message(item):
            continue
        content = item.get("content")
        if isinstance(content, list) and any(
            isinstance(part, dict) and part.get("type") in ("input_audio", "audio")
            for part in content
        ):
            return True
    return False


def hop_headers(headers: Any) -> set[str]:
    return HOP_BY_HOP_HEADERS | {
        part.strip().lower() for line in headers.get_all("Connection", [])
        for part in line.split(",")
    }


def _is_tool_output_item(item: dict[str, Any]) -> bool:
    return item.get("type") in TOOL_OUTPUT_TYPES or item.get("role") == "tool"


def _is_user_message(item: dict[str, Any]) -> bool:
    return item.get("role") == "user" and item.get("type") in (None, "message")


def _is_routing_item(item: Any) -> bool:
    return (isinstance(item, dict)
            and item.get("type") not in {"reasoning", "agent_message", "additional_tools"}
            and item.get("role") not in {"developer", "system"})


def extract_supported_efforts(models: list[dict[str, Any]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for m in models:
        if not isinstance(m, dict) or not isinstance(m.get("slug"), str):
            continue
        levels = m.get("supported_reasoning_levels")
        if isinstance(levels, list):
            efforts = [lv["effort"] for lv in levels if isinstance(lv, dict) and isinstance(lv.get("effort"), str)]
            if efforts:
                out[m["slug"]] = efforts
    return out


def clamp_effort(target_model: str, effort: str, supported_by_slug: dict[str, list[str]]) -> str:
    supported = supported_by_slug.get(target_model)
    if not supported or effort in supported:
        return effort
    if effort not in EFFORT_ORDER:
        return supported[-1]
    req_idx = EFFORT_ORDER.index(effort)
    candidates = [e for e in supported if e in EFFORT_ORDER and EFFORT_ORDER.index(e) <= req_idx]
    if candidates:
        return max(candidates, key=lambda e: EFFORT_ORDER.index(e))
    ordered = [e for e in supported if e in EFFORT_ORDER]
    return min(ordered, key=lambda e: EFFORT_ORDER.index(e)) if ordered else supported[0]


@dataclass
class SessionState:
    phase: str = "PLAN"
    last_model: str = ""
    plan_read_turns: int = 0
    exec_turns: int = 0
    consecutive_errors: int = 0
    review_trigger: str = ""
    last_review_report: str = ""
    active_plan: str = ""
    active_plan_chars: int = 0
    compacted_since_plan: bool = False
    plan_write_violation: bool = False
    mcp_prefix_locked: bool | None = None
    override_planner_model: str = ""
    override_planner_effort: str = ""
    override_executor_model: str = ""
    override_executor_effort: str = ""
    input_tokens: int = 0
    cached_tokens: int = 0
    usage_turns: int = 0
    tombstoned_reasoning: list[str] = field(default_factory=list)
    reasoning_models: dict[str, str] = field(default_factory=dict)
    updated_at: float = field(default_factory=time.time)


@dataclass
class RouteDecision:
    target_model: str
    effort: str | None
    phase: str
    reason: str
    model_switched: bool
    pending: SessionState
    just_entered_execute: bool = False
    review_trigger: str = ""
    review_report: str = ""
    plan_write_violation: bool = False
    reattach_plan: str = ""
    uniform_prefix: bool = True
    mcp_available: bool = False
    needs_execute_tail_note: bool = False
    needs_review_tail_note: bool = False
    direct_mode: bool = False
    persist_config_update: dict[str, Any] | None = None


def _extract_outputs_text(outputs: list[dict[str, Any]]) -> str:
    chunks: list[str] = []
    for item in outputs:
        raw = item.get("output", item)
        if isinstance(raw, str):
            chunks.append(raw)
        elif isinstance(raw, list):
            for part in raw:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    chunks.append(part["text"])
                elif isinstance(part, str):
                    chunks.append(part)
        elif isinstance(raw, dict):
            txt = raw.get("text") or raw.get("content") or ""
            if isinstance(txt, str):
                chunks.append(txt)
    return "\n".join(chunks)


def _strip_exec_tool_section(desc: str, tool_name: str) -> str:
    return re.sub(
        rf"(?m)^### `{re.escape(tool_name)}`\n[\s\S]*?(?=^### `|\Z)",
        "",
        desc,
    )


class OrchestratorStateMachine:
    """Thread-safe per-conversation state machine for dual-model routing."""

    def __init__(self, cfg: dict[str, Any], max_sessions: int = 200) -> None:
        self.cfg = cfg
        self.model_pairs = model_pairs(cfg)
        self.max_sessions = max_sessions
        self._lock = threading.Lock()
        # Bound the lock table while serializing overlapping requests for one session.
        self.turn_locks = [threading.Lock() for _ in range(256)]
        self._sessions: "collections.OrderedDict[str, SessionState]" = collections.OrderedDict()
        self._raw_session_index: dict[str, str] = {}
        self.recent_events: "collections.deque[dict[str, Any]]" = collections.deque(maxlen=50)
        self.supported_efforts: dict[str, list[str]] = {}
        self._load_state()

    def _state_path(self) -> Path | None:
        val = self.cfg.get("state_file")
        if isinstance(val, str) and val.strip():
            return Path(val).expanduser()
        return None

    def _index_key(self, key: str) -> None:
        raw = key.split(":", 1)[1] if ":" in key else key
        if raw:
            self._raw_session_index[raw] = key

    def _load_state(self) -> None:
        path = self._state_path()
        if not path or path.is_symlink() or not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        cutoff = time.time() - 86400.0
        for key, raw in data.items():
            if not isinstance(key, str) or not isinstance(raw, dict):
                continue
            updated = float(raw.get("updated_at", 0.0)) if isinstance(raw.get("updated_at"), (int, float)) else 0.0
            if updated < cutoff:
                continue
            phase = raw.get("phase")
            if phase not in ("PLAN", "EXECUTE", "PLAN_REVIEW", "DIRECT"):
                continue
            rm = raw.get("reasoning_models")
            cleaned_rm = {
                str(k): str(v) for k, v in rm.items() if isinstance(k, str) and isinstance(v, str)
            } if isinstance(rm, dict) else {}
            tr = raw.get("tombstoned_reasoning")
            cleaned_tr = [str(x) for x in tr if isinstance(x, str)][-500:] if isinstance(tr, list) else []
            mpl = raw.get("mcp_prefix_locked")
            st = SessionState(
                phase=phase,
                last_model=str(raw.get("last_model", "")),
                plan_read_turns=int(raw.get("plan_read_turns", 0)),
                exec_turns=int(raw.get("exec_turns", 0)),
                consecutive_errors=int(raw.get("consecutive_errors", 0)),
                review_trigger=str(raw.get("review_trigger", "")),
                active_plan_chars=int(raw.get("active_plan_chars", 0)),
                mcp_prefix_locked=mpl if isinstance(mpl, bool) else None,
                override_planner_model=str(raw.get("override_planner_model", "")),
                override_planner_effort=str(raw.get("override_planner_effort", "")),
                override_executor_model=str(raw.get("override_executor_model", "")),
                override_executor_effort=str(raw.get("override_executor_effort", "")),
                input_tokens=int(raw.get("input_tokens", 0)),
                cached_tokens=int(raw.get("cached_tokens", 0)),
                usage_turns=int(raw.get("usage_turns", 0)),
                tombstoned_reasoning=cleaned_tr,
                reasoning_models=cleaned_rm,
                updated_at=updated,
            )
            self._sessions[key] = st
            self._index_key(key)
        while len(self._sessions) > self.max_sessions:
            old_k, _ = self._sessions.popitem(last=False)
            raw_id = old_k.split(":", 1)[1] if ":" in old_k else old_k
            if self._raw_session_index.get(raw_id) == old_k:
                self._raw_session_index.pop(raw_id, None)

    def _save_state_locked(self) -> None:
        path = self._state_path()
        if not path or path.is_symlink():
            return
        payload = {
            k: {
                "phase": st.phase,
                "last_model": st.last_model,
                "plan_read_turns": st.plan_read_turns,
                "exec_turns": st.exec_turns,
                "consecutive_errors": st.consecutive_errors,
                "review_trigger": st.review_trigger,
                "active_plan_chars": st.active_plan_chars,
                "mcp_prefix_locked": st.mcp_prefix_locked,
                "override_planner_model": st.override_planner_model,
                "override_planner_effort": st.override_planner_effort,
                "override_executor_model": st.override_executor_model,
                "override_executor_effort": st.override_executor_effort,
                "input_tokens": st.input_tokens,
                "cached_tokens": st.cached_tokens,
                "usage_turns": st.usage_turns,
                "tombstoned_reasoning": st.tombstoned_reasoning[-500:],
                "reasoning_models": st.reasoning_models,
                "updated_at": st.updated_at,
            }
            for k, st in self._sessions.items()
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
                    fh.flush()
                    os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            finally:
                Path(tmp).unlink(missing_ok=True)
        except OSError:
            pass

    def lookup_session_for_hook(self, session_id: str) -> SessionState | None:
        if not session_id:
            return None
        with self._lock:
            for cand in (session_id, f"hdr:{session_id}", f"pc:{session_id}", self._raw_session_index.get(session_id, "")):
                if cand and cand in self._sessions:
                    return copy.deepcopy(self._sessions[cand])
        return None

    def get_cache_stats(self) -> dict[str, Any]:
        with self._lock:
            events = list(self.recent_events)
        total_in = 0
        total_cached = 0
        turns = 0
        by_model: dict[str, dict[str, Any]] = {}
        by_phase: dict[str, dict[str, Any]] = {}
        recent_rows: list[dict[str, Any]] = []
        for ev in events:
            inp = ev.get("input_tokens")
            cac = ev.get("cached_tokens")
            if isinstance(inp, int) and inp > 0 and isinstance(cac, int) and cac >= 0:
                turns += 1
                total_in += inp
                total_cached += cac
                for bucket, key in ((by_model, ev.get("target_model") or "unknown"), (by_phase, ev.get("phase") or "unknown")):
                    entry = bucket.setdefault(key, {"input_tokens": 0, "cached_tokens": 0, "turns": 0, "hit_pct": None})
                    entry["input_tokens"] += inp
                    entry["cached_tokens"] += cac
                    entry["turns"] += 1
            recent_rows.append({
                "ts": ev.get("ts"),
                "phase": ev.get("phase"),
                "target_model": ev.get("target_model"),
                "effort": ev.get("effort"),
                "reason": ev.get("reason"),
                "input_tokens": inp,
                "cached_tokens": cac,
                "cache_hit_pct": ev.get("cache_hit_pct"),
            })
        for bucket in (by_model, by_phase):
            for entry in bucket.values():
                if entry["input_tokens"] > 0:
                    entry["hit_pct"] = round(100.0 * entry["cached_tokens"] / entry["input_tokens"], 1)
        overall_pct = round(100.0 * total_cached / total_in, 1) if total_in > 0 else None
        return {
            "total_turns_with_usage": turns,
            "total_input_tokens": total_in,
            "total_cached_tokens": total_cached,
            "overall_hit_pct": overall_pct,
            "by_model": by_model,
            "by_phase": by_phase,
            "recent": recent_rows[-20:],
        }

    def record_reasoning_owner(self, key: str | None, rid: str, model: str) -> None:
        if not key or not rid or not model:
            return
        with self._lock:
            st = self._sessions.get(key)
            if st is None:
                return
            st.reasoning_models[rid] = model
            if len(st.reasoning_models) > 500:
                st.reasoning_models = dict(list(st.reasoning_models.items())[-250:])
            self._save_state_locked()

    def extract_session_key(self, body: dict[str, Any], headers: Any) -> str | None:
        for h in ("x-codex-conversation-id", "conversation_id", "session_id"):
            val = headers.get(h) if headers else None
            if isinstance(val, str) and val.strip():
                return f"hdr:{val.strip()}"
        pc_key = body.get("prompt_cache_key")
        if isinstance(pc_key, str) and pc_key.strip():
            return f"pc:{pc_key.strip()}"
        # Equal prompts do not identify the same conversation. Anonymous
        # requests can still use the handoff marker in their own input.
        return None

    @staticmethod
    def _detect_tool_handoff(
        preceding: list[dict[str, Any]],
        outputs: list[dict[str, Any]],
        app: Any = None,
    ) -> tuple[str | None, dict[str, Any]]:
        outputs_text = _extract_outputs_text(outputs)
        if outputs_text:
            exit_matches = list(HANDOFF_EXIT_SENTINEL_RE.finditer(outputs_text))
            rev_matches = list(HANDOFF_REVIEW_SENTINEL_RE.finditer(outputs_text))
            last_exit = exit_matches[-1] if exit_matches else None
            last_rev = rev_matches[-1] if rev_matches else None
            # Check whichever valid router-signed sentinel appeared last.
            ordered = []
            if last_exit:
                ordered.append((last_exit.start(), "exit_plan_mode", last_exit.group(1)))
            if last_rev:
                ordered.append((last_rev.start(), "request_plan_review", last_rev.group(1)))
            for _, kind, nonce in sorted(ordered, key=lambda x: x[0], reverse=True):
                rec = app.lookup_handoff(nonce) if app else None
                if rec and rec.get("kind") == kind:
                    return kind, rec

        if not outputs_have_error(outputs):
            detected: str | None = None
            for item in preceding:
                if item.get("type") not in TOOL_CALL_TYPES:
                    continue
                raw_name = str(item.get("name", "")).lower()
                short = raw_name.split(".")[-1]
                if short in EXIT_PLAN_TOOL_NAMES:
                    detected = "exit_plan_mode"
                elif short in REVIEW_TOOL_NAMES:
                    detected = "request_plan_review"
                elif short == "exec" and item.get("type") == "custom_tool_call":
                    code = item.get("arguments") or item.get("input") or ""
                    if isinstance(code, str):
                        stripped = _strip_js_literals(code)
                        if re.search(r"\btools\.(?:mcp__orchestrator__)?exit_plan_mode\s*\(", stripped):
                            detected = "exit_plan_mode"
                        elif re.search(r"\btools\.(?:mcp__orchestrator__)?request_plan_review\s*\(", stripped):
                            detected = "request_plan_review"
            if detected:
                rec = app.latest_handoff(detected) if app else None
                return detected, rec or {}
        return None, {}

    def decide(
        self,
        session_key: str | None,
        body: dict,
        compact: bool = False,
        app: Any = None,
    ) -> RouteDecision:
        """Propose one transition on a private snapshot. No session is created here."""
        with self._lock:
            st = copy.deepcopy(self._sessions.get(session_key, SessionState()))
            supported_by_slug = dict(self.supported_efforts)
            pairs_map = dict(self.model_pairs)
        previous = st.last_model
        alias = body.get("model")
        default_slug = self.cfg["virtual_model_slug"]
        resolved = resolve_virtual_model_pair(alias, self.cfg, pairs_map)
        if resolved is None:
            base_planner, base_executor = pairs_map[default_slug]
            alias_kind = "default"
        else:
            base_planner, base_executor, alias_kind = resolved
        planner = st.override_planner_model or base_planner
        executor = st.override_executor_model or base_executor
        focused_execution = executor == "gpt-6-luna"
        items = body.get("input")
        items = [i for i in items if _is_routing_item(i)] if isinstance(items, list) else []
        end = len(items)
        while end and _is_tool_output_item(items[end - 1]):
            end -= 1
        start = end
        while start and not (_is_user_message(items[start - 1]) or _is_tool_output_item(items[start - 1])):
            start -= 1
        preceding, outputs = items[start:end], items[end:]
        tool_handoff, handoff_rec = self._detect_tool_handoff(preceding, outputs, app)
        marker = _assistant_handoff(preceding)
        outputs_text = _extract_outputs_text(outputs) if outputs else ""

        def reset(phase: str) -> None:
            st.phase = phase
            st.plan_read_turns = st.exec_turns = st.consecutive_errors = 0
            st.plan_write_violation = False
            if phase != "PLAN_REVIEW":
                st.review_trigger = ""
                st.last_review_report = ""

        limit = int(self.cfg.get("max_plan_read_turns", 0))
        interval = int(self.cfg.get("review_interval", 20))
        threshold = int(self.cfg.get("error_escalation_threshold", 2))
        just_entered_execute = False
        review_trigger = ""
        review_report = ""
        plan_write_violation = False
        reattach_plan = ""
        needs_execute_tail_note = False
        needs_review_tail_note = False
        mcp_active = bool(app and getattr(app, "mcp_connected", False))

        audio = contains_audio(body.get("input"))
        reasoning = body.get("reasoning")
        requested = reasoning.get("effort") if isinstance(reasoning, dict) else None
        planner_default = self.cfg.get("planner_default_reasoning_effort", "high")
        if st.override_planner_effort:
            if st.override_planner_effort == "follow_client":
                planner_effort = requested if (isinstance(requested, str) and requested) else planner_default
            else:
                planner_effort = st.override_planner_effort
        elif self.cfg.get("planner_effort_mode", "follow_client") != "follow_client":
            planner_effort = str(self.cfg["planner_effort_mode"])
        elif isinstance(requested, str) and requested:
            planner_effort = requested
        else:
            planner_effort = planner_default

        if st.override_executor_effort:
            executor_effort = st.override_executor_effort
        elif alias == default_slug or st.override_executor_model:
            executor_effort = (
                "low"
                if (focused_execution and not st.override_executor_model and self.cfg.get("executor_model") != "gpt-6-luna")
                else self.cfg.get("executor_reasoning_effort", "medium")
            )
        else:
            executor_effort = "low" if focused_execution else self.cfg.get("executor_reasoning_effort", "medium")

        if isinstance(planner_effort, str):
            planner_effort = clamp_effort(planner, planner_effort, supported_by_slug)
        if isinstance(executor_effort, str):
            executor_effort = clamp_effort(executor, executor_effort, supported_by_slug)

        persist_config_update: dict[str, Any] | None = None
        if not compact:
            pm_cfg = normalize_picker_menu(self.cfg)
            if pm_cfg["persist_single_side_selection"]:
                if alias_kind == "dynamic_think" and base_planner != self.cfg["planner_model"]:
                    persist_config_update = {"planner_model": base_planner}
                elif alias_kind == "dynamic_exec" and base_executor != self.cfg["executor_model"]:
                    persist_config_update = {"executor_model": base_executor}

        direct_mode = (not compact) and (not audio) and (planner == executor) and (planner_effort == executor_effort)
        if direct_mode:
            st.phase = "DIRECT"
            st.plan_read_turns = st.exec_turns = st.consecutive_errors = 0
            st.plan_write_violation = False
            st.review_trigger = ""
            st.last_review_report = ""
            st.active_plan = ""
            st.active_plan_chars = 0
            st.compacted_since_plan = False
            st.last_model = planner
            return RouteDecision(
                target_model=planner,
                effort=planner_effort,
                phase="DIRECT",
                reason="direct_same_model_effort",
                model_switched=bool(previous and previous != planner),
                pending=st,
                uniform_prefix=True,
                mcp_available=bool(st.mcp_prefix_locked),
                direct_mode=True,
                persist_config_update=persist_config_update,
            )

        if st.phase == "DIRECT":
            st.phase = "PLAN"

        if compact:
            # Compaction is a maintenance request, not a new conversation turn.
            if st.active_plan:
                st.compacted_since_plan = True
            reason = "compact"
        elif items and _is_user_message(items[-1]):
            prev_item = items[-2] if len(items) >= 2 else None
            interrupted_exec = (
                st.phase == "EXECUTE"
                and st.exec_turns > 0
                and prev_item is not None
                and not (prev_item.get("role") == "assistant" and prev_item.get("phase") in (None, "final_answer"))
            )
            if interrupted_exec:
                reset("PLAN_REVIEW")
                review_trigger = st.review_trigger = "user_interrupted_execution"
                needs_review_tail_note = True
                reason = "user_interrupted_execution"
            else:
                reset("PLAN")
                st.active_plan = ""
                st.active_plan_chars = 0
                st.compacted_since_plan = False
                reason = "user_message"
        elif tool_handoff == "request_plan_review" or marker == "[PLAN_REVIEW]":
            reset("PLAN_REVIEW")
            rec_reason = str(handoff_rec.get("reason") or "needs_decision")
            review_trigger = st.review_trigger = (
                f"executor_handback:{rec_reason}" if tool_handoff else "executor_handback:legacy_marker"
            )
            review_report = st.last_review_report = str(handoff_rec.get("report") or "")
            has_sentinel = "[ORCHESTRATOR_HANDOFF:PLAN_REVIEW" in outputs_text
            needs_review_tail_note = (not tool_handoff) or (not has_sentinel)
            reason = "request_plan_review" if tool_handoff else "explicit_plan_review"
        elif tool_handoff == "exit_plan_mode" or (marker and marker != "[PLAN_REVIEW]"):
            if st.phase in {"PLAN", "PLAN_REVIEW"}:
                reset("EXECUTE")
                st.exec_turns = 1
                st.consecutive_errors = int(outputs_have_error(outputs))
                plan_txt = str(handoff_rec.get("plan") or "")
                if plan_txt:
                    st.active_plan = plan_txt
                    st.active_plan_chars = len(plan_txt)
                    st.compacted_since_plan = False
                just_entered_execute = True
                has_sentinel = "[ORCHESTRATOR_HANDOFF:EXIT_PLAN_MODE" in outputs_text
                needs_execute_tail_note = (not tool_handoff) or (not has_sentinel)
                reason = "exit_plan_mode" if tool_handoff else "explicit_handoff"
            else:
                reason = "already_executing"
        elif outputs:
            if outputs_have_error(outputs):
                st.consecutive_errors += 1
            elif st.phase != "EXECUTE" or _is_verification_success_turn(preceding):
                st.consecutive_errors = 0
            if st.phase == "EXECUTE":
                if st.consecutive_errors >= threshold:
                    reset("PLAN_REVIEW")
                    review_trigger = st.review_trigger = f"tool_error_{threshold}x"
                    needs_review_tail_note = True
                    reason = f"tool_error_{threshold}x"
                else:
                    st.exec_turns += 1
                    reason = f"exec_turn_{st.exec_turns}/{interval}" if interval > 0 else f"exec_turn_{st.exec_turns}"
                    if interval > 0 and st.exec_turns > interval:
                        reset("PLAN_REVIEW")
                        review_trigger = st.review_trigger = f"scheduled_review_{interval}"
                        needs_review_tail_note = True
                        reason = f"checkpoint_{interval}"
            elif has_mutating_tool_call(preceding):
                st.plan_read_turns += 1
                plan_write_violation = st.plan_write_violation = True
                reason = "plan_write_blocked_reminder"
            else:
                st.plan_read_turns += 1
                reason = f"plan_read_{st.plan_read_turns}/{limit}" if limit > 0 else f"plan_read_{st.plan_read_turns}"
                if limit > 0 and not focused_execution and not mcp_active and st.plan_read_turns > limit:
                    reset("EXECUTE")
                    st.exec_turns = 1
                    just_entered_execute = True
                    needs_execute_tail_note = True
                    reason = "plan_read_cap"
        elif not (previous and items and body.get("previous_response_id")):
            reset("PLAN")
            reason = "default_planner"
        else:
            reason = "continuation"

        if not compact and st.compacted_since_plan and st.active_plan and st.phase == "EXECUTE":
            reattach_plan = st.active_plan
            st.compacted_since_plan = False

        execute = st.phase == "EXECUTE" and not compact and not audio
        target = self.cfg.get("audio_model", self.cfg["planner_model"]) if audio else (
            executor if execute else planner
        )
        effort = executor_effort if execute else planner_effort
        if audio and target != planner:
            effort = clamp_effort(target, planner_default, supported_by_slug)
        if audio and not compact:
            reason = "audio_planner"

        if st.mcp_prefix_locked is None:
            raw_in = body.get("input")
            st.mcp_prefix_locked = mcp_active or (
                isinstance(raw_in, list) and "mcp__orchestrator" in json.dumps(raw_in, ensure_ascii=False)
            ) or (
                isinstance(body.get("tools"), list) and "orchestrator" in json.dumps(body["tools"], ensure_ascii=False)
            )

        cache_mode = self.cfg.get("cache_mode", "strict_prefix")
        uniform_prefix = cache_mode == "strict_prefix"

        st.last_model = target
        return RouteDecision(
            target_model=target,
            effort=effort,
            phase=st.phase,
            reason=reason,
            model_switched=bool(previous and previous != target),
            pending=st,
            just_entered_execute=just_entered_execute,
            review_trigger=review_trigger,
            review_report=review_report,
            plan_write_violation=plan_write_violation,
            reattach_plan=reattach_plan,
            uniform_prefix=uniform_prefix,
            mcp_available=bool(st.mcp_prefix_locked),
            needs_execute_tail_note=needs_execute_tail_note,
            needs_review_tail_note=needs_review_tail_note,
            persist_config_update=persist_config_update,
        )

    @staticmethod
    def _gate_tools(out: dict[str, Any], phase: str, mcp_available: bool, uniform_prefix: bool) -> None:
        if uniform_prefix:
            # Strict prefix preservation: never mutate tool schemas or input[0] across phases.
            return
        is_plan = phase in {"PLAN", "PLAN_REVIEW"}
        if isinstance(out.get("tools"), list):
            kept_tools = []
            for tool in out["tools"]:
                if not isinstance(tool, dict):
                    kept_tools.append(tool)
                    continue
                tname = str(tool.get("name", "")).lower().split(".")[-1]
                short = tname.split("__")[-1]
                if is_plan and (short in MUTATING_NAMES or tname in REVIEW_TOOL_NAMES):
                    continue
                if not is_plan and tname in EXIT_PLAN_TOOL_NAMES:
                    continue
                kept_tools.append(tool)
            out["tools"] = kept_tools

        if not isinstance(out.get("input"), list):
            return
        for item in out["input"]:
            if not isinstance(item, dict) or item.get("type") != "additional_tools":
                continue
            namespaces = item.get("tools")
            if not isinstance(namespaces, list):
                continue
            has_mcp_ns = any(
                isinstance(ns, dict) and ns.get("name") in ("mcp__orchestrator", "orchestrator")
                for ns in namespaces
            )
            for ns in namespaces:
                if not isinstance(ns, dict):
                    continue
                ns_name = ns.get("name")
                subtools = ns.get("tools")
                if not isinstance(subtools, list):
                    continue
                if ns_name in ("mcp__orchestrator", "orchestrator"):
                    allowed = "exit_plan_mode" if is_plan else "request_plan_review"
                    ns["tools"] = [t for t in subtools if isinstance(t, dict) and t.get("name") in (allowed, "get_orchestrator_status", "configure_orchestrator")]
                    continue
                if ns_name != "functions":
                    continue
                for st in subtools:
                    if not isinstance(st, dict) or st.get("name") != "exec":
                        continue
                    desc = st.get("description")
                    if not isinstance(desc, str):
                        continue
                    if is_plan:
                        desc = _strip_exec_tool_section(desc, "apply_patch")
                        desc = _strip_exec_tool_section(desc, "mcp__orchestrator__request_plan_review")
                        if mcp_available and not has_mcp_ns and "### `mcp__orchestrator__exit_plan_mode`" not in desc:
                            desc += (
                                "\n\n### `mcp__orchestrator__exit_plan_mode`\n"
                                "Exit read-only plan mode and hand off the approved plan to the execution model on the next turn.\n\n"
                                "exec tool declaration:\n```ts\n"
                                "declare const tools: { mcp__orchestrator__exit_plan_mode(args: { plan: string; }): Promise<unknown>; };\n"
                                "```"
                            )
                    else:
                        desc = _strip_exec_tool_section(desc, "mcp__orchestrator__exit_plan_mode")
                        if mcp_available and not has_mcp_ns and "### `mcp__orchestrator__request_plan_review`" not in desc:
                            desc += (
                                "\n\n### `mcp__orchestrator__request_plan_review`\n"
                                "Hand execution back to the stronger planning model for a read-only PLAN_REVIEW turn.\n\n"
                                "exec tool declaration:\n```ts\n"
                                "declare const tools: { mcp__orchestrator__request_plan_review(args: { "
                                "reason: 'needs_decision' | 'replan_triggered' | 'blocked' | 'checkpoint' | 'ready_for_review'; "
                                "report: string; }): Promise<unknown>; };\n"
                                "```"
                            )
                    st["description"] = desc

    @staticmethod
    def prepare(
        body: dict,
        decision: RouteDecision,
        strip_all: bool = False,
        app: Any = None,
    ) -> tuple[dict, int]:
        out = copy.deepcopy(body)
        out["model"] = decision.target_model
        compact = decision.reason == "compact"
        if not compact:
            if not isinstance(out.get("reasoning"), dict):
                out["reasoning"] = {}
            out["reasoning"]["effort"] = decision.effort
            if not decision.direct_mode:
                OrchestratorStateMachine._gate_tools(
                    out, decision.phase, decision.mcp_available, decision.uniform_prefix
                )
                instructions = out.get("instructions") or ""
                if isinstance(instructions, str):
                    # Identical static prefix across all phases to maximize prompt cache hit rate.
                    out["instructions"] = (instructions + "\n\n" + UNIFIED_ORCHESTRATOR_INSTRUCTIONS) if instructions else UNIFIED_ORCHESTRATOR_INSTRUCTIONS

        stripped = 0
        tombstones = set(decision.pending.tombstoned_reasoning)
        if isinstance(out.get("input"), list):
            kept = []
            for item in out["input"]:
                if isinstance(item, dict) and item.get("type") == "reasoning":
                    rid = item.get("id")
                    owner = decision.pending.reasoning_models.get(rid) if isinstance(rid, str) else None
                    if strip_all or (isinstance(rid, str) and rid in tombstones) or owner != decision.target_model:
                        stripped += 1
                        continue
                kept.append(item)
            if not compact and not decision.direct_mode:
                if decision.reattach_plan:
                    kept.append({
                        "type": "message",
                        "role": "developer",
                        "content": [{
                            "type": "input_text",
                            "text": f"[active plan preserved across compaction]\n{decision.reattach_plan}",
                        }],
                    })
                if decision.needs_review_tail_note and decision.review_trigger:
                    msg = (
                        f"[plan review]\nTrigger: {decision.review_trigger}\n"
                        "You are back in read-only PLAN_REVIEW on the planning model. "
                        "Inspect the execution results and decide whether to finish or hand back remaining steps via exit_plan_mode."
                    )
                    if decision.review_report:
                        msg += f"\n\nExecution report:\n{decision.review_report}"
                    kept.append({"type": "message", "role": "developer", "content": [{"type": "input_text", "text": msg}]})
                elif decision.needs_execute_tail_note:
                    luna_note = (
                        " Luna execution is for focused, easy-to-verify steps; hand back via request_plan_review if scope expands."
                        if decision.target_model == "gpt-6-luna" else ""
                    )
                    kept.append({
                        "type": "message",
                        "role": "developer",
                        "content": [{
                            "type": "input_text",
                            "text": (
                                f"[execute mode]\nPlan mode is now OFF. You are the execution model "
                                f"({decision.target_model}, effort={decision.effort}). Carry out the approved plan above step by step and verify.{luna_note}"
                            ),
                        }],
                    })
                elif decision.plan_write_violation:
                    kept.append({
                        "type": "message",
                        "role": "developer",
                        "content": [{
                            "type": "input_text",
                            "text": (
                                "[plan mode guard]\nA mutating tool/command ran while plan mode was on. "
                                "Stop modifying files during PLAN/PLAN_REVIEW; finish read-only planning and "
                                "call exit_plan_mode(plan=...) to hand off to the execution model."
                            ),
                        }],
                    })
            out["input"] = kept
        if stripped or strip_all or decision.model_switched or compact:
            out.pop("previous_response_id", None)
        return out, stripped

    def commit(self, key: str, decision: RouteDecision) -> None:
        with self._lock:
            st = decision.pending
            st.updated_at = time.time()
            st.plan_write_violation = False
            st.last_review_report = ""
            self._sessions[key] = st
            self._index_key(key)
            self._sessions.move_to_end(key)
            while len(self._sessions) > self.max_sessions:
                old_k, _ = self._sessions.popitem(last=False)
                raw_id = old_k.split(":", 1)[1] if ":" in old_k else old_k
                if self._raw_session_index.get(raw_id) == old_k:
                    self._raw_session_index.pop(raw_id, None)
            self._save_state_locked()

    def record_event(self, event: dict[str, Any]) -> None:
        with self._lock:
            self.recent_events.append(event)


class OrchestratorRouterApp:
    """Shared runtime state for the HTTP server."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        cfg_path = cfg.get("_config_path")
        self.config_path = Path(cfg_path) if isinstance(cfg_path, str) and cfg_path else None
        self.state_machine = OrchestratorStateMachine(cfg)
        self.ssl_ctx = ssl.create_default_context()
        self.log_lock = threading.Lock()
        self.config_lock = threading.Lock()
        self.proxy_addr = None
        self.mcp_connected = False
        self.available_models: list[dict[str, Any]] = []
        self._handoffs_lock = threading.Lock()
        self.mcp_handoffs: "collections.OrderedDict[str, dict[str, Any]]" = collections.OrderedDict()
        self._load_catalog_capabilities()
        self.refresh_proxy()

    def _load_catalog_capabilities(self) -> None:
        candidates = []
        if self.cfg.get("catalog_fallback_path"):
            candidates.append(Path(self.cfg["catalog_fallback_path"]).expanduser())
        candidates.append(Path("~/.codex/models_cache.json").expanduser())
        for path in candidates:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("models"), list):
                    self.update_supported_efforts(data["models"])
                    if self.available_models:
                        break
            except (OSError, ValueError):
                pass

    def update_supported_efforts(self, models: list[dict[str, Any]]) -> None:
        extracted = extract_supported_efforts(models)
        visible: list[dict[str, Any]] = []
        for m in models:
            if not isinstance(m, dict) or not isinstance(m.get("slug"), str):
                continue
            slug = m["slug"]
            if is_virtual_orchestrator_slug(slug, self.cfg) or m.get("visibility") == "hide" or m.get("supported_in_api") is False:
                continue
            visible.append({
                "slug": slug,
                "display_name": m.get("display_name") or slug,
                "description": m.get("description") or "",
                "context_window": m.get("context_window"),
                "input_modalities": m.get("input_modalities") or ["text", "image"],
                "supported_efforts": extracted.get(slug, ["low", "medium", "high", "xhigh", "max"]),
            })
        with self.state_machine._lock:
            if extracted:
                self.state_machine.supported_efforts.update(extracted)
            if visible:
                self.available_models = visible

    def get_public_config(self) -> dict[str, Any]:
        with self.config_lock:
            return {
                "planner_model": self.cfg["planner_model"],
                "planner_effort_mode": self.cfg.get("planner_effort_mode", "follow_client"),
                "planner_default_reasoning_effort": self.cfg.get("planner_default_reasoning_effort", "high"),
                "executor_model": self.cfg["executor_model"],
                "executor_reasoning_effort": self.cfg.get("executor_reasoning_effort", "medium"),
                "audio_model": self.cfg.get("audio_model", self.cfg["planner_model"]),
                "cache_mode": self.cfg.get("cache_mode", "strict_prefix"),
                "review_interval": int(self.cfg.get("review_interval", 20)),
                "error_escalation_threshold": int(self.cfg.get("error_escalation_threshold", 2)),
                "max_plan_read_turns": int(self.cfg.get("max_plan_read_turns", 0)),
                "model_pairs": self.state_machine.model_pairs,
                "picker_menu": normalize_picker_menu(self.cfg),
                "available_models": copy.deepcopy(self.available_models),
                "mcp_connected": self.mcp_connected,
            }

    def update_runtime_config(self, updates: dict[str, Any], persist: bool = True) -> dict[str, Any]:
        if not isinstance(updates, dict):
            raise ValueError("Expected JSON object")
        known_slugs = {m["slug"] for m in self.available_models}

        def validate_model(val: Any, field_name: str) -> str:
            if not isinstance(val, str) or not MODEL_SLUG_RE.fullmatch(val) or is_virtual_orchestrator_slug(val, self.cfg):
                raise ValueError(f"Invalid {field_name}: {val!r}")
            if known_slugs and val not in known_slugs:
                raise ValueError(f"Unknown {field_name}: {val!r}")
            return val

        with self.config_lock:
            new_cfg = copy.deepcopy(self.cfg)
            if "planner_model" in updates and updates["planner_model"] is not None:
                new_cfg["planner_model"] = validate_model(updates["planner_model"], "planner_model")
            if "executor_model" in updates and updates["executor_model"] is not None:
                new_cfg["executor_model"] = validate_model(updates["executor_model"], "executor_model")
            if "audio_model" in updates and updates["audio_model"] is not None:
                new_cfg["audio_model"] = validate_model(updates["audio_model"], "audio_model")
            pe = updates.get("planner_effort_mode", updates.get("planner_effort"))
            if pe is not None:
                if pe != "follow_client" and pe not in VALID_EFFORTS:
                    raise ValueError(f"Invalid planner_effort_mode: {pe!r}")
                new_cfg["planner_effort_mode"] = pe
            ee = updates.get("executor_reasoning_effort", updates.get("executor_effort"))
            if ee is not None:
                if ee not in VALID_EFFORTS:
                    raise ValueError(f"Invalid executor_reasoning_effort: {ee!r}")
                new_cfg["executor_reasoning_effort"] = ee
            if "cache_mode" in updates and updates["cache_mode"] is not None:
                if updates["cache_mode"] not in ("strict_prefix", "gate_tools"):
                    raise ValueError(f"Invalid cache_mode: {updates['cache_mode']!r}")
                new_cfg["cache_mode"] = updates["cache_mode"]
            if "review_interval" in updates and updates["review_interval"] is not None:
                ri = updates["review_interval"]
                if type(ri) is not int or ri < 0 or ri > 200:
                    raise ValueError(f"Invalid review_interval: {ri!r}")
                new_cfg["review_interval"] = ri
            if "error_escalation_threshold" in updates and updates["error_escalation_threshold"] is not None:
                et = updates["error_escalation_threshold"]
                if type(et) is not int or et < 1 or et > 20:
                    raise ValueError(f"Invalid error_escalation_threshold: {et!r}")
                new_cfg["error_escalation_threshold"] = et
            if "picker_menu" in updates and updates["picker_menu"] is not None:
                pm_in = updates["picker_menu"]
                if not isinstance(pm_in, dict):
                    raise ValueError("Invalid picker_menu: expected object")
                pm_merged = normalize_picker_menu(new_cfg)
                if "include_single_side_switches" in pm_in and pm_in["include_single_side_switches"] is not None:
                    val_ss = pm_in["include_single_side_switches"]
                    if type(val_ss) is not bool:
                        raise ValueError("Invalid picker_menu.include_single_side_switches: expected boolean")
                    pm_merged["include_planner_switches"] = val_ss
                    pm_merged["include_executor_switches"] = val_ss
                for bk in (
                    "enabled",
                    "include_planner_switches",
                    "include_executor_switches",
                    "include_pair_matrix",
                    "persist_single_side_selection",
                ):
                    if bk in pm_in and pm_in[bk] is not None:
                        if type(pm_in[bk]) is not bool:
                            raise ValueError(f"Invalid picker_menu.{bk}: expected boolean")
                        pm_merged[bk] = pm_in[bk]
                if "group_mode" in pm_in and pm_in["group_mode"] is not None:
                    gm = pm_in["group_mode"]
                    if gm not in PICKER_GROUP_MODES:
                        raise ValueError(f"Invalid picker_menu.group_mode: {gm!r}")
                    pm_merged["group_mode"] = gm
                for lk in ("planner_candidates", "executor_candidates"):
                    if lk in pm_in and pm_in[lk] is not None:
                        raw_list = pm_in[lk]
                        if not isinstance(raw_list, list):
                            raise ValueError(f"Invalid picker_menu.{lk}: expected list")
                        deduped: list[str] = []
                        for item in raw_list:
                            valid_item = validate_model(item, f"picker_menu.{lk}")
                            if valid_item not in deduped:
                                deduped.append(valid_item)
                        pm_merged[lk] = deduped
                new_cfg["picker_menu"] = pm_merged

            self.cfg.clear()
            self.cfg.update(new_cfg)
            new_pairs = model_pairs(self.cfg)
            with self.state_machine._lock:
                self.state_machine.cfg = self.cfg
                self.state_machine.model_pairs = new_pairs

            if persist and self.config_path and not self.config_path.is_symlink():
                to_save = {k: v for k, v in self.cfg.items() if not k.startswith("_")}
                fd, tmp = tempfile.mkstemp(prefix=f".{self.config_path.name}.", dir=self.config_path.parent)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(to_save, fh, ensure_ascii=False, indent=2)
                        fh.write("\n")
                        fh.flush()
                    os.replace(tmp, self.config_path)
                finally:
                    Path(tmp).unlink(missing_ok=True)

            fb = self.cfg.get("catalog_fallback_path")
            if persist and isinstance(fb, str) and fb.strip():
                fb_path = Path(fb).expanduser()
                if fb_path.is_file() and not fb_path.is_symlink():
                    try:
                        cat_data = json.loads(fb_path.read_text(encoding="utf-8"))
                        if isinstance(cat_data, dict) and isinstance(cat_data.get("models"), list):
                            rebuilt = inject_virtual_model(cat_data["models"], self.cfg)
                            fd, tmp = tempfile.mkstemp(prefix=f".{fb_path.name}.", dir=fb_path.parent)
                            try:
                                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                                    json.dump(rebuilt, fh, ensure_ascii=False, indent=2)
                                    fh.write("\n")
                                    fh.flush()
                                os.replace(tmp, fb_path)
                            finally:
                                Path(tmp).unlink(missing_ok=True)
                    except (OSError, ValueError):
                        pass
        return self.get_public_config()

    def set_session_override(self, session_ref: str, updates: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(updates, dict):
            raise ValueError("Expected JSON object")
        known_slugs = {m["slug"] for m in self.available_models}
        with self.state_machine._lock:
            target_key = None
            if not session_ref and self.state_machine._sessions:
                target_key = next(reversed(self.state_machine._sessions))
            else:
                for k in self.state_machine._sessions:
                    h = hashlib.sha256(k.encode()).hexdigest()[:14]
                    raw_id = k.split(":", 1)[1] if ":" in k else k
                    if session_ref in (k, h, raw_id):
                        target_key = k
                        break
            if target_key is None:
                raise KeyError("Session not found")
            st = self.state_machine._sessions[target_key]
            for src_key, attr in (
                ("planner_model", "override_planner_model"),
                ("executor_model", "override_executor_model"),
            ):
                if src_key in updates:
                    val = updates[src_key] or ""
                    if val:
                        if not isinstance(val, str) or not MODEL_SLUG_RE.fullmatch(val) or is_virtual_orchestrator_slug(val, self.cfg):
                            raise ValueError(f"Invalid {src_key}: {val!r}")
                        if known_slugs and val not in known_slugs:
                            raise ValueError(f"Unknown {src_key}: {val!r}")
                    setattr(st, attr, val)
            if "planner_effort" in updates:
                val = updates["planner_effort"] or ""
                if val and val != "follow_client" and val not in VALID_EFFORTS:
                    raise ValueError(f"Invalid planner_effort: {val!r}")
                st.override_planner_effort = val
            if "executor_effort" in updates:
                val = updates["executor_effort"] or ""
                if val and val not in VALID_EFFORTS:
                    raise ValueError(f"Invalid executor_effort: {val!r}")
                st.override_executor_effort = val
            if "phase" in updates and updates["phase"]:
                ph = updates["phase"]
                if ph not in ("PLAN", "EXECUTE", "PLAN_REVIEW"):
                    raise ValueError(f"Invalid phase: {ph!r}")
                st.phase = ph
                st.plan_read_turns = st.exec_turns = st.consecutive_errors = 0
            st.updated_at = time.time()
            self.state_machine._save_state_locked()
            return {
                "session": hashlib.sha256(target_key.encode()).hexdigest()[:14],
                "phase": st.phase,
                "override_planner_model": st.override_planner_model,
                "override_planner_effort": st.override_planner_effort,
                "override_executor_model": st.override_executor_model,
                "override_executor_effort": st.override_executor_effort,
            }

    def register_handoff(self, kind: str, **data: Any) -> str:
        nonce = secrets.token_hex(8)
        with self._handoffs_lock:
            self.mcp_handoffs[nonce] = {"kind": kind, "ts": time.time(), **data}
            self.mcp_handoffs.move_to_end(nonce)
            while len(self.mcp_handoffs) > 200:
                self.mcp_handoffs.popitem(last=False)
        return nonce

    def lookup_handoff(self, nonce: str) -> dict[str, Any] | None:
        with self._handoffs_lock:
            rec = self.mcp_handoffs.get(nonce)
            return copy.deepcopy(rec) if rec else None

    def latest_handoff(self, kind: str, max_age: float = 120.0) -> dict[str, Any] | None:
        cutoff = time.time() - max_age
        with self._handoffs_lock:
            for rec in reversed(self.mcp_handoffs.values()):
                if rec.get("kind") == kind and rec.get("ts", 0.0) >= cutoff:
                    return copy.deepcopy(rec)
        return None

    def refresh_proxy(self) -> tuple[str, int] | None:
        try:
            self.proxy_addr = detect_upstream_proxy(
                self.cfg["upstream_base_url"], self.cfg.get("upstream_proxy", "auto")
            )
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError):
            pass
        return self.proxy_addr

    def log_decision(self, event: dict[str, Any]) -> None:
        self.state_machine.record_event(event)
        log_path_str = self.cfg.get("log_file", "")
        if not log_path_str:
            return
        log_path = Path(log_path_str).expanduser()
        line = json.dumps(event, ensure_ascii=False)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_lock:
                if log_path.exists() and log_path.stat().st_size + len(line.encode()) + 1 > 5 * 1024 * 1024:
                    os.replace(log_path, str(log_path) + ".1")
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        except Exception:
            pass

    def open_upstream_connection(
        self, timeout: float = 300.0
    ) -> tuple[http.client.HTTPConnection, str]:
        parsed = urllib.parse.urlparse(self.cfg["upstream_base_url"])
        scheme = parsed.scheme.lower()
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if scheme == "https" else 80)
        base_path = parsed.path.rstrip("/")

        proxy = self.proxy_addr
        if scheme == "https":
            if proxy is not None:
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    proxy[0], proxy[1], context=self.ssl_ctx, timeout=timeout
                )
                conn.set_tunnel(host, port)
            else:
                conn = http.client.HTTPSConnection(
                    host, port, context=self.ssl_ctx, timeout=timeout
                )
        else:
            if proxy is not None:
                conn = http.client.HTTPConnection(proxy[0], proxy[1], timeout=timeout)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
        return conn, base_path


class RouterHTTPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> OrchestratorRouterApp:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        # Keep stdout clean; routing decisions go to orchestrator-router.log
        return

    def _send_html(self, code: int, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()

    def _is_local_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        parsed = urllib.parse.urlparse(origin)
        return parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")

    def _send_json(self, code: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()

    def _read_body(self) -> bytes:
        # BaseHTTPRequestHandler handles Expect: 100-continue under HTTP/1.1.
        lengths = self.headers.get_all("Content-Length", [])
        transfer = self.headers.get_all("Transfer-Encoding", [])
        if len(lengths) > 1 or (lengths and transfer):
            raise ValueError("ambiguous framing")
        if lengths:
            value = lengths[0].strip()
            if not re.fullmatch(r"[0-9]+", value):
                raise ValueError("bad length")
            size = int(value)
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError("truncated body")
            return data
        if not transfer:
            return b""
        if len(transfer) != 1 or transfer[0].lower().strip() != "chunked":
            raise ValueError("unsupported transfer")
        chunks = []
        while True:
            line = self.rfile.readline(65537)
            token = line.split(b";", 1)[0].strip()
            if not line.endswith(b"\r\n") or not re.fullmatch(rb"[0-9a-fA-F]+", token):
                raise ValueError("bad chunk")
            size = int(token, 16)
            if not size:
                while True:
                    line = self.rfile.readline(65537)
                    if line == b"\r\n":
                        return b"".join(chunks)
                    if not line.endswith(b"\r\n"):
                        raise ValueError("bad trailer")
            chunk = self.rfile.read(size)
            if len(chunk) != size or self.rfile.read(2) != b"\r\n":
                raise ValueError("truncated chunk")
            chunks.append(chunk)

    def _forward_headers(self, force_identity: bool = False) -> dict[str, str]:
        out: dict[str, str] = {}
        blocked = hop_headers(self.headers) | {"expect"}
        for k, v in self.headers.items():
            if k.lower() in blocked:
                continue
            if force_identity and k.lower() == "accept-encoding":
                continue
            out[k] = v
        if force_identity:
            out["Accept-Encoding"] = "identity"
        return out

    def _upstream_request(
        self,
        method: str,
        path: str,
        body: bytes | None,
        headers: dict[str, str],
    ) -> http.client.HTTPResponse:
        conn, base_path = self.app.open_upstream_connection()
        target_path = f"{base_path}{path}" if path.startswith("/") else f"{base_path}/{path}"
        if body is not None:
            headers = dict(headers)
            headers["Content-Length"] = str(len(body))
        try:
            conn.request(method, target_path, body=body, headers=headers)
            resp = conn.getresponse()
        except Exception:
            conn.close()
            raise
        resp._router_conn = conn  # type: ignore[attr-defined]
        return resp

    @staticmethod
    def _close(resp: http.client.HTTPResponse) -> None:
        resp.close()
        conn = getattr(resp, "_router_conn", None)
        if conn:
            conn.close()

    def _read_response(self, resp: http.client.HTTPResponse) -> bytes:
        try:
            data = resp.read()
            if resp.getheader("Content-Encoding", "").lower() == "gzip":
                data = gzip.decompress(data)
            return data
        finally:
            self._close(resp)

    def _stream_upstream_response(
        self, resp: http.client.HTTPResponse, session_key: str | None = None,
        decision: RouteDecision | None = None, buffered: bytes | None = None,
        report: Callable[[str], None] | None = None,
        release_turn: Callable[[], None] | None = None,
        usage_out: dict[str, Any] | None = None,
        on_before_commit: Callable[[], None] | None = None,
    ) -> str:
        outcome = "no_completion"
        io_stage = "downstream"
        def finish(result: str) -> str:
            nonlocal report
            if report:
                report(result)
                report = None
            return result

        try:
            no_body = self.command == "HEAD" or resp.status < 200 or resp.status in (204, 304)
            encoding = resp.getheader("Content-Encoding", "").lower()
            media = resp.getheader("Content-Type", "").split(";")[0].strip().lower()
            if decision:
                outcome = ("unsupported_media" if media not in ("application/json", "text/event-stream")
                           else "unsupported_encoding" if encoding not in ("identity", "gzip", "")
                           else "no_event")
            decode = encoding == "gzip" and not no_body and (decision is not None or buffered is not None)
            blocked = hop_headers(resp.headers) | {"date", "server"}
            if decode:
                blocked.add("content-encoding")
            self.send_response(resp.status, resp.reason)
            for key, value in resp.getheaders():
                if key.lower() not in blocked:
                    self.send_header(key, value)
            length = None if decode or resp.chunked else resp.getheader("Content-Length")
            if buffered is not None:
                length = str(len(buffered))
            if no_body and length is not None and resp.status >= 200 and resp.status != 204:
                self.send_header("Content-Length", length)
            if not no_body:
                if length is None:
                    self.send_header("Transfer-Encoding", "chunked")
                else:
                    self.send_header("Content-Length", length)
            self.send_header("Connection", "close")
            self.end_headers()
            if no_body:
                return finish("no_body")

            valid = 200 <= resp.status < 300
            completed = False
            saw_output = False

            def observe(payload: bytes) -> None:
                nonlocal valid, completed, saw_output, outcome
                if not decision or not valid:
                    return
                if payload == b"[DONE]":
                    completed |= saw_output
                    return
                try:
                    event = json.loads(payload)
                except ValueError:
                    valid = False
                    return
                if not isinstance(event, dict):
                    valid = False
                    return
                outcome = "no_completion"
                if event.get("type") in ("response.failed", "error") or event.get("error") or event.get("status") == "failed":
                    valid = False
                    return
                response = event.get("response") or event
                output = response.get("output") if isinstance(response, dict) else None
                if isinstance(response, dict) and response.get("status") in {"failed", "incomplete", "cancelled"}:
                    valid = False
                    return
                kind = event.get("type")
                if kind in {"response.incomplete", "response.cancelled"}:
                    valid = False
                    return
                saw_output |= kind == "response.output_item.done"
                is_done_event = kind in {"response.completed", "response.done"} or (
                    media == "application/json" and isinstance(output, list)
                    and response.get("status") in {None, "completed"}
                )
                completed |= is_done_event
                if is_done_event and isinstance(response, dict) and isinstance(response.get("usage"), dict):
                    u = response["usage"]
                    inp = u.get("input_tokens")
                    det = u.get("input_tokens_details") if isinstance(u.get("input_tokens_details"), dict) else {}
                    cac = det.get("cached_tokens")
                    out_tok = u.get("output_tokens")
                    if usage_out is not None:
                        if type(inp) is int:
                            usage_out["input_tokens"] = inp
                        if type(cac) is int:
                            usage_out["cached_tokens"] = cac
                        if type(out_tok) is int:
                            usage_out["output_tokens"] = out_tok
                        if type(inp) is int and inp > 0 and type(cac) is int:
                            usage_out["cache_hit_pct"] = round(100.0 * cac / inp, 1)
                    if type(inp) is int and inp > 0 and type(cac) is int:
                        decision.pending.input_tokens += inp
                        decision.pending.cached_tokens += cac
                        decision.pending.usage_turns += 1
                items = output if isinstance(output, list) else [event.get("item")]
                for item in items:
                    if isinstance(item, dict) and item.get("type") == "reasoning" and isinstance(item.get("id"), str):
                        owners = decision.pending.reasoning_models
                        owners[item["id"]] = decision.target_model
                        if len(owners) > 500:
                            decision.pending.reasoning_models = dict(list(owners.items())[-250:])
                        if session_key:
                            self.app.state_machine.record_reasoning_owner(
                                session_key, item["id"], decision.target_model
                            )

            def send(data: bytes) -> None:
                if not data:
                    return
                if length is None:
                    self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
                else:
                    self.wfile.write(data)
                self.wfile.flush()

            def commit() -> None:
                nonlocal decision, outcome
                if completed and valid and decision:
                    if on_before_commit:
                        on_before_commit()
                    if session_key:
                        self.app.state_machine.commit(session_key, decision)
                    outcome = "committed" if session_key else "anonymous"
                    decision = None
                    if release_turn:
                        release_turn()

            if buffered is not None:
                if media == "application/json":
                    observe(buffered)
                commit()
                finish(outcome if valid else "unsuccessful")
                send(buffered)
            else:
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if decode else None
                sse_buf = bytearray()
                event_data: list[bytes] = []
                while True:
                    io_stage = "upstream"
                    raw = resp.read1(16384)
                    if decoder:
                        data = decoder.decompress(raw) if raw else decoder.flush()
                    else:
                        data = raw
                    # Codex's upstream can deliver SSE under another media type.
                    # Only structured data fields can advance the state.
                    if decision and valid and encoding in ("", "gzip", "identity"):
                        sse_buf.extend(data)
                        if not raw and sse_buf:
                            sse_buf.extend(b"\n")
                        while b"\n" in sse_buf:
                            idx = sse_buf.index(b"\n")
                            line = bytes(sse_buf[:idx])
                            del sse_buf[:idx + 1]
                            line = line.rstrip(b"\r")
                            if line.startswith(b"data:"):
                                chunk_data = line[5:].removeprefix(b" ")
                                event_data.append(chunk_data)
                                if len(event_data) == 1:
                                    single = chunk_data.strip()
                                    if single == b"[DONE]":
                                        observe(single)
                                        event_data.clear()
                                    elif single.startswith(b"{") and single.endswith(b"}"):
                                        try:
                                            parsed_ev = json.loads(single)
                                        except ValueError:
                                            parsed_ev = None
                                        if isinstance(parsed_ev, dict):
                                            observe(single)
                                            event_data.clear()
                            elif not line and event_data:
                                observe(b"\n".join(event_data).strip())
                                event_data.clear()
                        if not raw and event_data:
                            observe(b"\n".join(event_data).strip())
                        if len(sse_buf) + sum(map(len, event_data)) > 8 * 1024 * 1024:
                            valid = False
                            sse_buf.clear()
                            event_data.clear()
                        # The client can close the HTTP connection immediately
                        # after it receives response.completed. Commit before
                        # forwarding that event, without waiting for HTTP EOF.
                        commit()
                    io_stage = "downstream"
                    send(data)
                    if not raw:
                        break
                if resp.length or (decoder and not decoder.eof):
                    io_stage = "upstream"
                    raise http.client.IncompleteRead(b"")
            if length is None:
                finish(outcome if valid else "unsuccessful")
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            return finish(outcome if valid else "unsuccessful")
        except (OSError, http.client.HTTPException, EOFError, zlib.error):
            self.close_connection = True
            return finish(outcome if outcome in {"committed", "anonymous"} else f"{io_stage}_interrupted")
        finally:
            self._close(resp)

    def do_HEAD(self) -> None:
        self._passthrough("HEAD")

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            self._send_html(200, render_dashboard_html())
            return

        if parsed.path == "/api/config":
            self._send_json(200, self.app.get_public_config())
            return

        if parsed.path == "/api/cache-stats":
            self._send_json(200, self.app.state_machine.get_cache_stats())
            return

        if parsed.path == "/mcp":
            self.send_response(405)
            self.send_header("Allow", "POST, DELETE")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return

        if parsed.path == "/hook/phase":
            qs = urllib.parse.parse_qs(parsed.query)
            sid = (qs.get("session_id") or [""])[0].strip()
            st = self.app.state_machine.lookup_session_for_hook(sid)
            if st is None:
                self._send_json(200, {"managed": False, "phase": None})
            else:
                self._send_json(
                    200,
                    {
                        "managed": True,
                        "phase": st.phase,
                        "direct_mode": st.phase == "DIRECT",
                        "target_model": st.last_model,
                        "updated_at": st.updated_at,
                    },
                )
            return

        if parsed.path == "/health":
            self._send_json(
                200,
                {
                    "status": "ok",
                    "virtual_model": self.app.cfg["virtual_model_slug"],
                    "planner_model": self.app.cfg["planner_model"],
                    "executor_model": self.app.cfg["executor_model"],
                    "model_pairs": self.app.state_machine.model_pairs,
                    "mcp_connected": self.app.mcp_connected,
                    "mcp_endpoint": f"http://{self.app.cfg['host']}:{self.app.cfg['port']}/mcp",
                    "upstream": self.app.cfg["upstream_base_url"],
                    "proxy": (
                        f"{self.app.proxy_addr[0]}:{self.app.proxy_addr[1]}"
                        if self.app.proxy_addr
                        else "direct"
                    ),
                },
            )
            return

        if parsed.path == "/status":
            with self.app.state_machine._lock:
                sessions = len(self.app.state_machine._sessions)
                session_summary = [
                    {
                        "session": hashlib.sha256(k.encode()).hexdigest()[:14],
                        "phase": st.phase,
                        "direct_mode": st.phase == "DIRECT",
                        "target_model": st.last_model,
                        "exec_turns": st.exec_turns,
                        "override_planner_model": st.override_planner_model,
                        "override_planner_effort": st.override_planner_effort,
                        "override_executor_model": st.override_executor_model,
                        "override_executor_effort": st.override_executor_effort,
                        "input_tokens": st.input_tokens,
                        "cached_tokens": st.cached_tokens,
                        "cache_hit_pct": round(100.0 * st.cached_tokens / st.input_tokens, 1) if st.input_tokens > 0 else None,
                    }
                    for k, st in self.app.state_machine._sessions.items()
                ]
                events = list(self.app.state_machine.recent_events)
            cache_stats = self.app.state_machine.get_cache_stats()
            self._send_json(
                200,
                {
                    "status": "ok",
                    "virtual_model": self.app.cfg["virtual_model_slug"],
                    "planner_model": self.app.cfg["planner_model"],
                    "planner_effort_mode": self.app.cfg.get("planner_effort_mode", "follow_client"),
                    "executor_model": self.app.cfg["executor_model"],
                    "executor_reasoning_effort": self.app.cfg.get("executor_reasoning_effort", "medium"),
                    "cache_mode": self.app.cfg.get("cache_mode", "strict_prefix"),
                    "model_pairs": self.app.state_machine.model_pairs,
                    "mcp_connected": self.app.mcp_connected,
                    "active_sessions": sessions,
                    "sessions": session_summary,
                    "cache_summary": {
                        "total_turns_with_usage": cache_stats["total_turns_with_usage"],
                        "total_input_tokens": cache_stats["total_input_tokens"],
                        "total_cached_tokens": cache_stats["total_cached_tokens"],
                        "overall_hit_pct": cache_stats["overall_hit_pct"],
                    },
                    "recent_decisions": events,
                },
            )
            return

        if parsed.path == "/models" or parsed.path.endswith("/models"):
            self._handle_models()
            return

        self._passthrough("GET")

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/mcp":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        self.do_POST()

    def _handle_mcp_rpc(self, req: Any) -> dict[str, Any] | None:
        if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        has_id = "id" in req
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        if not isinstance(method, str):
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid Request"}} if has_id else None
        if not has_id:
            return None
        if method == "initialize":
            self.app.mcp_connected = True
            pv = params.get("protocolVersion") if isinstance(params.get("protocolVersion"), str) else "2025-03-26"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": pv,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "codex-orchestrator", "version": "4.0.0"},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            self.app.mcp_connected = True
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
        if method == "tools/call":
            self.app.mcp_connected = True
            name = params.get("name")
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            if name == "exit_plan_mode":
                plan = args.get("plan")
                if not isinstance(plan, str) or not plan.strip():
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": "Error: 'plan' must be a non-empty string."}],
                            "isError": True,
                        },
                    }
                clean = plan.strip()
                nid = self.app.register_handoff("exit_plan_mode", plan=clean)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{
                            "type": "text",
                            "text": (
                                f"[ORCHESTRATOR_HANDOFF:EXIT_PLAN_MODE id={nid}]\n"
                                f"[execute mode] Plan mode is now OFF. Plan accepted ({len(clean)} chars). "
                                "End this tool step now without edits; the configured execution model "
                                "will carry out this plan step by step on the immediate next turn."
                            ),
                        }],
                        "isError": False,
                    },
                }
            if name == "request_plan_review":
                report = args.get("report")
                if not isinstance(report, str) or not report.strip():
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": "Error: 'report' must be a non-empty string."}],
                            "isError": True,
                        },
                    }
                reason = args.get("reason")
                if reason not in ALLOWED_REVIEW_REASONS:
                    reason = "needs_decision"
                clean_report = report.strip()
                nid = self.app.register_handoff("request_plan_review", reason=reason, report=clean_report)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{
                            "type": "text",
                            "text": (
                                f"[ORCHESTRATOR_HANDOFF:PLAN_REVIEW id={nid} reason={reason}]\n"
                                "[plan review] Plan mode is now ON. Handing back to the configured planning model "
                                "for read-only review on the immediate next turn. Stop editing now."
                            ),
                        }],
                        "isError": False,
                    },
                }
            if name == "get_orchestrator_status":
                pub = self.app.get_public_config()
                stats = self.app.state_machine.get_cache_stats()
                with self.app.state_machine._lock:
                    session_list = [
                        {
                            "session": hashlib.sha256(k.encode()).hexdigest()[:14],
                            "phase": st.phase,
                            "direct_mode": st.phase == "DIRECT",
                            "target_model": st.last_model,
                            "exec_turns": st.exec_turns,
                            "override_planner_model": st.override_planner_model,
                            "override_planner_effort": st.override_planner_effort,
                            "override_executor_model": st.override_executor_model,
                            "override_executor_effort": st.override_executor_effort,
                        }
                        for k, st in self.app.state_machine._sessions.items()
                    ]
                summary = {
                    "planner_model": pub["planner_model"],
                    "planner_effort_mode": pub["planner_effort_mode"],
                    "executor_model": pub["executor_model"],
                    "executor_reasoning_effort": pub["executor_reasoning_effort"],
                    "cache_mode": pub["cache_mode"],
                    "review_interval": pub["review_interval"],
                    "same_model_same_effort_passthrough": True,
                    "picker_menu": pub["picker_menu"],
                    "sessions": session_list,
                    "available_models": [
                        {"slug": m["slug"], "display_name": m["display_name"], "supported_efforts": m["supported_efforts"]}
                        for m in pub["available_models"]
                    ],
                    "cache_stats": {
                        "overall_hit_pct": stats["overall_hit_pct"],
                        "total_cached_tokens": stats["total_cached_tokens"],
                        "total_input_tokens": stats["total_input_tokens"],
                        "total_turns_with_usage": stats["total_turns_with_usage"],
                    },
                }
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(summary, ensure_ascii=False, indent=2)}],
                        "isError": False,
                    },
                }
            if name == "configure_orchestrator":
                scope = args.get("scope") or "global"
                try:
                    if scope == "session":
                        sid = str(args.get("session_id") or "")
                        res = self.app.set_session_override(sid, args)
                    else:
                        res = self.app.update_runtime_config(args, persist=True)
                        res = {
                            "scope": "global",
                            "planner_model": res["planner_model"],
                            "planner_effort_mode": res["planner_effort_mode"],
                            "executor_model": res["executor_model"],
                            "executor_reasoning_effort": res["executor_reasoning_effort"],
                            "cache_mode": res["cache_mode"],
                            "review_interval": res["review_interval"],
                            "picker_menu": res["picker_menu"],
                        }
                except (ValueError, KeyError) as exc:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True},
                    }
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                        "isError": False,
                    },
                }
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown tool: {name}"}}
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    def _handle_mcp_post(self, raw_body: bytes) -> None:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            return
        if isinstance(payload, list):
            if not payload:
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
                return
            responses = [r for r in (self._handle_mcp_rpc(item) for item in payload) if r is not None]
            if not responses:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            self._send_json(200, responses)
            return
        resp = self._handle_mcp_rpc(payload)
        if resp is None:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        self._send_json(200, resp)

    def do_POST(self) -> None:
        try:
            raw_body = self._read_body()
        except (ValueError, OverflowError, MemoryError):
            self._send_json(400, {"error": "Invalid request body framing"})
            return
        parsed = urllib.parse.urlparse(self.path)
        if self.command == "POST" and parsed.path == "/mcp":
            self._handle_mcp_post(raw_body)
            return
        if self.command == "POST" and parsed.path in ("/api/config", "/api/session/override"):
            if not self._is_local_origin():
                self._send_json(403, {"error": "Forbidden cross-origin request"})
                return
            try:
                data = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"error": "Invalid JSON body"})
                return
            try:
                if parsed.path == "/api/config":
                    self._send_json(200, self.app.update_runtime_config(data, persist=True))
                else:
                    sid = str(data.get("session") or data.get("session_id") or "")
                    self._send_json(200, self.app.set_session_override(sid, data))
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except KeyError as exc:
                self._send_json(404, {"error": str(exc)})
            return
        if self.command != "POST":
            self._passthrough(self.command, raw_body)
            return
        if parsed.path.endswith("/responses") or parsed.path.endswith("/responses/compact"):
            try:
                body_json = json.loads(raw_body.decode("utf-8"))
            except Exception:
                body_json = None

            if (
                isinstance(body_json, dict)
                and isinstance(body_json.get("model"), str)
                and resolve_virtual_model_pair(body_json["model"], self.app.cfg, self.app.state_machine.model_pairs) is not None
            ):
                self._handle_orchestrator_responses(body_json, parsed.path.endswith("/responses/compact"))
                return

        self._passthrough("POST", raw_body)

    do_PUT = do_PATCH = do_POST

    def _handle_models(self) -> None:
        headers = {k: v for k, v in self._forward_headers(True).items() if k.lower() != "if-none-match"}
        try:
            resp = self._upstream_request("GET", self.path, None, headers)
            if resp.status != 200 and resp.status < 500:
                try:
                    self._stream_upstream_response(resp)
                except (OSError, http.client.HTTPException):
                    self.close_connection = True
                return
            if resp.status == 200:
                raw = self._read_response(resp)
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = None
                if isinstance(data, dict) and isinstance(data.get("models"), list):
                    self.app.update_supported_efforts(data["models"])
                    self._send_json(200, inject_virtual_model(data["models"], self.app.cfg))
                else:
                    self._send_json(502, {"error": "Invalid upstream catalog"})
                return
            self._close(resp)
        except (OSError, http.client.HTTPException, EOFError, zlib.error):
            self.app.refresh_proxy()

        fallback = self.app.cfg.get("catalog_fallback_path")
        if fallback:
            try:
                data = json.loads(Path(fallback).expanduser().read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("models"), list):
                    self.app.update_supported_efforts(data["models"])
                    self._send_json(200, inject_virtual_model(data["models"], self.app.cfg))
                    return
            except (OSError, ValueError):
                pass
        self._send_json(502, {"error": "Model catalog unavailable"})

    def _handle_orchestrator_responses(self, body: dict, compact: bool) -> None:
        machine = self.app.state_machine
        key = machine.extract_session_key(body, self.headers)
        lock = machine.turn_locks[hash(key) % len(machine.turn_locks)] if key else threading.Lock()
        with contextlib.ExitStack() as turn:
            turn.enter_context(lock)
            decision = machine.decide(key, body, compact, app=self.app)
            headers = self._forward_headers(force_identity=True)
            retried = False
            stripped = 0
            buffered = None
            usage_info: dict[str, Any] = {}
            def log_result(status: int, stream: str) -> None:
                self.app.log_decision({
                    "ts": datetime.datetime.now().isoformat(timespec="seconds"),
                    "session": hashlib.sha256(key.encode()).hexdigest()[:14] if key else None,
                    "phase": decision.phase,
                    "target_model": decision.target_model,
                    "virtual_model": body["model"],
                    "effort": decision.effort if decision.effort in VALID_EFFORTS else None,
                    "reason": decision.reason,
                    "stripped_reasoning": stripped,
                    "retried": retried,
                    "status": status,
                    "stream": stream,
                    "input_tokens": usage_info.get("input_tokens"),
                    "cached_tokens": usage_info.get("cached_tokens"),
                    "cache_hit_pct": usage_info.get("cache_hit_pct"),
                    "output_tokens": usage_info.get("output_tokens"),
                })

            def before_commit() -> None:
                if retried and isinstance(body.get("input"), list):
                    for item in body["input"]:
                        if isinstance(item, dict) and item.get("type") == "reasoning" and isinstance(item.get("id"), str):
                            rid = item["id"]
                            if rid not in decision.pending.tombstoned_reasoning:
                                decision.pending.tombstoned_reasoning.append(rid)
                            decision.pending.reasoning_models.pop(rid, None)
                    if len(decision.pending.tombstoned_reasoning) > 500:
                        decision.pending.tombstoned_reasoning = decision.pending.tombstoned_reasoning[-500:]
                if decision.persist_config_update:
                    try:
                        self.app.update_runtime_config(decision.persist_config_update, persist=True)
                    except ValueError:
                        pass

            try:
                while True:
                    out, stripped = machine.prepare(body, decision, strip_all=retried, app=self.app)
                    payload = json.dumps(out, ensure_ascii=False).encode()
                    resp = self._upstream_request("POST", self.path, payload, headers)
                    if resp.status != 400:
                        break
                    error = self._read_response(resp)
                    if retried or not re.search(rb"encrypted_content|previous_response_id", error, re.I):
                        buffered = error
                        break
                    retried = True
                if resp.getheader("Content-Type", "").split(";")[0].strip().lower() == "application/json" and buffered is None and resp.status not in (204, 304):
                    buffered = self._read_response(resp)
            except (OSError, http.client.HTTPException, EOFError, zlib.error, ValueError):
                self.app.refresh_proxy()
                log_result(502, "upstream_error")
                self._send_json(502, {"error": {"message": "Upstream connection failed"}})
                return

            self._stream_upstream_response(resp, key, decision, buffered,
                                           lambda result: log_result(resp.status, result),
                                           turn.close, usage_out=usage_info,
                                           on_before_commit=before_commit)

    def _passthrough(self, method: str, body: bytes | None = None) -> None:
        headers = self._forward_headers(force_identity=False)
        try:
            resp = self._upstream_request(method, self.path, body, headers)
        except Exception:
            self.app.refresh_proxy()
            self._send_json(502, {"error": {"message": "Upstream connection failed"}})
            return
        try:
            self._stream_upstream_response(resp)
        except (OSError, http.client.HTTPException):
            self.close_connection = True


def create_server(cfg: dict[str, Any]) -> ThreadingHTTPServer:
    if cfg["host"] != "127.0.0.1":
        raise ValueError("router may only bind 127.0.0.1")
    server = ThreadingHTTPServer((cfg["host"], int(cfg["port"])), RouterHTTPHandler)
    server.daemon_threads = True
    server.app = OrchestratorRouterApp(cfg)  # type: ignore[attr-defined]
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="Codex Orchestrator Local Router")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--upstream")
    parser.add_argument("--proxy")
    parser.add_argument("--catalog-fallback")
    parser.add_argument("--log-file")
    args = parser.parse_args()

    cfg_path = Path(args.config).resolve()
    cfg = load_config(cfg_path)
    cfg["_config_path"] = str(cfg_path)
    if args.host:
        cfg["host"] = args.host
    if args.port is not None:
        cfg["port"] = args.port
    if args.upstream:
        cfg["upstream_base_url"] = args.upstream
    if args.proxy:
        cfg["upstream_proxy"] = args.proxy
    if args.catalog_fallback:
        cfg["catalog_fallback_path"] = args.catalog_fallback
    if args.log_file:
        cfg["log_file"] = args.log_file

    server = create_server(cfg)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
