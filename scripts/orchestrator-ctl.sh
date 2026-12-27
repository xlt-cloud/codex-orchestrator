#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

ROUTER_SCRIPT="${REPO_ROOT}/router/orchestrator_router.py"
ROUTER_CONFIG="${REPO_ROOT}/router/router_config.json"

CODEX_HOME="${HOME}/.codex"
NO_LAUNCHD=0
SUBCMD=""
SET_PLANNER=""
SET_PLANNER_EFFORT=""
SET_EXECUTOR=""
SET_EXECUTOR_EFFORT=""
SET_REVIEW_INTERVAL=""
SET_CACHE_MODE=""
UI_NO_OPEN=0

LABEL="com.local.codex-orchestrator-router"
PLIST_PATH="${HOME}/Library/LaunchAgents/${LABEL}.plist"

usage() {
  cat <<'EOF'
Usage:
  orchestrator-ctl.sh [--codex-home <dir>] [--no-launchd] <command>

Commands:
  enable         Sync catalog, configure orchestrator_local, then start router
  disable        Restore previous provider and model, then stop local router
  status         Show daemon health, active models, cache hit rate, and recent decisions
  models         List available models and current Planner -> Executor pairing
  set            Hot-switch planner/executor models, efforts, review-interval, or cache-mode
  cache-stats    Show real-time prompt cache hit rate telemetry
  ui             Print and open the local Web Control Panel (http://127.0.0.1:<port>/)
  logs           Show the last 30 lines of the router log
  sync-catalog   Rebuild orchestrator_catalog.json from models_cache.json
  start          Start the local router daemon
  stop           Stop the local router daemon
  restart        Restart the local router daemon

Set Options (for 'set'):
  --planner <slug>           Set thinking/planning model
  --planner-effort <effort>  Set planner effort ('follow_client' or low/medium/high/xhigh/max/ultra)
  --executor <slug>          Set execution model
  --executor-effort <effort> Set executor effort (low/medium/high/xhigh/max)
  --review-interval <n>      Execution turns before scheduled PLAN_REVIEW (0 disables)
  --cache-mode <mode>        'strict_prefix' (default) or 'gate_tools'
  --no-open                  For 'ui': print URL without launching browser
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --codex-home)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != --* ]] || { echo "Error: --codex-home requires a value" >&2; exit 1; }
      CODEX_HOME="$2"
      NO_LAUNCHD=1
      shift 2
      ;;
    --no-launchd)
      NO_LAUNCHD=1
      shift
      ;;
    --no-open)
      UI_NO_OPEN=1
      shift
      ;;
    --planner)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != --* ]] || { echo "Error: --planner requires a value" >&2; exit 1; }
      SET_PLANNER="$2"
      shift 2
      ;;
    --planner-effort)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != --* ]] || { echo "Error: --planner-effort requires a value" >&2; exit 1; }
      SET_PLANNER_EFFORT="$2"
      shift 2
      ;;
    --executor)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != --* ]] || { echo "Error: --executor requires a value" >&2; exit 1; }
      SET_EXECUTOR="$2"
      shift 2
      ;;
    --executor-effort)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != --* ]] || { echo "Error: --executor-effort requires a value" >&2; exit 1; }
      SET_EXECUTOR_EFFORT="$2"
      shift 2
      ;;
    --review-interval)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != --* ]] || { echo "Error: --review-interval requires a value" >&2; exit 1; }
      SET_REVIEW_INTERVAL="$2"
      shift 2
      ;;
    --cache-mode)
      [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != --* ]] || { echo "Error: --cache-mode requires a value" >&2; exit 1; }
      SET_CACHE_MODE="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    enable|disable|status|logs|sync-catalog|start|stop|restart|models|set|cache-stats|ui)
      [ -z "${SUBCMD}" ] || { echo "Error: specify one command" >&2; exit 1; }
      SUBCMD="$1"
      shift
      ;;
    *)
      echo "Error: Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [ -z "${SUBCMD}" ]; then
  usage >&2
  exit 1
fi

mkdir -p "${CODEX_HOME}"
CODEX_HOME="$(cd "${CODEX_HOME}" && pwd)"

CONFIG_TOML="${CODEX_HOME}/config.toml"
MODELS_CACHE="${CODEX_HOME}/models_cache.json"
CATALOG_JSON="${CODEX_HOME}/orchestrator_catalog.json"
HOOKS_JSON="${CODEX_HOME}/hooks.json"
GUARD_SCRIPT="${REPO_ROOT}/router/plan_mode_guard.py"
PID_FILE="${CODEX_HOME}/orchestrator-router.pid"
ROUTER_LOG="${CODEX_HOME}/orchestrator-router.log"
STDOUT_LOG="${CODEX_HOME}/orchestrator-router.stdout.log"
STDERR_LOG="${CODEX_HOME}/orchestrator-router.stderr.log"

PYTHON_BIN="$(command -v python3)"
ROUTER_HOST=127.0.0.1
ROUTER_PORT="$("${PYTHON_BIN}" - "${ROUTER_CONFIG}" <<'PYTHON'
import json, sys
with open(sys.argv[1]) as f:
    cfg = json.load(f)
if cfg["host"] != "127.0.0.1" or not 0 < int(cfg["port"]) <= 65535:
    raise SystemExit("Invalid local router endpoint")
