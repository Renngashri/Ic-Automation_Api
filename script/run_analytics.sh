#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
API_ROOT="$WORKSPACE_ROOT/API_Automation"
source "$SCRIPT_DIR/_tcms_report_args.bash"
parse_tcms_report_args "$@" || exit $?
set -- "${SCRIPT_ARGS[@]}"
MODE="${1:-all}"

usage() {
    cat <<'USAGE'
Usage: run_analytics.sh [all|accession|export]

  all        Run all Analytics tests (default; live API calls)
  accession  Run the accession checker (live API calls)
  export     Run the export worklist tests (live API calls)
USAGE
}

if [[ $# -gt 1 ]]; then
    usage >&2
    exit 2
fi

if [[ $# -eq 1 && ( "$1" == "-h" || "$1" == "--help" ) ]]; then
    usage
    exit 0
fi

if [[ ! -d "$API_ROOT/Analytics_test" ]]; then
    printf 'Analytics_test folder not found: %s\n' "$API_ROOT/Analytics_test" >&2
    exit 1
fi

PYTHON="$API_ROOT/.venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
    printf 'Project virtual environment missing: %s\n' "$PYTHON" >&2
    exit 1
fi

cd "$API_ROOT"

run_analytics_tests() {
    "$PYTHON" -m pytest -p swagger_report -p no:cacheprovider \
        -c /dev/null --rootdir=. --browser chromium \
        --output=test-results/Analytics_result/artifacts "${TCMS_PYTEST_ARGS[@]}" "$@" -s
}

TEST_STATUS=0
case "$MODE" in
    all)
        run_analytics_tests Analytics_test || TEST_STATUS=$?
        ;;
    accession)
        run_analytics_tests Analytics_test/accession_checker.py || TEST_STATUS=$?
        ;;
    export)
        run_analytics_tests Analytics_test/export_worklist.py || TEST_STATUS=$?
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac

    copy_tcms_html_report "$API_ROOT/test-results/Analytics_result/report.html" || TEST_STATUS=1
    exit "$TEST_STATUS"
