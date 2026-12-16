#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
API_ROOT="$WORKSPACE_ROOT/API_Automation"
TEST_TARGET="IC_modules_API_tests"
source "$SCRIPT_DIR/_tcms_report_args.bash"
parse_tcms_report_args "$@" || exit $?
set -- "${SCRIPT_ARGS[@]}"

usage() {
    cat <<'USAGE'
Usage: run_ic_modules_api.sh [test_file.py]

  No argument   Run all tests in IC_modules_API_tests (live API calls)
  test_file.py  Run one test file from IC_modules_API_tests
USAGE
}

if [[ $# -gt 1 ]]; then
    usage >&2
    exit 2
fi

if [[ ! -d "$API_ROOT/IC_modules_API_tests" ]]; then
    printf 'IC_modules_API_tests folder not found: %s\n' "$API_ROOT/IC_modules_API_tests" >&2
    exit 1
fi

if [[ $# -eq 1 ]]; then
    if [[ "$1" != *.py || "$1" == */* || ! -f "$API_ROOT/IC_modules_API_tests/$1" ]]; then
        usage >&2
        exit 2
    fi
    TEST_TARGET="IC_modules_API_tests/$1"
fi

if [[ -x "$API_ROOT/.venv/bin/python" ]]; then
    PYTHON="$API_ROOT/.venv/bin/python"
elif [[ -x "$WORKSPACE_ROOT/.venv/bin/python" ]]; then
    PYTHON="$WORKSPACE_ROOT/.venv/bin/python"
else
    PYTHON="$(command -v python3 || true)"
    if [[ -z "$PYTHON" ]]; then
        printf 'Python 3 was not found. Install Python or create a project virtual environment.\n' >&2
        exit 1
    fi
fi

cd "$API_ROOT"
TEST_STATUS=0
"$PYTHON" -m pytest -p swagger_report -p no:cacheprovider \
    -c /dev/null --rootdir=. --browser chromium \
    --output=test-results/ic_modules_API_results/artifacts "$TEST_TARGET" -v -s --tb=short \
    "${TCMS_PYTEST_ARGS[@]}" || TEST_STATUS=$?
copy_tcms_html_report "$API_ROOT/test-results/ic_modules_API_results/report.html" || TEST_STATUS=1
exit "$TEST_STATUS"