print(int(cfg["port"]))
PYTHON
)"
HEALTH_URL="http://${ROUTER_HOST}:${ROUTER_PORT}/health"
STATUS_URL="http://${ROUTER_HOST}:${ROUTER_PORT}/status"

cmd_sync_catalog() {
  "${PYTHON_BIN}" - "${MODELS_CACHE}" "${ROUTER_CONFIG}" "${CATALOG_JSON}" "${ROUTER_SCRIPT}" <<'PY'
import importlib.util, json, os, sys, tempfile
from pathlib import Path

cache_path = Path(sys.argv[1])
cfg_path = Path(sys.argv[2])
out_path = Path(sys.argv[3])
router_path = Path(sys.argv[4])

spec = importlib.util.spec_from_file_location("orchestrator_router", router_path)
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)

cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
if not cache_path.is_file():
    raise SystemExit("models_cache.json is missing; open Codex to refresh its model cache")
try:
    data = json.loads(cache_path.read_text(encoding="utf-8"))
except (OSError, ValueError) as exc:
    raise SystemExit(f"Cannot read models_cache.json: {exc}") from None
if not isinstance(data, dict) or not isinstance(data.get("models"), list):
    raise SystemExit("Invalid models_cache.json layout")
models = data["models"]
if any(not isinstance(m, dict) or not isinstance(m.get("slug"), str) for m in models):
    raise SystemExit("Invalid model entry in models_cache.json")
slugs = {m["slug"] for m in models}
if not {cfg["planner_model"], cfg["executor_model"]} <= slugs:
    raise SystemExit("Missing planner or executor model in models_cache.json")
if out_path.is_symlink() or (out_path.exists() and not out_path.is_file()):
    raise SystemExit(f"Expected a regular file: {out_path}")

catalog = mod.inject_virtual_model(models, cfg)
with tempfile.NamedTemporaryFile(dir=out_path.parent, mode="w", encoding="utf-8", delete=False) as f:
    tmp = Path(f.name)
    try:
        json.dump(catalog, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.replace(tmp, out_path)
    finally:
        tmp.unlink(missing_ok=True)
print(f"Synced catalog ({len(catalog['models'])} models) to: {out_path}")
PY
}

probe() {
  "${PYTHON_BIN}" - "$1" "${ROUTER_PORT}" "${ROUTER_CONFIG}" <<'PY'
import http.client, json, socket, sys, time
action, port = sys.argv[1], int(sys.argv[2])
for _ in range(50 if action == "released" else 1):
    if action == "healthy":
        with open(sys.argv[3], encoding="utf-8") as f:
            cfg = json.load(f)
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
            c.request("GET", "/health")
            r = c.getresponse()
            data = json.loads(r.read())
            expected = {"virtual_model": cfg["virtual_model_slug"], "planner_model": cfg["planner_model"],
                        "executor_model": cfg["executor_model"], "upstream": cfg["upstream_base_url"]}
            if cfg.get("model_pairs") or (isinstance(data, dict) and "model_pairs" in data):
                expected["model_pairs"] = {
                    **cfg.get("model_pairs", {}),
                    cfg["virtual_model_slug"]: [cfg["planner_model"], cfg["executor_model"]],
                }
            sys.exit(0 if r.status == 200 and isinstance(data, dict) and data.get("status") == "ok"
                     and all(data.get(k) == v for k, v in expected.items()) else 1)
        except (OSError, ValueError, http.client.HTTPException):
            sys.exit(1)
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            sys.exit(0)
        except OSError:
            time.sleep(0.1)
sys.exit(1)
PY
}

owns_pid() {
  case "$1" in ''|*[!0-9]*|0|1) return 1 ;; esac
  local command
  command="$(ps -ww -p "$1" -o command= 2>/dev/null)" || return 1
  case "${command}" in
    *" ${ROUTER_SCRIPT} --config ${ROUTER_CONFIG} --catalog-fallback ${CATALOG_JSON} --log-file ${ROUTER_LOG}") return 0 ;;
    *) return 1 ;;
  esac
}

owns_plist() {
  "${PYTHON_BIN}" - "${PLIST_PATH}" "${LABEL}" "${ROUTER_SCRIPT}" --config "${ROUTER_CONFIG}" \
    --catalog-fallback "${CATALOG_JSON}" --log-file "${ROUTER_LOG}" <<'PY'
import plistlib, sys
from pathlib import Path

name, label, *expected = sys.argv[1:]
path = Path(name)
try:
    if path.is_symlink():
        sys.exit(1)
    job = plistlib.loads(path.read_bytes())
    sys.exit(0 if job.get("Label") == label and job.get("ProgramArguments", [])[1:] == expected else 1)
except (OSError, ValueError, TypeError, AttributeError, plistlib.InvalidFileException):
    sys.exit(1)
PY
}

router_pid() {
  if [ "${NO_LAUNCHD}" -eq 1 ]; then
    [ -f "${PID_FILE}" ] && [ ! -L "${PID_FILE}" ] && cat "${PID_FILE}"
  else
    local job
    job="$(launchctl print "gui/$(id -u)/${LABEL}" 2>/dev/null)" || return 1
    printf '%s\n' "${job}" | awk '$1 == "pid" && $2 == "=" {print $3; exit}'
  fi
}

inspect_endpoint() {
  local pid
  if pid="$(router_pid)" && owns_pid "${pid}"; then
    probe healthy && return 0
    echo "Error: running router settings or health differ from expected; check status and run restart" >&2
    return 1
  fi
  probe free || { echo "Error: router port belongs to another instance" >&2; return 1; }
}

