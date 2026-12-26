#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

SCOPE=""
TARGET_DIR=""
EXECUTOR_MODEL=""
RESEARCHER_MODEL=""
VERIFIER_MODEL=""
ENABLE_AUTO_TRIGGER=0
DISABLE_AUTO_TRIGGER=0
APPLY_AGENTS_CONFIG=0
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage:
  install-codex.sh --scope <user|project> [options]

Options:
  --scope <user|project>       Install to ~/.agents + ~/.codex (user) or <target>/.agents + <target>/.codex (project)
  --target <dir>               Target repository directory (required when --scope project)
  --executor-model <slug>      Optional model slug to pin in executor.toml
  --researcher-model <slug>    Optional model slug to pin in researcher.toml
  --verifier-model <slug>      Optional model slug to pin in verifier.toml
  --enable-auto-trigger        Safely insert/update the orchestrator auto-trigger block in AGENTS.md (creates .bak backup)
  --disable-auto-trigger       Safely remove only the orchestrator block from AGENTS.md without touching agents/*.toml
  --apply-agents-config        Safely append [agents] snippet to existing config.toml if missing (creates .bak backup)
  --dry-run                    Print planned actions without writing files
  -h, --help                   Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --scope)
      [ "$#" -ge 2 ] || { echo "Error: --scope requires a value" >&2; exit 1; }
      SCOPE="$2"
      shift 2
      ;;
    --target)
      [ "$#" -ge 2 ] || { echo "Error: --target requires a value" >&2; exit 1; }
      TARGET_DIR="$2"
      shift 2
      ;;
    --executor-model)
      [ "$#" -ge 2 ] || { echo "Error: --executor-model requires a value" >&2; exit 1; }
      EXECUTOR_MODEL="$2"
      shift 2
      ;;
    --researcher-model)
      [ "$#" -ge 2 ] || { echo "Error: --researcher-model requires a value" >&2; exit 1; }
      RESEARCHER_MODEL="$2"
      shift 2
      ;;
    --verifier-model)
      [ "$#" -ge 2 ] || { echo "Error: --verifier-model requires a value" >&2; exit 1; }
      VERIFIER_MODEL="$2"
      shift 2
      ;;
    --enable-auto-trigger)
      ENABLE_AUTO_TRIGGER=1
      shift
      ;;
    --disable-auto-trigger)
      DISABLE_AUTO_TRIGGER=1
      shift
      ;;
    --apply-agents-config)
      APPLY_AGENTS_CONFIG=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [ "${SCOPE}" != "user" ] && [ "${SCOPE}" != "project" ]; then
  echo "Error: --scope must be 'user' or 'project'" >&2
  usage >&2
  exit 1
fi

if [ "${ENABLE_AUTO_TRIGGER}" -eq 1 ] && [ "${DISABLE_AUTO_TRIGGER}" -eq 1 ]; then
  echo "Error: --enable-auto-trigger and --disable-auto-trigger cannot be used together" >&2
  exit 1
fi

if [ "${SCOPE}" = "user" ]; then
  BASE_DIR="${HOME}"
else
  if [ -z "${TARGET_DIR}" ]; then
    echo "Error: --target <dir> is required when --scope project" >&2
    exit 1
  fi
  if [ "${DRY_RUN}" -eq 0 ]; then
    mkdir -p "${TARGET_DIR}"
    BASE_DIR="$(cd "${TARGET_DIR}" && pwd)"
  else
    BASE_DIR="${TARGET_DIR}"
  fi
fi

SKILL_SRC="${REPO_ROOT}/skills/plan-execute-orchestrator"
SKILL_DEST="${BASE_DIR}/.agents/skills/plan-execute-orchestrator"
AGENTS_SRC="${REPO_ROOT}/codex-config/agents"
AGENTS_DEST="${BASE_DIR}/.codex/agents"
CONFIG_SNIPPET="${REPO_ROOT}/codex-config/config.snippet.toml"
CONFIG_DEST="${BASE_DIR}/.codex/config.toml"
AGENTS_MD_SNIPPET="${REPO_ROOT}/codex-config/AGENTS.orchestrator.snippet.md"

if [ "${SCOPE}" = "user" ]; then
  AGENTS_MD_DEST="${BASE_DIR}/.codex/AGENTS.md"
else
  AGENTS_MD_DEST="${BASE_DIR}/AGENTS.md"
fi

update_install_config() {
  python3 - "$1" "${CONFIG_DEST}" "${CONFIG_SNIPPET}" "${AGENTS_MD_DEST}" \
    "${AGENTS_MD_SNIPPET}" "${APPLY_AGENTS_CONFIG}" "${ENABLE_AUTO_TRIGGER}" \
    "${BASE_DIR}" "${SKILL_SRC}" "${SKILL_DEST}" "${AGENTS_SRC}" "${AGENTS_DEST}" \
    "${EXECUTOR_MODEL}" "${RESEARCHER_MODEL}" "${VERIFIER_MODEL}" <<'PYCODE'
import datetime
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import tomllib
from pathlib import Path

mode, cfg, cfg_src, agents, agents_src = sys.argv[1:6]
cfg, cfg_src, agents, agents_src = map(Path, (cfg, cfg_src, agents, agents_src))
apply_agents, enable_trigger = (value == "1" for value in sys.argv[6:8])
base, skill_src, skill_dest, agents_src_dir, agents_dest = map(Path, sys.argv[8:13])
requested_models = dict(zip(("executor", "researcher", "verifier"), sys.argv[13:]))

def check_parent_dirs(path):
    if not path.is_relative_to(base):
        return
    for parent in path.relative_to(base).parents:
        if parent == Path("."):
            break
        parent = base / parent
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise ValueError(f"Expected a regular directory: {parent}")

def read_regular(path):
    check_parent_dirs(path)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Expected a regular file: {path}")
    return path.read_bytes() if path.is_file() else None

def parse_toml(data, path):
    if data is None:
        raise ValueError(f"Missing TOML: {path}")
    try:
        return tomllib.loads(data.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError(f"Invalid TOML: {path}") from None

def write_atomic(path, data, original):
    check_parent_dirs(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600 if original is None else stat.S_IMODE(path.stat().st_mode)
    fd, scratch = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        if read_regular(path) != original:
            raise ValueError(f"File changed during install: {path}")
        if original is not None:
            now = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = path.with_name(f"{path.name}.bak.{now}-{time.time_ns()}")
            shutil.copy2(path, backup)
            print(f"Backed up {path.name} to: {backup}")
        os.replace(scratch, path)
    finally:
        Path(scratch).unlink(missing_ok=True)

def find_block(data, path):
    begin = b"<!-- BEGIN plan-execute-orchestrator -->"
    end = b"<!-- END plan-execute-orchestrator -->"
    markers = []
    offset = 0
    for line in data.splitlines(keepends=True):
        if line.rstrip(b"\r\n") in (begin, end):
            markers.append((line.rstrip(b"\r\n"), offset, offset + len(line)))
        offset += len(line)
    if markers:
        if [kind for kind, _, _ in markers] != [begin, end]:
            raise ValueError(f"Incomplete or duplicate orchestrator markers in {path}")
        return markers[0][1], markers[1][2]
    return None

def update_block(original, path, snippet):
    data = original or b""
    span = find_block(data, path)
    if snippet is not None:
        snippet_span = find_block(snippet, agents_src)
        if snippet_span != (0, len(snippet)):
            raise ValueError(f"Expected one complete orchestrator block in {agents_src}")
        if b"\r\n" in data:
            snippet = snippet.replace(b"\n", b"\r\n")
    if span:
        return data[:span[0]] + (snippet or b"") + data[span[1]:]
    if snippet is None:
        return data
    newline = b"\r\n" if b"\r\n" in data else b"\n"
    separator = b"" if not data or data.endswith(newline) else newline
    return data + separator + snippet

def plan_artifacts():
    edits = []
    if skill_src.is_symlink() or not (skill_src / "SKILL.md").is_file():
        raise ValueError(f"Expected a skill directory with SKILL.md: {skill_src}")
    for source in sorted(skill_src.rglob("*")):
        if source.is_symlink():
            raise ValueError(f"Unexpected symlink in skill source: {source}")
        if source.is_dir():
            continue
        path = skill_dest / source.relative_to(skill_src)
        original = read_regular(path)
        data = read_regular(source)
        if data != original:
            edits.append((path, data, original))

    for role, model in requested_models.items():
        source = agents_src_dir / f"{role}.toml"
        path = agents_dest / source.name
        data = read_regular(source)
        parse_toml(data, source)
        original = read_regular(path)
        if original is not None:
            current = parse_toml(original, path)
            if not model:
                model = current.get("model", "")
            if not isinstance(model, str):
                raise ValueError(f"Expected a string model in {path}")
        if model:
            replacement = f"model = {json.dumps(model, ensure_ascii=False)}"
            template = data.decode("utf-8")
            updated, count = re.subn(
                r"(?m)^[ \t]*#?[ \t]*model[ \t]*=.*$",
                lambda _: replacement, template, count=1,
            )
            if not count:
                updated = replacement + "\n" + template
            data = updated.encode("utf-8")
            if parse_toml(data, source).get("model") != model:
                raise ValueError(f"Could not apply model to {source}")
        if data != original:
            edits.append((path, data, original))
    return edits

def main():
    edits = [] if mode == "disable" else plan_artifacts()
    if mode == "install":
        original = read_regular(cfg)
        if original is None:
            data = cfg_src.read_bytes()
            parse_toml(data, cfg_src)
            edits.append((cfg, data, original))
        elif apply_agents:
            if "agents" not in parse_toml(original, cfg):
                snippet = cfg_src.read_bytes()
                parse_toml(snippet, cfg_src)
                data = original + b"\n\n" + snippet
                parse_toml(data, cfg)
                edits.append((cfg, data, original))
            else:
                print(f"[agents] already exists in {cfg}; leaving config.toml untouched.")
        else:
            print(f"Existing config preserved: {cfg}")
    if enable_trigger or mode == "disable":
        original = read_regular(agents)
        snippet = agents_src.read_bytes().replace(b"\r\n", b"\n") if mode == "install" else None
        data = update_block(original, agents, snippet)
        if data != (original or b""):
            edits.append((agents, data, original))

    for path, data, original in edits:
        write_atomic(path, data, original)
        print(f"Updated {path}")

try:
    main()
except (OSError, ValueError) as exc:
    sys.exit(f"Error: {exc}")
PYCODE
}

if [ "${DISABLE_AUTO_TRIGGER}" -eq 1 ]; then
  if [ "${DRY_RUN}" -eq 1 ]; then
    echo "[DRY-RUN] Scope: ${SCOPE}"
    echo "[DRY-RUN] Would remove orchestrator auto-trigger block from: ${AGENTS_MD_DEST} (agents/*.toml untouched)"
    exit 0
  fi
  update_install_config disable
  exit 0
fi

if [ "${DRY_RUN}" -eq 1 ]; then
  echo "[DRY-RUN] Scope: ${SCOPE}"
  echo "[DRY-RUN] Would install skill to: ${SKILL_DEST}"
  echo "[DRY-RUN] Would install agents to: ${AGENTS_DEST}/{executor,researcher,verifier}.toml"
  [ -n "${EXECUTOR_MODEL}" ] && echo "[DRY-RUN] Would set executor model: ${EXECUTOR_MODEL}"
  [ -n "${RESEARCHER_MODEL}" ] && echo "[DRY-RUN] Would set researcher model: ${RESEARCHER_MODEL}"
  [ -n "${VERIFIER_MODEL}" ] && echo "[DRY-RUN] Would set verifier model: ${VERIFIER_MODEL}"
  if [ "${ENABLE_AUTO_TRIGGER}" -eq 1 ]; then
    echo "[DRY-RUN] Would enable orchestrator auto-trigger block in: ${AGENTS_MD_DEST}"
  fi
  if [ -f "${CONFIG_DEST}" ]; then
    if [ "${APPLY_AGENTS_CONFIG}" -eq 1 ]; then
      echo "[DRY-RUN] Would safely append [agents] snippet to ${CONFIG_DEST} if missing (with .bak backup)"
    else
      echo "[DRY-RUN] Existing config.toml found at ${CONFIG_DEST}; would NOT overwrite"
    fi
  else
    echo "[DRY-RUN] Would create ${CONFIG_DEST} from config.snippet.toml"
  fi
  exit 0
fi

update_install_config install

echo "Installed skill to: ${SKILL_DEST}"
echo "Installed agent configs to: ${AGENTS_DEST}"
