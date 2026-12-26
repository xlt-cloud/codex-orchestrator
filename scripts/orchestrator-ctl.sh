#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

ROUTER_SCRIPT="${REPO_ROOT}/router/orchestrator_router.py"
ROUTER_CONFIG="${REPO_ROOT}/router/router_config.json"

CODEX_HOME="${HOME}/.codex"
NO_LAUNCHD=0
SUBCMD=""

LABEL="com.local.codex-orchestrator-router"
PLIST_PATH="${HOME}/Library/LaunchAgents/${LABEL}.plist"

usage() {
  cat <<'EOF'
Usage:
  orchestrator-ctl.sh [--codex-home <dir>] [--no-launchd] <command>

Commands:
  enable         Sync catalog, configure orchestrator_local, then start router
  disable        Restore previous provider and model, then stop local router
  status         Show daemon health, recent routing decisions, and active Codex provider
  logs           Show the last 30 lines of the router log
  sync-catalog   Rebuild orchestrator_catalog.json from models_cache.json
  start          Start the local router daemon
  stop           Stop the local router daemon
  restart        Restart the local router daemon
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
    -h|--help)
      usage
      exit 0
      ;;
    enable|disable|status|logs|sync-catalog|start|stop|restart)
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
slug = cfg["virtual_model_slug"]
provider = dict(name="Orchestrator Local Router (ChatGPT Plus)",
                base_url=f"http://127.0.0.1:{cfg['port']}", wire_api="responses",
                requires_openai_auth=True, supports_websockets=False)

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
if mode == "restart":
    if old == local and (not isinstance(block, dict) or block.get("base_url") != provider["base_url"]):
        raise SystemExit("Configured provider URL differs from the router endpoint; run disable, then enable")
    sys.exit(0)

prev = json.loads(state.read_text()) if state.is_file() else {}
if not prev and legacy.is_file():
    prev["model_provider"] = legacy.read_text().strip() or None
remove_created_provider = False
if mode == "enable":
    if old != local:
        prev = {"model_provider": old, "model_catalog_json": data.get("model_catalog_json")}
    if old_model and old_model != slug and (old != local or not prev.get("model")):
        prev["model"] = old_model
    changes = {"model_provider": local, "model_catalog_json": catalog}
    if block is None:
        prev["created_provider"] = True
        prev["created_provider_config"] = provider
    elif any(block.get(k) != v for k, v in provider.items() if k != "name"):
        raise SystemExit("Existing orchestrator_local provider conflicts with router settings")
else:
    changes = {}
    if old == local:
        changes["model_provider"] = prev.get("model_provider")
    if data.get("model_catalog_json") == catalog:
        changes["model_catalog_json"] = prev.get("model_catalog_json")
    if old_model == slug:
        changes["model"] = prev.get("model") or cfg["planner_model"]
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
        remove_block = remove_created_provider and obj == {"model_providers": {local: {}}}
        if remove_block:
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
parsed = tomllib.loads(updated)
if any(parsed.get(k) != v for k, v in changes.items()):
    raise SystemExit("Invalid top-level router configuration")
if mode == "enable" and parsed["model_providers"][local]["base_url"] != provider["base_url"]:
    raise SystemExit("Invalid router endpoint")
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

enable_snapshot() {
  "${PYTHON_BIN}" - "$1" "$2" "${CONFIG_TOML}" "${CATALOG_JSON}" \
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
  if (cmd_sync_catalog && cmd_config && cmd_start); then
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
  cmd_config
  cmd_stop
}

cmd_status() {
  "${PYTHON_BIN}" - "${CONFIG_TOML}" "${HEALTH_URL}" "${STATUS_URL}" <<'PY'
import json, sys, tomllib, urllib.request
from pathlib import Path

cfg_path = Path(sys.argv[1])
health_url, status_url = sys.argv[2], sys.argv[3]

if cfg_path.is_file():
    cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    print(f"config.toml -> model={cfg.get('model')!r}, model_provider={cfg.get('model_provider')!r}, model_catalog_json={cfg.get('model_catalog_json')!r}")
else:
    print(f"config.toml not found at {cfg_path}")

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(health_url, timeout=2) as r:
        print("health:", json.loads(r.read().decode("utf-8")))
    with opener.open(status_url, timeout=2) as r:
        st = json.loads(r.read().decode("utf-8"))
        print(f"active_sessions: {st.get('active_sessions')}, recent_decisions: {len(st.get('recent_decisions', []))}")
        for ev in st.get("recent_decisions", [])[-10:]:
            print(" ", ev)
except Exception as exc:
    raise SystemExit(f"router unreachable at {health_url}")
PY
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
  logs) cmd_logs ;;
esac