cmd_start() {
  inspect_endpoint || return 1
  local pid created_plist=0
  if pid="$(router_pid)" && owns_pid "${pid}"; then
    echo "Router already running at ${HEALTH_URL}"
    return 0
  fi
  if [ "${NO_LAUNCHD}" -eq 1 ]; then
    if [ -L "${PID_FILE}" ] || [ -e "${PID_FILE}" ]; then
      local old_pid
      old_pid="$(router_pid)" && [[ "${old_pid}" =~ ^[1-9][0-9]+$ ]] && ! kill -0 "${old_pid}" 2>/dev/null || {
        echo "Error: refusing to replace an unrelated or invalid PID file" >&2; return 1;
      }
    fi
    nohup "${PYTHON_BIN}" "${ROUTER_SCRIPT}" \
      --config "${ROUTER_CONFIG}" --catalog-fallback "${CATALOG_JSON}" --log-file "${ROUTER_LOG}" \
      </dev/null >"${STDOUT_LOG}" 2>"${STDERR_LOG}" &
    pid="$!"
    printf '%s\n' "${pid}" > "${PID_FILE}" || { kill "${pid}" 2>/dev/null || true; return 1; }
  else
    mkdir -p "${HOME}/Library/LaunchAgents" || return 1
    if launchctl print "gui/$(id -u)/${LABEL}" >/dev/null 2>&1; then
      echo "Error: launchd label is already registered; check status and run restart" >&2
      return 1
    fi
    if [ -e "${PLIST_PATH}" ] || [ -L "${PLIST_PATH}" ]; then
      owns_plist || { echo "Error: refusing to replace an unrelated launchd plist" >&2; return 1; }
    else
      "${PYTHON_BIN}" - "${PLIST_PATH}" "${LABEL}" "${STDOUT_LOG}" "${STDERR_LOG}" \
      "${PYTHON_BIN}" "${ROUTER_SCRIPT}" --config "${ROUTER_CONFIG}" --catalog-fallback "${CATALOG_JSON}" --log-file "${ROUTER_LOG}" <<'PY' || return 1
import os, plistlib, sys, tempfile
from pathlib import Path
path, label, out, err, *argv = sys.argv[1:]
with tempfile.NamedTemporaryFile(dir=Path(path).parent, delete=False) as f:
    try:
        plistlib.dump(dict(Label=label, ProgramArguments=argv, RunAtLoad=True, KeepAlive=True,
                           StandardOutPath=out, StandardErrorPath=err), f)
        f.flush()
        os.link(f.name, path)
    finally:
        os.unlink(f.name)
PY
      created_plist=1
    fi
    if ! launchctl bootstrap "gui/$(id -u)" "${PLIST_PATH}"; then
      if [ "${created_plist}" -eq 1 ]; then
        rm -f "${PLIST_PATH}"
      fi
      return 1
    fi
  fi
  local attempts=0
  while [ "${attempts}" -lt 25 ]; do
    if pid="$(router_pid)" && owns_pid "${pid}" && probe healthy; then
      echo "Router started cleanly at ${HEALTH_URL}"
      return 0
    fi
    sleep 0.2
    attempts=$((attempts + 1))
  done
  echo "Error: Router failed to become healthy at ${HEALTH_URL}" >&2
  cmd_stop "${created_plist}" || echo "Error: could not clean up newly started router" >&2
  return 1
}

cmd_stop() {
  if [ "${NO_LAUNCHD}" -eq 1 ]; then
    [ ! -L "${PID_FILE}" ] || { echo "Refusing to follow a PID file symlink" >&2; return 1; }
    if [ -f "${PID_FILE}" ]; then
      local pid attempts=0
      pid="$(cat "${PID_FILE}")"
      case "${pid}" in ''|*[!0-9]*|0|1) echo "Invalid router PID" >&2; exit 1 ;; esac
      if kill -0 "${pid}" 2>/dev/null; then
        owns_pid "${pid}" || { echo "Refusing to stop unrelated PID" >&2; exit 1; }
        kill "${pid}" 2>/dev/null || { kill -0 "${pid}" 2>/dev/null && return 1; }
        while kill -0 "${pid}" 2>/dev/null; do
          attempts=$((attempts + 1))
          [ "${attempts}" -lt 50 ] || { echo "Router did not exit" >&2; exit 1; }
          sleep 0.1
        done
      fi
      rm -f "${PID_FILE}"
    fi
  else
    if [ -e "${PLIST_PATH}" ] || [ -L "${PLIST_PATH}" ]; then
      owns_plist || { echo "Refusing to remove an unrelated launchd plist" >&2; return 1; }
    fi
    if launchctl print "gui/$(id -u)/${LABEL}" >/dev/null 2>&1; then
      local pid
      pid="$(router_pid)" || return 1
      if [ -n "${pid}" ]; then
        owns_pid "${pid}" || { echo "Refusing to stop an unrelated launchd process" >&2; return 1; }
      else
        owns_plist || { echo "Cannot identify the stopped launchd job" >&2; return 1; }
      fi
      launchctl bootout "gui/$(id -u)/${LABEL}" || return 1
    fi
    if [ "${1:-1}" -eq 1 ]; then
      rm -f "${PLIST_PATH}" || return 1
    fi
  fi
  echo "Router stopped"
}

