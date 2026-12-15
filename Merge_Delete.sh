#!/usr/bin/env bash

set -u

PROJECT_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd "$PROJECT_ROOT" || exit 1

PYTHON_BIN=${PYTHON_BIN:-python3}
PYTEST_ARGS=("$@")
failed_scripts=0
passed_scripts=0

printf 'Running IC automation scripts from: %s\n' "$PROJECT_ROOT"

for test_script in tests/test_*.py; do
    [[ -f "$test_script" ]] || continue

    printf '\n=== %s ===\n' "$test_script"
    if "$PYTHON_BIN" -m pytest "$test_script" -v --tb=short "${PYTEST_ARGS[@]}"; then
        passed_scripts=$((passed_scripts + 1))
    else
        failed_scripts=$((failed_scripts + 1))
    fi
done

printf '\nAutomation summary: %d passed, %d failed\n' "$passed_scripts" "$failed_scripts"

if (( failed_scripts > 0)); then
    exit 1
fi

exit 0
