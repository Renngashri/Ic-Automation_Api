#!/usr/bin/env bash

set -u

PROJECT_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd "$PROJECT_ROOT" || exit 1

PYTHON_BIN=${PYTHON_BIN:-python3}
PYTEST_ARGS=("$@")

printf 'Running IC automation scripts from: %s\n' "$PROJECT_ROOT"
"$PYTHON_BIN" -m pytest -v --tb=short "${PYTEST_ARGS[@]}"