cmd_config() {
  "${PYTHON_BIN}" - "${SUBCMD}" "${CODEX_HOME}" "${ROUTER_CONFIG}" <<'PY'
import datetime, json, os, re, shutil, sys, tempfile, tomllib
from pathlib import Path

mode, home, router = sys.argv[1:]
home = Path(home)
cfg = json.loads(Path(router).read_text())
path = home / "config.toml"
catalog = str(home / "orchestrator_catalog.json")
state = home / "orchestrator-router.prev-state.json"
legacy = home / "orchestrator-router.prev-provider"
local = "orchestrator_local"
mcp_name = "orchestrator"
slug = cfg["virtual_model_slug"]
virtual_slugs = {slug, *cfg.get("model_pairs", {})}
def is_virtual_slug(name):
    return isinstance(name, str) and (
        name in virtual_slugs
        or name.startswith(("codex_experiment:orchestrator-", "orchestrator-think--", "orchestrator-exec--", "orchestrator-pair--"))
    )
provider = dict(name="Orchestrator Local Router (ChatGPT Plus)",
                base_url=f"http://127.0.0.1:{cfg['port']}", wire_api="responses",
                requires_openai_auth=True, supports_websockets=False)
mcp_server = dict(
    url=f"http://127.0.0.1:{cfg['port']}/mcp",
    tools={
        "exit_plan_mode": {"approval_mode": "approve"},
        "request_plan_review": {"approval_mode": "approve"},
        "get_orchestrator_status": {"approval_mode": "approve"},
        "configure_orchestrator": {"approval_mode": "approve"},
    },
)

def atomic(dest, text):
    with tempfile.NamedTemporaryFile(dir=home, delete=False, mode="w", encoding="utf-8") as f:
        tmp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            if dest.exists():
                shutil.copymode(dest, tmp)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)

def statements(text):
    # A physical line can be inside an array or a multiline string. Only inspect
    # the first line of each complete TOML statement, retaining source offsets.
    start = 0
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if start == i and (not line.strip() or line.lstrip().startswith("#")):
            start += 1
            continue
        part = "".join(lines[start:i+1])
        try:
            obj = tomllib.loads(part)
        except tomllib.TOMLDecodeError:
            continue
        yield start, i+1, part.lstrip().startswith("["), obj
        start = i+1
    if start != len(lines):
        raise SystemExit("Cannot safely locate TOML statement")

def literal(value):
    return json.dumps(value, ensure_ascii=False)

def updated_allowlist(value):
    names = json.loads(value) if isinstance(value, str) else value
    if not isinstance(names, list):
        raise SystemExit("Unsupported SKY_AUDIO_MODEL_ALLOWLIST")
    kept = [n for n in names if n != slug]
    if mode == "enable":
        kept.append(slug)
    if kept == names:
        return value
    return json.dumps(kept, separators=(",", ":")) if isinstance(value, str) else kept

for dest in (path, state):
    if dest.is_symlink() or (dest.exists() and not dest.is_file()):
        raise SystemExit(f"Expected a regular file: {dest}")
if not path.exists() and mode == "disable":
    sys.exit(0)
original = path.read_bytes().decode() if path.exists() else ""
data = tomllib.loads(original)
old = data.get("model_provider")
old_model = data.get("model")
block = data.get("model_providers", {}).get(local)
mcp_block = data.get("mcp_servers", {}).get(mcp_name)
if mode == "restart":
    if old == local and (not isinstance(block, dict) or block.get("base_url") != provider["base_url"]):
        raise SystemExit("Configured provider URL differs from the router endpoint; run disable, then enable")
    if isinstance(mcp_block, dict) and mcp_block.get("url") != mcp_server["url"]:
        raise SystemExit("Configured MCP server URL differs from the router endpoint; run disable, then enable")
    sys.exit(0)

prev = json.loads(state.read_text()) if state.is_file() else {}
if not prev and legacy.is_file():
    prev["model_provider"] = legacy.read_text().strip() or None
remove_created_provider = False
remove_created_mcp = False
if mode == "enable":
    if old != local:
        prev = {"model_provider": old, "model_catalog_json": data.get("model_catalog_json")}
    if (isinstance(old_model, str) and old_model and not is_virtual_slug(old_model)
            and (old != local or not prev.get("model"))):
        prev["model"] = old_model
    changes = {"model_provider": local, "model_catalog_json": catalog}
    if block is None:
        prev["created_provider"] = True
        prev["created_provider_config"] = provider
    elif any(block.get(k) != v for k, v in provider.items() if k != "name"):
        raise SystemExit("Existing orchestrator_local provider conflicts with router settings")
    if mcp_block is None:
        prev["created_mcp_server"] = True
        prev["created_mcp_server_config"] = mcp_server
    elif mcp_block.get("url") != mcp_server["url"]:
        raise SystemExit("Existing mcp_servers.orchestrator conflicts with router MCP endpoint")
