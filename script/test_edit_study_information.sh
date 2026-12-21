#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
API_ROOT="$(cd -- "$SCRIPT_DIR/../API_Automation" && pwd)"

source "$SCRIPT_DIR/_tcms_report_args.bash"
parse_tcms_report_args "$@" || exit $?
set -- "${SCRIPT_ARGS[@]}"

if [[ ! -f "$API_ROOT/IC_modules_API_tests/test_edit_study_information.py" ]]; then
    printf 'Test file not found: %s\n' "$API_ROOT/IC_modules_API_tests/test_edit_study_information.py" >&2
    exit 1
fi

if [[ -x "$API_ROOT/.venv/bin/python" ]]; then
    PYTHON="$API_ROOT/.venv/bin/python"
elif [[ -x "$(cd -- "$SCRIPT_DIR/.." && pwd)/.venv/bin/python" ]]; then
    PYTHON="$(cd -- "$SCRIPT_DIR/.." && pwd)/.venv/bin/python"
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
    --output=test-results/ic_modules_API_results/artifacts "IC_modules_API_tests/test_edit_study_information.py" -v -s --tb=short "${TCMS_PYTEST_ARGS[@]}" || TEST_STATUS=$?
copy_tcms_html_report "$API_ROOT/test-results/ic_modules_API_results/report.html" || TEST_STATUS=1
exit "$TEST_STATUS"
