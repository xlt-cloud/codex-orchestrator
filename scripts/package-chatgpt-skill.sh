#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
OUTPUT_ZIP="${REPO_ROOT}/dist/plan-execute-orchestrator-chatgpt-skill.zip"

usage() {
  cat <<'EOF'
Usage:
  package-chatgpt-skill.sh [--output <path>]
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --output)
      [ "$#" -ge 2 ] || { echo "Error: --output requires a value" >&2; exit 1; }
      OUTPUT_ZIP="$2"
      shift 2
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

python3 "${SCRIPT_DIR}/validate-package.py"

OUTPUT_DIR="$(dirname "${OUTPUT_ZIP}")"
mkdir -p "${OUTPUT_DIR}"
ABS_OUTPUT_DIR="$(cd "${OUTPUT_DIR}" && pwd)"
ABS_OUTPUT_ZIP="${ABS_OUTPUT_DIR}/$(basename "${OUTPUT_ZIP}")"

ARCHIVE_TMP="$(mktemp -d "${ABS_OUTPUT_DIR}/.orchestrator-skill.XXXXXX")"
trap 'rm -rf -- "${ARCHIVE_TMP}"' EXIT
trap 'exit 1' HUP INT TERM
ARCHIVE_STAGE="${ARCHIVE_TMP}/skill.zip"

(
  cd "${REPO_ROOT}/skills"
  zip -r "${ARCHIVE_STAGE}" "plan-execute-orchestrator" \
    -x "*/.DS_Store" "*/__MACOSX/*" "*/__pycache__/*" "*.pyc" "*.bak.*" "*.tmp" "*~" "*/.orchestrator-skill.*/*"
)

unzip -tq "${ARCHIVE_STAGE}"
python3 -c 'import os, sys; os.replace(*sys.argv[1:])' "${ARCHIVE_STAGE}" "${ABS_OUTPUT_ZIP}"
echo "Packaged ChatGPT Skill zip: ${ABS_OUTPUT_ZIP}"
unzip -l "${ABS_OUTPUT_ZIP}"