else:
    changes = {}
    if old == local:
        changes["model_provider"] = prev.get("model_provider")
    if data.get("model_catalog_json") == catalog:
        changes["model_catalog_json"] = prev.get("model_catalog_json")
    if is_virtual_slug(old_model):
        previous_model = prev.get("model")
        if not isinstance(previous_model, str) or not previous_model or is_virtual_slug(previous_model):
            previous_model = cfg["planner_model"]
        changes["model"] = previous_model
    if prev.get("created_provider") is True and isinstance(block, dict):
        if "created_provider_config" in prev:
            remove_created_provider = block == prev["created_provider_config"]
        else:
            # Older versions only recorded ownership. Match the original
            # settings strictly, allowing the old local listening port.
            base_url = block.get("base_url")
            match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", base_url) if isinstance(base_url, str) else None
            remove_created_provider = (
                match is not None and int(match[1]) <= 65535 and block == {**provider, "base_url": base_url}
            )
    if (prev.get("created_mcp_server") is True or (prev.get("created_provider") is True and "created_mcp_server" not in prev)) and isinstance(mcp_block, dict):
        if "created_mcp_server_config" in prev:
            remove_created_mcp = mcp_block == prev["created_mcp_server_config"]
        else:
            mcp_url = mcp_block.get("url")
            m_match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/mcp", mcp_url) if isinstance(mcp_url, str) else None
            legacy_tools = {"exit_plan_mode": {"approval_mode": "approve"}, "request_plan_review": {"approval_mode": "approve"}}
            remove_created_mcp = (
                m_match is not None and int(m_match[1]) <= 65535
                and (mcp_block == {**mcp_server, "url": mcp_url} or mcp_block == {"url": mcp_url, "tools": legacy_tools})
            )
update_audio = mode == "enable" or bool(changes) or remove_created_provider

lines = original.splitlines(keepends=True)
edits = []
insert_at = 0
top = True
missing = dict(changes)
remove_block = False
audio_key = "SKY_AUDIO_MODEL_ALLOWLIST"
for start, end, header, obj in statements(original):
    if header:
        top = False
        is_local_prov = remove_created_provider and obj == {"model_providers": {local: {}}}
        is_local_mcp = remove_created_mcp and (
            obj == {"mcp_servers": {mcp_name: {}}}
            or (
                isinstance(obj.get("mcp_servers"), dict)
                and isinstance(obj["mcp_servers"].get(mcp_name), dict)
                and "tools" in obj["mcp_servers"][mcp_name]
            )
        )
        remove_block = is_local_prov or is_local_mcp
        if remove_block:
            # Also trim one preceding blank separator line if this block was appended after a blank line.
            if start > 0 and not lines[start - 1].strip() and (not edits or edits[-1][1] != start):
                edits.append((start - 1, end, ""))
            else:
                edits.append((start, end, ""))
        continue
    if remove_block:
        edits.append((start, end, ""))
        continue
    if top:
        insert_at = end
    key = next(iter(obj))
    if top and key in changes:
        value = missing.pop(key)
    elif update_audio and key == audio_key:
        value = updated_allowlist(obj[key])
    else:
        continue
    if value == obj[key]:
        continue
    # Keep whitespace, quoted keys and inline comments on ordinary assignments.
    prefix = lines[start].split("=", 1)[0] + "="
    suffix = "\n"
    if end == start + 1:
        # Only a hash following a complete value starts a TOML comment.
        line = lines[start].rstrip("\r\n")
        for i, ch in enumerate(line):
            if ch == "#":
                try:
                    tomllib.loads(line[:i])
                except tomllib.TOMLDecodeError:
                    continue
                suffix = line[len(line[:i].rstrip()):] + "\n"
                break
    replacement = prefix + " " + literal(value) + suffix if value is not None else ""
    edits.append((start, end, replacement))
add = "".join(f"{k} = {literal(v)}\n" for k, v in missing.items() if v is not None)
if add:
    if insert_at and not lines[insert_at-1].endswith("\n"):
        add = "\n" + add
    edits.append((insert_at, insert_at, add))
for start, end, replacement in sorted(edits, reverse=True):
    lines[start:end] = [replacement]
updated = "".join(lines)
if mode == "enable" and block is None:
    updated += ("" if not updated or updated.endswith("\n") else "\n") + "[model_providers.orchestrator_local]\n"
    updated += "".join(f"{k} = {literal(v)}\n" for k, v in provider.items())
if mode == "enable" and mcp_block is None:
    updated += ("" if not updated or updated.endswith("\n") else "\n") + "[mcp_servers.orchestrator]\n"
    updated += f"url = {literal(mcp_server['url'])}\n"
    for tool_name, tool_cfg in mcp_server["tools"].items():
        updated += f"\n[mcp_servers.orchestrator.tools.{tool_name}]\n"
        for k, v in tool_cfg.items():
            updated += f"{k} = {literal(v)}\n"
parsed = tomllib.loads(updated)
if any(parsed.get(k) != v for k, v in changes.items()):
    raise SystemExit("Invalid top-level router configuration")
if mode == "enable" and parsed["model_providers"][local]["base_url"] != provider["base_url"]:
    raise SystemExit("Invalid router endpoint")
if mode == "enable" and parsed["mcp_servers"][mcp_name]["url"] != mcp_server["url"]:
    raise SystemExit("Invalid MCP server endpoint")
if path.exists() and original != updated:
    backup = path.with_name(path.name + ".bak." + datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    shutil.copy2(path, backup)
    print("Backed up config.toml to:", backup, file=sys.stderr)
if mode == "enable":
    atomic(state, json.dumps(prev) + "\n")
if original != updated:
    atomic(path, updated)
if mode == "disable":
    state.unlink(missing_ok=True)
print(f"{mode}: {path}", file=sys.stderr)
PY
}

