#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PROJECT_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)
PYTHON_BIN=${PYTHON_BIN:-"$PROJECT_ROOT/.venv/bin/python"}

cd "$PROJECT_ROOT"
export RUN_SETTINGS_USERS=1
source "$SCRIPT_DIR/_tcms_report_args.bash"
run_api_tests tests/test_Settings_Users.py "$@"
