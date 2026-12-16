parse_tcms_report_args() {
    TCMS_HTML_REPORT=""
    TCMS_PYTEST_ARGS=(--ignore="$(getent passwd docpanel | cut -d: -f6)/thinclient_drives")
    SCRIPT_ARGS=()

    while (( $# )); do
        case "$1" in
            --html=*) TCMS_HTML_REPORT="${1#--html=}" ;;
            --html)
                shift
                if (( $# == 0 )); then
                    printf 'Missing path after --html\n' >&2
                    return 2
                fi
                TCMS_HTML_REPORT="$1"
                ;;
            --self-contained-html) ;;
            --junitxml=*) TCMS_PYTEST_ARGS+=("$1") ;;
            --junitxml)
                shift
                if (( $# == 0 )); then
                    printf 'Missing path after --junitxml\n' >&2
                    return 2
                fi
                TCMS_PYTEST_ARGS+=(--junitxml "$1")
                ;;
            *) SCRIPT_ARGS+=("$1") ;;
        esac
        shift
    done
}

copy_tcms_html_report() {
    local source="$1"
    [[ -n "$TCMS_HTML_REPORT" ]] || return 0
    if [[ ! -s "$source" ]]; then
        printf 'Automatic HTML report not found: %s\n' "$source" >&2
        return 1
    fi
    mkdir -p -- "$(dirname -- "$TCMS_HTML_REPORT")"
    cp -- "$source" "$TCMS_HTML_REPORT"
}

run_api_tests() {
    local target="$1"
    shift
    parse_tcms_report_args "$@" || return $?
    export IC_REPORT_DESTINATION="${TCMS_HTML_REPORT:-${QA_HTML_REPORT:-}}"
    exec "$PYTHON_BIN" -m pytest "$target" --run-live -v --tb=short \
        --swagger-html=reports/All_Modules.html "${TCMS_PYTEST_ARGS[@]}" "${SCRIPT_ARGS[@]}"
}