cmd_hooks() {
  "${PYTHON_BIN}" - "${SUBCMD}" "${CODEX_HOME}" "${HOOKS_JSON}" "${PYTHON_BIN}" "${GUARD_SCRIPT}" "${ROUTER_CONFIG}" <<'PY'
import datetime, json, os, shlex, shutil, sys, tempfile
from pathlib import Path

mode, home, hooks_path, py_bin, guard_script, router_cfg = sys.argv[1:]
home = Path(home)
hooks_path = Path(hooks_path)
state_path = home / "orchestrator-router.prev-state.json"

for dest in (hooks_path, state_path):
    if dest.is_symlink() or (dest.exists() and not dest.is_file()):
        raise SystemExit(f"Expected a regular file: {dest}")

cmd = f"{shlex.quote(py_bin)} {shlex.quote(guard_script)} --config {shlex.quote(router_cfg)}"
entry = {
    "matcher": "apply_patch|exec_command|Bash|exec|shell|shell_command|write_file|edit_file|delete_file|create_file|replace_file|patch_file",
    "hooks": [{"type": "command", "command": cmd}],
}

def is_our_entry(item):
    if not isinstance(item, dict):
        return False
    for h in item.get("hooks", []):
        if isinstance(h, dict) and "plan_mode_guard.py" in str(h.get("command", "")):
            return True
    return False

def atomic(dest, text):
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False, mode="w", encoding="utf-8") as f:
        tmp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            if dest.exists():
                shutil.copymode(dest, tmp)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)

original = hooks_path.read_text(encoding="utf-8") if hooks_path.exists() else ""
if original.strip():
    try:
        data = json.loads(original)
    except ValueError as exc:
        raise SystemExit(f"Invalid JSON in {hooks_path}: {exc}") from None
    if not isinstance(data, dict):
        raise SystemExit(f"Expected JSON object in {hooks_path}")
else:
    data = {}

prev = json.loads(state_path.read_text()) if state_path.is_file() else {}
if mode == "enable":
    if not hooks_path.exists():
        prev["created_hooks_file"] = True
        atomic(state_path, json.dumps(prev) + "\n")
    hooks_tbl = data.setdefault("hooks", {})
    if not isinstance(hooks_tbl, dict):
        raise SystemExit(f"Expected 'hooks' object in {hooks_path}")
    pre_list = hooks_tbl.setdefault("PreToolUse", [])
    if not isinstance(pre_list, list):
        raise SystemExit(f"Expected 'PreToolUse' list in {hooks_path}")
    cleaned = [item for item in pre_list if not is_our_entry(item)]
    cleaned.append(entry)
    hooks_tbl["PreToolUse"] = cleaned
    updated = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if updated != original:
        if hooks_path.exists():
            backup = hooks_path.with_name(hooks_path.name + ".bak." + datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
            shutil.copy2(hooks_path, backup)
        atomic(hooks_path, updated)
else:
    if not hooks_path.exists():
        sys.exit(0)
    hooks_tbl = data.get("hooks")
    if isinstance(hooks_tbl, dict) and isinstance(hooks_tbl.get("PreToolUse"), list):
        hooks_tbl["PreToolUse"] = [item for item in hooks_tbl["PreToolUse"] if not is_our_entry(item)]
        if not hooks_tbl["PreToolUse"]:
            hooks_tbl.pop("PreToolUse", None)
        if not hooks_tbl:
            data.pop("hooks", None)
    if not data and prev.get("created_hooks_file") is True:
        hooks_path.unlink(missing_ok=True)
    elif not data and not original.strip():
        hooks_path.unlink(missing_ok=True)
    else:
        updated = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        if updated != original:
            backup = hooks_path.with_name(hooks_path.name + ".bak." + datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
            shutil.copy2(hooks_path, backup)
            atomic(hooks_path, updated)
PY
}

enable_snapshot() {
  "${PYTHON_BIN}" - "$1" "$2" "${CONFIG_TOML}" "${CATALOG_JSON}" "${HOOKS_JSON}" \
    "${CODEX_HOME}/orchestrator-router.prev-state.json" <<'PY'
import datetime, os, shutil, sys, tempfile
from pathlib import Path

action, directory, *names = sys.argv[1:]
directory = Path(directory)
for name in names:
    path = Path(name)
    saved = directory / path.name
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise SystemExit(f"Expected a regular file: {path}")
    if action == "save":
        if path.exists():
            shutil.copy2(path, saved)
        continue
    if not path.exists() and not saved.exists():
        continue
    if path.exists() and saved.exists() and path.read_bytes() == saved.read_bytes():
        continue
    if path == Path(names[0]) and path.exists():
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        shutil.copy2(path, path.with_name(f"{path.name}.bak.{stamp}"))
    if not saved.exists():
        path.unlink()
    else:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
        try:
            shutil.copy2(saved, tmp)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
PY
}

cmd_enable() {
  inspect_endpoint || return 1
  local snapshot
  snapshot="$(mktemp -d "${CODEX_HOME}/.orchestrator-enable.XXXXXX")" || return 1
  if ! enable_snapshot save "${snapshot}"; then
    rm -rf "${snapshot}"
    return 1
  fi
  if (cmd_sync_catalog && cmd_config && cmd_hooks && cmd_start); then
    rm -rf "${snapshot}"
    return 0
  fi
  if enable_snapshot restore "${snapshot}"; then
    rm -rf "${snapshot}"
  else
    echo "Error: rollback failed; originals saved in ${snapshot}" >&2
  fi
  return 1
}

cmd_disable() {
  cmd_hooks
  cmd_config
  cmd_stop
}

cmd_status() {
  "${PYTHON_BIN}" - "${CONFIG_TOML}" "${HOOKS_JSON}" "${HEALTH_URL}" "${STATUS_URL}" <<'PY'
import json, sys, tomllib, urllib.request
from pathlib import Path

cfg_path, hooks_path = Path(sys.argv[1]), Path(sys.argv[2])
health_url, status_url = sys.argv[3], sys.argv[4]
mcp_url = health_url.rsplit("/", 1)[0] + "/mcp"

if cfg_path.is_file():
    cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    mcp_cfg = cfg.get("mcp_servers", {}).get("orchestrator")
    print(f"config.toml -> model={cfg.get('model')!r}, model_provider={cfg.get('model_provider')!r}, mcp_orchestrator={bool(mcp_cfg)}")
else:
    print(f"config.toml not found at {cfg_path}")

if hooks_path.is_file():
    try:
        hdata = json.loads(hooks_path.read_text(encoding="utf-8"))
        pre = hdata.get("hooks", {}).get("PreToolUse", [])
        guard_active = any("plan_mode_guard.py" in str(h.get("command", ""))
                           for item in pre if isinstance(item, dict) for h in item.get("hooks", []) if isinstance(h, dict))
        print(f"hooks.json -> PreToolUse guard={'active' if guard_active else 'inactive'}")
    except Exception:
        print("hooks.json -> invalid JSON")
else:
    print("hooks.json -> absent")

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(health_url, timeout=2) as r:
        print("health:", json.loads(r.read().decode("utf-8")))
    req = urllib.request.Request(
        mcp_url,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(req, timeout=2) as r:
        mcp_res = json.loads(r.read().decode("utf-8"))
        tools = [t.get("name") for t in mcp_res.get("result", {}).get("tools", [])]
        print("mcp tools:", tools)
    with opener.open(status_url, timeout=2) as r:
        st = json.loads(r.read().decode("utf-8"))
        cs = st.get("cache_summary", {})
        print(f"web ui: http://127.0.0.1:{health_url.split(':')[2].split('/')[0]}/")
        print(f"active pair: {st.get('planner_model')} ({st.get('planner_effort_mode')}) -> {st.get('executor_model')} ({st.get('executor_reasoning_effort')}) | cache_mode={st.get('cache_mode')}")
        print(f"cache hit rate: {cs.get('overall_hit_pct')}% ({cs.get('total_cached_tokens', 0)}/{cs.get('total_input_tokens', 0)} tokens across {cs.get('total_turns_with_usage', 0)} turns)")
        print(f"active_sessions: {st.get('active_sessions')}, recent_decisions: {len(st.get('recent_decisions', []))}")
        for ev in st.get("recent_decisions", [])[-10:]:
            print(" ", ev)
except Exception:
    raise SystemExit(f"router unreachable at {health_url}")
PY
}

cmd_models() {
  "${PYTHON_BIN}" - "${ROUTER_CONFIG}" "${MODELS_CACHE}" "http://${ROUTER_HOST}:${ROUTER_PORT}/api/config" <<'PY'
import json, sys, urllib.request
from pathlib import Path

cfg_path, cache_path, api_url = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
data = None
try:
    with opener.open(api_url, timeout=2) as r:
        data = json.loads(r.read().decode("utf-8"))
except Exception:
    pass

if data is None:
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    models = []
    if cache_path.is_file():
        raw = json.loads(cache_path.read_text(encoding="utf-8")).get("models", [])
        for m in raw:
            if isinstance(m, dict) and m.get("visibility") != "hide" and m.get("supported_in_api") is not False:
                effs = [x.get("effort") for x in m.get("supported_reasoning_levels", []) if isinstance(x, dict)]
                models.append({"slug": m["slug"], "display_name": m.get("display_name", m["slug"]), "supported_efforts": effs})
    data = {**cfg, "available_models": models}

print(f"Current: {data.get('planner_model')} ({data.get('planner_effort_mode', 'follow_client')}) -> {data.get('executor_model')} ({data.get('executor_reasoning_effort', 'medium')}) | cache_mode={data.get('cache_mode', 'strict_prefix')}")
print("Available models:")
for m in data.get("available_models", []):
    print(f"  {m.get('slug'):20s} | {str(m.get('display_name')):18s} | efforts={m.get('supported_efforts')}")
PY
}

cmd_set() {
  "${PYTHON_BIN}" - "${ROUTER_CONFIG}" "http://${ROUTER_HOST}:${ROUTER_PORT}/api/config" \
    "${SET_PLANNER}" "${SET_PLANNER_EFFORT}" "${SET_EXECUTOR}" "${SET_EXECUTOR_EFFORT}" \
    "${SET_REVIEW_INTERVAL}" "${SET_CACHE_MODE}" <<'PY'
import json, os, sys, tempfile, urllib.error, urllib.request
from pathlib import Path

cfg_path, api_url = Path(sys.argv[1]), sys.argv[2]
p_m, p_e, e_m, e_e, r_i, c_m = sys.argv[3:]
updates = {}
if p_m: updates["planner_model"] = p_m
if p_e: updates["planner_effort_mode"] = p_e
if e_m: updates["executor_model"] = e_m
if e_e: updates["executor_reasoning_effort"] = e_e
if r_i:
    try:
        updates["review_interval"] = int(r_i)
    except ValueError:
        raise SystemExit(f"Invalid --review-interval: {r_i}")
if c_m: updates["cache_mode"] = c_m
if not updates:
    raise SystemExit("Error: specify at least one option (--planner, --planner-effort, --executor, --executor-effort, --review-interval, --cache-mode)")

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    req = urllib.request.Request(
        api_url,
        data=json.dumps(updates).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(req, timeout=3) as r:
        res = json.loads(r.read().decode("utf-8"))
        print(f"Updated live: {res['planner_model']} ({res['planner_effort_mode']}) -> {res['executor_model']} ({res['executor_reasoning_effort']}) | cache_mode={res['cache_mode']} | review_interval={res['review_interval']}")
        sys.exit(0)
except urllib.error.HTTPError as exc:
    raise SystemExit(f"Error: {exc.read().decode('utf-8', errors='replace')}")
except Exception:
    pass

# Offline fallback: validate & persist to router_config.json directly
import re as _re
cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
valid_efforts = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"}
slug_re = _re.compile(r"^[a-z0-9][a-z0-9._-]*$")
virtual_slug = cfg.get("virtual_model_slug", "orchestrator")
pairs = cfg.get("model_pairs", {}) if isinstance(cfg.get("model_pairs"), dict) else {}
for m_key in ("planner_model", "executor_model"):
    if m_key in updates:
        mv = updates[m_key]
        if not isinstance(mv, str) or not slug_re.fullmatch(mv) or mv == virtual_slug or mv in pairs or mv.startswith(("orchestrator-", "codex_experiment:")):
            raise SystemExit(f"Invalid --{m_key.replace('_', '-')}: {mv!r}")
if "planner_effort_mode" in updates and updates["planner_effort_mode"] not in ("follow_client", *valid_efforts):
    raise SystemExit(f"Invalid --planner-effort: {updates['planner_effort_mode']!r}")
if "executor_reasoning_effort" in updates and updates["executor_reasoning_effort"] not in valid_efforts:
    raise SystemExit(f"Invalid --executor-effort: {updates['executor_reasoning_effort']!r}")
if "review_interval" in updates and (type(updates["review_interval"]) is not int or updates["review_interval"] < 0):
    raise SystemExit(f"Invalid --review-interval: {updates['review_interval']!r}")
if "cache_mode" in updates and updates["cache_mode"] not in ("strict_prefix", "gate_tools"):
    raise SystemExit(f"Invalid --cache-mode: {updates['cache_mode']}")
cfg.update(updates)
fd, tmp = tempfile.mkstemp(prefix=f".{cfg_path.name}.", dir=cfg_path.parent)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        fh.flush()
    os.replace(tmp, cfg_path)
finally:
    Path(tmp).unlink(missing_ok=True)
print(f"Updated offline config: {cfg['planner_model']} ({cfg.get('planner_effort_mode', 'follow_client')}) -> {cfg['executor_model']} ({cfg['executor_reasoning_effort']})")
PY
}

cmd_cache_stats() {
  "${PYTHON_BIN}" - "http://${ROUTER_HOST}:${ROUTER_PORT}/api/cache-stats" <<'PY'
import json, sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(sys.argv[1], timeout=2) as r:
        st = json.loads(r.read().decode("utf-8"))
except Exception:
    raise SystemExit(f"router unreachable at {sys.argv[1]}")
print(f"Prompt Cache Hit Rate: {st.get('overall_hit_pct')}% ({st.get('total_cached_tokens', 0)}/{st.get('total_input_tokens', 0)} tokens, {st.get('total_turns_with_usage', 0)} turns)")
if st.get("by_model"):
    print("By model:")
    for m, s in st["by_model"].items():
        print(f"  {m:20s} -> {s.get('hit_pct')}% ({s.get('cached_tokens')}/{s.get('input_tokens')}, {s.get('turns')} turns)")
if st.get("by_phase"):
    print("By phase:")
    for p, s in st["by_phase"].items():
        print(f"  {p:12s} -> {s.get('hit_pct')}% ({s.get('cached_tokens')}/{s.get('input_tokens')}, {s.get('turns')} turns)")
PY
}

cmd_ui() {
  local url="http://${ROUTER_HOST}:${ROUTER_PORT}/"
  echo "Orchestrator Web Control Panel: ${url}"
  if [ "${UI_NO_OPEN}" -eq 0 ] && command -v open >/dev/null 2>&1; then
    open "${url}" >/dev/null 2>&1 || true
  fi
}

cmd_logs() {
  if [ -f "${ROUTER_LOG}" ]; then
    tail -n 30 "${ROUTER_LOG}"
  else
    echo "No router log yet at: ${ROUTER_LOG}"
  fi
}

case "${SUBCMD}" in
  sync-catalog) cmd_sync_catalog ;;
  start) cmd_start ;;
  stop) cmd_stop ;;
  restart) cmd_config; cmd_stop; probe released || { echo "Router port still occupied" >&2; exit 1; }; cmd_start ;;
  enable) cmd_enable ;;
  disable) cmd_disable ;;
  status) cmd_status ;;
  models) cmd_models ;;
  set) cmd_set ;;
  cache-stats) cmd_cache_stats ;;
  ui) cmd_ui ;;
  logs) cmd_logs ;;
esac
