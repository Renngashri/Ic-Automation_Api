#!/usr/bin/env bash

set -u

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PROJECT_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)
cd "$PROJECT_ROOT" || exit 1

PYTHON_BIN=${PYTHON_BIN:-python3}
PYTEST_ARGS=("$@")

printf 'Running IC automation scripts from: %s\n' "$PROJECT_ROOT"
"$PYTHON_BIN" -m pytest tests/test_Delete_case.py --run-live -v --tb=short --swagger-html=reports/All_Modules.html "${PYTEST_ARGS[@]}"
