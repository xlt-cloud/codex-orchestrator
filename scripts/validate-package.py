#!/usr/bin/env python3
"""Validate the plan-execute-orchestrator skill and Codex configuration package."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "skills" / "plan-execute-orchestrator"
CODEX_DIR = ROOT / "codex-config"
ROUTER_DIR = ROOT / "router"
SCRIPTS_DIR = ROOT / "scripts"

VALID_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"}
VALID_SANDBOXES = {"read-only", "workspace-write", "danger-full-access"}


def extract_frontmatter(text: str) -> tuple[str, str]:
    """Return (frontmatter, body) from a SKILL.md document."""
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, flags=re.DOTALL)
    if not match:
        raise ValueError("SKILL.md must start with YAML frontmatter delimited by '---'")
    return match.group(1), match.group(2)


def extract_scalar_or_block(frontmatter: str, key: str) -> str:
    """Extract a top-level YAML scalar or folded/literal block value without PyYAML."""
    lines = frontmatter.splitlines()
    for idx, line in enumerate(lines):
        m = re.match(rf"^{re.escape(key)}:\s*(.*)$", line)
        if not m:
            continue
        raw = m.group(1).strip()
        if raw in {">-", ">", "|-", "|"}:
            collected: list[str] = []
            for sub in lines[idx + 1 :]:
                if re.match(r"^\s+\S", sub) or sub.strip() == "":
                    if sub.strip():
                        collected.append(sub.strip())
                else:
                    break
            return " ".join(collected).strip()
        if (raw.startswith('"') and raw.endswith('"')) or (
            raw.startswith("'") and raw.endswith("'")
        ):
            return raw[1:-1]
        return raw
    raise ValueError(f"Missing required frontmatter key: {key}")


def check_required_files(errors: list[str]) -> None:
    expected = [
        ROOT / "README.md",
        SKILL_DIR / "SKILL.md",
        SKILL_DIR / "agents" / "openai.yaml",
        SKILL_DIR / "references" / "plan-contract.md",
        SKILL_DIR / "references" / "parallel-orchestration.md",
        SKILL_DIR / "references" / "chatgpt-fallback-mode.md",
        SKILL_DIR / "assets" / "handoff-plan-template.md",
        SKILL_DIR / "assets" / "plan-review-template.md",
        CODEX_DIR / "agents" / "executor.toml",
        CODEX_DIR / "agents" / "researcher.toml",
        CODEX_DIR / "agents" / "verifier.toml",
        CODEX_DIR / "config.snippet.toml",
        CODEX_DIR / "AGENTS.orchestrator.snippet.md",
        ROUTER_DIR / "router_config.json",
        ROUTER_DIR / "orchestrator_router.py",
        ROUTER_DIR / "dashboard_ui.py",
        ROUTER_DIR / "plan_mode_guard.py",
        ROUTER_DIR / "test_orchestrator_router.py",
        SCRIPTS_DIR / "install-codex.sh",
        SCRIPTS_DIR / "orchestrator-ctl.sh",
        SCRIPTS_DIR / "package-chatgpt-skill.sh",
        SCRIPTS_DIR / "validate-package.py",
    ]
    for path in expected:
        if not path.is_file():
            errors.append(f"Missing required file: {path.relative_to(ROOT)}")


def check_skill(errors: list[str]) -> None:
    skill_md = SKILL_DIR / "SKILL.md"
    if not skill_md.is_file():
        return
    content = skill_md.read_text(encoding="utf-8")
    try:
        fm, body = extract_frontmatter(content)
    except ValueError as exc:
        errors.append(str(exc))
        return

    try:
        name = extract_scalar_or_block(fm, "name")
        if name != SKILL_DIR.name:
            errors.append(f"SKILL.md name '{name}' must match folder '{SKILL_DIR.name}'")
        if not re.match(r"^[a-z0-9-]+$", name) or len(name) > 64:
            errors.append(f"Invalid SKILL.md name '{name}'")
    except ValueError as exc:
        errors.append(str(exc))

    try:
        desc = extract_scalar_or_block(fm, "description")
        if not desc:
            errors.append("SKILL.md description must not be empty")
        elif len(desc) > 1024:
            errors.append(f"SKILL.md description length {len(desc)} exceeds 1024 chars")
    except ValueError as exc:
        errors.append(str(exc))

    # Keep archived files inside the skill directory, even when the source is linked.
    for source in (SKILL_DIR, *SKILL_DIR.rglob("*")):
        if source.is_symlink():
            errors.append(f"Unexpected symlink in skill: {source.relative_to(ROOT)}")

    # Verify all markdown links inside SKILL.md stay self-contained and resolve.
    for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", body):
        if target.startswith(("http://", "https://", "#")):
            continue
        relative = Path(target.partition("#")[0])
        if ".." in relative.parts or relative.is_absolute():
            errors.append(f"SKILL.md link escapes skill directory: {target}")
            continue
        resolved = (SKILL_DIR / relative).resolve()
        if not resolved.is_relative_to(SKILL_DIR.resolve()):
            errors.append(f"SKILL.md link escapes skill directory: {target}")
        elif not resolved.is_file():
            errors.append(f"SKILL.md broken relative link: {target}")

    openai_yaml = SKILL_DIR / "agents" / "openai.yaml"
    if openai_yaml.is_file():
        yaml_text = openai_yaml.read_text(encoding="utf-8")
        for key in ("interface:", "display_name:", "short_description:", "default_prompt:"):
            if key not in yaml_text:
                errors.append(f"agents/openai.yaml missing key: {key}")


def check_toml_configs(errors: list[str]) -> None:
    snippet = CODEX_DIR / "config.snippet.toml"
    if snippet.is_file():
        try:
            data = tomllib.loads(snippet.read_text(encoding="utf-8"))
            if "agents" not in data or not isinstance(data["agents"], dict):
                errors.append("config.snippet.toml must define an [agents] table")
        except tomllib.TOMLDecodeError as exc:
            errors.append(f"Invalid TOML in config.snippet.toml: {exc}")

    for stem in ("executor", "researcher", "verifier"):
        path = CODEX_DIR / "agents" / f"{stem}.toml"
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            errors.append(f"Invalid TOML in {path.name}: {exc}")
            continue

        if data.get("name") != stem:
            errors.append(f"{path.name}: 'name' must equal '{stem}'")
        for req in ("description", "developer_instructions"):
            val = data.get(req)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{path.name}: '{req}' must be a non-empty string")
        effort = data.get("model_reasoning_effort")
        if effort not in VALID_EFFORTS:
            errors.append(f"{path.name}: invalid model_reasoning_effort '{effort}'")
        sandbox = data.get("sandbox_mode")
        if sandbox not in VALID_SANDBOXES:
            errors.append(f"{path.name}: invalid sandbox_mode '{sandbox}'")


def check_shell_scripts(errors: list[str]) -> None:
    for script_name in ("install-codex.sh", "package-chatgpt-skill.sh", "orchestrator-ctl.sh"):
        script = SCRIPTS_DIR / script_name
        if not script.is_file():
            continue
        res = subprocess.run(
            ["bash", "-n", str(script)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            errors.append(f"bash -n failed for {script_name}: {res.stderr.strip()}")


def check_router_files(errors: list[str]) -> None:
    cfg_path = ROUTER_DIR / "router_config.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(cfg, dict):
                raise ValueError("expected a JSON object")
            required = {
                "host": "127.0.0.1", "virtual_model_slug": "orchestrator",
                "virtual_model_display_name": "Orchestrator (编排器)",
            }
            for key, expected in required.items():
                if cfg.get(key) != expected:
                    errors.append(f"router_config.json: expected {key}={expected!r}")
            pairs = cfg.get("model_pairs", {})
            for key in ("planner_model", "executor_model"):
                val = cfg.get(key)
                if not isinstance(val, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", val) or val == cfg.get("virtual_model_slug") or val in pairs:
                    errors.append(f"router_config.json: invalid {key}")
            if cfg.get("planner_effort_mode", "follow_client") not in ("follow_client", *VALID_EFFORTS):
                errors.append("router_config.json: invalid planner_effort_mode")
            if cfg.get("executor_reasoning_effort") not in VALID_EFFORTS:
                errors.append("router_config.json: invalid executor_reasoning_effort")
            if cfg.get("cache_mode", "strict_prefix") not in ("strict_prefix", "gate_tools"):
                errors.append("router_config.json: invalid cache_mode")
            if not isinstance(pairs, dict) or any(
                not re.fullmatch(r"orchestrator-[a-z0-9-]+", slug)
                or not isinstance(pair, list) or len(pair) != 2
                or any(not isinstance(model, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", model)
                       or model == cfg.get("virtual_model_slug") or model in pairs for model in pair)
                for slug, pair in pairs.items()
            ):
                errors.append("router_config.json: invalid model_pairs")
            if not isinstance(cfg.get("audio_model"), str) or not cfg["audio_model"].strip():
                errors.append("router_config.json: missing audio_model")
            for key in ("error_escalation_threshold", "port"):
                if type(cfg.get(key)) is not int or cfg[key] <= 0:
                    errors.append(f"router_config.json: invalid {key}")
            for key in ("max_plan_read_turns", "review_interval"):
                if type(cfg.get(key)) is not int or cfg[key] < 0:
                    errors.append(f"router_config.json: invalid {key}")
            if type(cfg.get("port")) is int and cfg["port"] > 65535:
                errors.append("router_config.json: invalid port")
            for key in ("catalog_fallback_path", "log_file", "upstream_base_url",
                        "virtual_model_description", "upstream_proxy"):
                if not isinstance(cfg.get(key), str) or not cfg[key].strip():
                    errors.append(f"router_config.json: expected non-empty {key}")
            if cfg.get("planner_default_reasoning_effort") not in VALID_EFFORTS:
                errors.append("router_config.json: invalid planner_default_reasoning_effort")
            pm = cfg.get("picker_menu")
            if pm is not None:
                if not isinstance(pm, dict):
                    errors.append("router_config.json: picker_menu must be an object")
                else:
                    for bk in (
                        "enabled",
                        "include_planner_switches",
                        "include_executor_switches",
                        "include_single_side_switches",
                        "include_pair_matrix",
                        "persist_single_side_selection",
                    ):
                        if bk in pm and type(pm[bk]) is not bool:
                            errors.append(f"router_config.json: picker_menu.{bk} must be boolean")
                    if pm.get("group_mode", "experiments") not in ("experiments", "main"):
                        errors.append("router_config.json: invalid picker_menu.group_mode")
                    for lk in ("planner_candidates", "executor_candidates"):
                        cands = pm.get(lk, [])
                        if not isinstance(cands, list) or any(
                            not isinstance(item, str)
                            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", item)
                            or item == cfg.get("virtual_model_slug")
                            or item in pairs
                            for item in cands
                        ):
                            errors.append(f"router_config.json: invalid picker_menu.{lk}")
            if isinstance(cfg.get("upstream_base_url"), str):
                url = urlsplit(cfg["upstream_base_url"])
                if url.scheme not in ("http", "https") or not url.hostname:
                    errors.append("router_config.json: upstream_base_url must be an HTTP(S) URL")
        except ValueError as exc:
            errors.append(f"Invalid JSON in router_config.json: {exc}")

    for py_name in ("orchestrator_router.py", "dashboard_ui.py", "plan_mode_guard.py", "test_orchestrator_router.py"):
        py_file = ROUTER_DIR / py_name
        if not py_file.is_file():
            continue
        try:
            compile(py_file.read_bytes(), str(py_file), "exec")
        except SyntaxError as exc:
            errors.append(f"Compilation failed for {py_name}: {exc}")


def check_v4_contract(errors: list[str]) -> None:
    for path in (SKILL_DIR / "SKILL.md", SKILL_DIR / "references/plan-contract.md",
                 CODEX_DIR / "AGENTS.orchestrator.snippet.md", ROOT / "README.md"):
        if not path.is_file():
            continue
        content = path.read_text(encoding="utf-8")
        for term in ("Orchestrator (编排器)", "exit_plan_mode", "request_plan_review",
                     "configure_orchestrator", "Re-plan if:", "executor", "researcher", "verifier", "只读"):
            if term not in content:
                errors.append(f"{path.name}: missing {term}")
    for name in ("orchestrator-ctl.sh", "install-codex.sh"):
        script = SCRIPTS_DIR / name
        if not script.is_file():
            continue
        text = script.read_text()
        for term in ("os.replace(", "tomllib.loads(", ".bak.", "tempfile"):
            if term not in text:
                errors.append(f"{name}: missing {term}")
        for match in re.finditer(r"<<'(PY[A-Z]*)'\n(.*?)^\1$", text, re.M | re.S):
            try:
                compile(match[2], name, "exec")
            except SyntaxError as exc:
                errors.append(f"{name}: invalid embedded Python: {exc}")
    tests = ROUTER_DIR / "test_orchestrator_router.py"
    if tests.is_file():
        try:
            tree = ast.parse(tests.read_text())
        except SyntaxError:
            return  # check_router_files reports syntax errors separately
        cases = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        for name in (
            "test_model_pair_catalog_and_routes",
            "test_mcp_streamable_http_protocol",
            "test_mcp_exit_plan_mode_and_request_plan_review_lifecycle",
            "test_prefix_cache_stability_across_phases_and_models",
            "test_400_retry_tombstones_prevent_cache_oscillation",
            "test_compaction_reattaches_active_plan",
            "test_cache_usage_telemetry_and_stats_api",
            "test_free_model_selection_api_and_mcp_configure",
            "test_plan_mode_unlimited_reads_and_no_handoff_on_write",
            "test_phase_tool_gating_code_mode_and_flat_tools",
            "test_user_interrupts_execution_triggers_plan_review",
            "test_effort_clamping_and_ultra_logging",
            "test_state_persistence_across_router_restart",
            "test_single_line_sse_commit_before_blank_line",
            "test_plan_mode_guard_hook",
            "test_protocol_only_recent_assistant_lines",
            "test_retry_is_one_transition",
            "test_failed_requests_never_commit",
            "test_audio_locks_planner",
            "test_compact_and_cold_start_cleanup",
            "test_sse_tail_json_and_gzip_ownership",
            "test_models_cache_and_auth",
            "test_enable_disable_without_provider",
            "test_codex_picker_menu_switches_and_matrix",
        ):
            if name not in cases:
                errors.append(f"Missing regression: {name}")


def main() -> int:
    errors: list[str] = []
    check_required_files(errors)
    check_skill(errors)
    check_toml_configs(errors)
    check_shell_scripts(errors)
    check_router_files(errors)
    check_v4_contract(errors)

    agents_snippet = CODEX_DIR / "AGENTS.orchestrator.snippet.md"
    if agents_snippet.is_file():
        snippet_text = agents_snippet.read_text(encoding="utf-8")
        for marker in (
            "<!-- BEGIN plan-execute-orchestrator -->",
            "<!-- END plan-execute-orchestrator -->",
        ):
            if snippet_text.count(marker) != 1:
                errors.append(f"AGENTS.orchestrator.snippet.md missing marker: {marker}")

    if errors:
        print("VALIDATION FAILED:")
        for err in errors:
            print(f"  - {err}")
        return 1

    print("VALIDATION PASSED:")
    print("  - All required files present")
    print("  - SKILL.md frontmatter, length limits, and relative links valid")
    print("  - agents/openai.yaml keys present")
    print("  - Codex agent TOMLs and config.snippet.toml parsed and verified")
    print("  - Shell syntax and embedded Python compiled")
    print("  - v4 prefix-cache, free model selection, MCP/hook contract and regression coverage checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
