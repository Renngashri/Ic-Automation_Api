#!/usr/bin/env bash

set -u

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PROJECT_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)
cd "$PROJECT_ROOT" || exit 1

PYTHON_BIN=${PYTHON_BIN:-"$PROJECT_ROOT/.venv/bin/python"}

printf 'Running IC automation scripts from: %s\n' "$PROJECT_ROOT"
source "$SCRIPT_DIR/_tcms_report_args.bash"
run_api_tests tests/test_Delete_case.py "$@"
