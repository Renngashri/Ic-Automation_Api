#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
API_ROOT="$WORKSPACE_ROOT/API_Automation"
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

if [[ ! -d "$API_ROOT/Analytics_test" ]]; then
    printf 'Analytics_test folder not found: %s\n' "$API_ROOT/Analytics_test" >&2
    exit 1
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

run_analytics_tests() {
    "$PYTHON" -m pytest -p swagger_report -p no:cacheprovider \
        -c /dev/null --rootdir=. --browser chromium \
        --output=test-results/Analytics_result/artifacts "$@" -s
}

case "$MODE" in
    all)
        run_analytics_tests Analytics_test
        ;;
    accession)
        run_analytics_tests Analytics_test/accession_checker.py
        ;;
    export)
        run_analytics_tests Analytics_test/export_worklist.py
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac