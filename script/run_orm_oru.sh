#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
API_ROOT="$WORKSPACE_ROOT/API_Automation"
source "$SCRIPT_DIR/_tcms_report_args.bash"
parse_tcms_report_args "$@" || exit $?
set -- "${SCRIPT_ARGS[@]}"
MODE="${1:-tests}"

usage() {
    cat <<'USAGE'
Usage: run_orm_oru.sh {orm|oru|case|tests}

  orm    Run the combined ORM + ORU workflow (live API calls)
  oru    Run the ORU workflow (live API calls)
  case   Run the case-creation workflow (live API calls)
  tests  Run offline regression tests only
USAGE
}

if [[ $# -gt 1 ]]; then
    usage >&2
    exit 2
fi

if [[ ! -d "$API_ROOT/ORM_ORU_test" ]]; then
    printf 'ORM_ORU_test folder not found: %s\n' "$API_ROOT/ORM_ORU_test" >&2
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

case "$MODE" in
    orm)
        "$PYTHON" ORM_ORU_test/orm_workflow.py
        ;;
    oru)
        "$PYTHON" ORM_ORU_test/oru_workflow.py
        ;;
    case)
        "$PYTHON" ORM_ORU_test/case_create.py
        ;;
    tests)
        TEST_STATUS=0
        "$PYTHON" -m pytest -p swagger_report -p no:cacheprovider \
            -c /dev/null --rootdir=. --browser chromium \
            --output=test-results/ORM_oru_results/history/artifacts -q \
            "${TCMS_PYTEST_ARGS[@]}" \
            ORM_ORU_test/case_create.py \
            ORM_ORU_test/orm_workflow.py \
            ORM_ORU_test/oru_workflow.py || TEST_STATUS=$?
        copy_tcms_html_report "$API_ROOT/.report-checks/orm_oru.html" || TEST_STATUS=1
        exit "$TEST_STATUS"
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac
