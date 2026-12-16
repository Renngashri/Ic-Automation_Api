#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PROJECT_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)
PYTHON_BIN=${PYTHON_BIN:-python3}

cd "$PROJECT_ROOT"
export RUN_SETTINGS_USERS=1
exec "$PYTHON_BIN" -m pytest tests/test_Settings_Users.py --run-live -v --tb=short --swagger-html=reports/All_Modules.html "$@"
