#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PROJECT_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)
if [[ -n "${PYTHON_BIN:-}" ]] && ! \
    "$PYTHON_BIN" -c 'print("PYTHON_EXECUTABLE_OK")' </dev/null >/dev/null 2>&1; then
    unset PYTHON_BIN
fi

if [[ -z "${PYTHON_BIN:-}" ]] && [[ -x "$PROJECT_ROOT/.venv/bin/python" ]] && \
    "$PROJECT_ROOT/.venv/bin/python" -c 'print("PYTHON_EXECUTABLE_OK")' </dev/null >/dev/null 2>&1; then
    PYTHON_BIN="$PROJECT_ROOT/.venv/bin/python"
elif [[ -z "${PYTHON_BIN:-}" ]]; then
    PYTHON_BIN=$(command -v python3)
fi

cd "$PROJECT_ROOT"
source "$SCRIPT_DIR/_tcms_report_args.bash"
run_api_tests tests/test_resolve_case.py "$@"
