"""Search multiple inputs across analytics dashboards and report case counts.

Run from the API_Automation root with:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts Analytics_test/accession_checker.py -s

Set search type and search values in ``analytics_config.json``.
When the configured comma-separated value is blank, values are read from the
matching list in ``ANALYTICS_SEARCH_VALUES``. BEARER_TOKEN is read from the
ic_modules/.env file.
The Swagger-style HTML report is written to the repository's
``test-results/report.html``.
"""

import builtins
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests
from requests.sessions import Session
from settings_loader import get_setting

_CONFIG_PATH = Path(__file__).with_name("analytics_config.json")
try:
    _CONFIG = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError) as exc:
    raise RuntimeError("Unable to load Analytics config from {}".format(_CONFIG_PATH)) from exc
if not isinstance(_CONFIG, dict):
    raise ValueError("{} must contain a JSON object".format(_CONFIG_PATH))

def _required_domain(name):
    domain = get_setting(name, "").strip().rstrip("/")
    parts = urlsplit(domain)
    if not parts.scheme or not parts.netloc or parts.path or parts.query or parts.fragment:
        raise ValueError("{} must contain only a scheme and domain in API_Automation/.env".format(name))
    return domain


ANALYTICS_API_DOMAIN = _required_domain("ANALYTICS_API_DOMAIN")
ANALYTICS_API_BASE_URL = ANALYTICS_API_DOMAIN + "/r4r-marketplace-api/public/index.php/api/v1/case/list_analytics_case_imaging_center"
ORM_MESSAGES_API_URL = ANALYTICS_API_DOMAIN + "/r4r-marketplace-api/public/index.php/api/v1/ost/get_ORM_Messages_from_accession_numbers"
ANALYTICS_IMAGING_CENTER_ID = _CONFIG["ANALYTICS_IMAGING_CENTER_ID"]
ANALYTICS_SEARCH_TYPE = _CONFIG["ANALYTICS_SEARCH_TYPE"]
ANALYTICS_SEARCH_VALUE = _CONFIG["ANALYTICS_SEARCH_VALUE"]
REQUEST_TIMEOUT_SECONDS = _CONFIG["REQUEST_TIMEOUT_SECONDS"]
BEARER_TOKEN = get_setting("BEARER_TOKEN", "").strip()


_STATUSES = ("unassigned", "readytoassign", "onhold", "posted", "inprogress", "completed")
_STATUS_LABELS = {
    "unassigned": "Unassigned",
    "readytoassign": "RTA",
    "onhold": "On hold",
    "posted": "Posted",
    "inprogress": "In progress",
    "completed": "Completed",
}
_NO_CASE_RECORDS_MESSAGE = (
    "## No records found\n"
    "Check the numbers or change the filters, then search again."
)
_SEARCH_FIELDS = {
    "case_number": "case_number",
    "case_no": "case_number",
    "accession_number": "assession_number",
    "accession_no": "assession_number",
}
def _search_field(search_value):
    if ANALYTICS_SEARCH_TYPE not in _SEARCH_FIELDS:
        pytest.fail(
            "ANALYTICS_SEARCH_TYPE must be case_number or accession_number "
            f"(received {ANALYTICS_SEARCH_TYPE!r})"
        )
    return _SEARCH_FIELDS[ANALYTICS_SEARCH_TYPE]


def _search_values():
    _search_field("")
    raw_values = (
        ANALYTICS_SEARCH_VALUE.split(",")
        if ANALYTICS_SEARCH_VALUE.strip()
        else _CONFIG.get("ANALYTICS_SEARCH_VALUES", {}).get(ANALYTICS_SEARCH_TYPE, [])
    )
    values = list(dict.fromkeys(
        value.strip().strip("'")
        for value in raw_values
        if value.strip().strip("'")
    ))
    if not values:
        pytest.fail(
            "No search values configured for {} in analytics_config.json".format(
                ANALYTICS_SEARCH_TYPE
            )
        )
    if ANALYTICS_SEARCH_TYPE in ("case_number", "case_no"):
        assert all(value.isdigit() for value in values), "Case numbers contain digits only"
    return values


def _search_payload(search_values):
    field = _search_field("")
    if field == "assession_number":
        value = ",".join(f"'{search_value}'" for search_value in search_values)
    else:
        value = ",".join(search_values)
    return {
        field: value,
        "analytics_dashboard_type": 1,
        "date_sort": "desc",
        "limit": 0,
        "offset": 0,
        "tag_order": "",
    }


def _post_json(url, payload, headers, label):
    try:
        response = requests.post(
            url,
            json=payload,
            headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except requests.RequestException:
        pytest.fail(f"{label}: HTTP request failed; sensitive details omitted", pytrace=False)

    _assert_valid_token_response(response, label)
    assert 200 <= response.status_code < 300, f"{label}: unexpected HTTP {response.status_code}"
    try:
        return response.status_code, response.json()
    except ValueError:
        pytest.fail(f"{label} returned a non-JSON response; body omitted", pytrace=False)


def _assert_valid_token_response(response, label):
    assert response.status_code not in (401, 403), (
        f"{label} rejected BEARER_TOKEN (HTTP {response.status_code}); "
        "check that the configured token is valid and not expired"
    )


def _response_cases(body, label):
    assert isinstance(body, dict), f"{label} response must be a JSON object"
    content = body.get("content")
    assert isinstance(content, list), f"{label} response content must be a JSON array"
    assert all(isinstance(case, dict) for case in content), (
        f"{label} response content must contain only JSON objects"
    )
    return content


def _matching_dashboard_cases(body, label, search_values):
    content = _response_cases(body, label)
    for case in content:
        response_value = _response_search_value(case)
        assert response_value in search_values, (
            f"{label} returned a case with unexpected or missing "
            f"{ANALYTICS_SEARCH_TYPE}; identifier omitted"
        )
    return content


def _case_key(case):
    for field in ("case_id", "case_number", "assession_number", "id"):
        if case.get(field) not in (None, ""):
            return field, str(case[field])
    return json.dumps(case, sort_keys=True, ensure_ascii=False)


def _case_summary(case):
    return {
        field: case[field]
        for field in (
            "case_id",
            "case_number",
            "assession_number",
            "case_status",
            "status",
            "study_date",
            "modality",
            "dp_bodypart",
            "body_part",
            "description",
        )
        if case.get(field) not in (None, "")
    }


def _response_search_value(case):
    field = _search_field("")
    value = case.get(field)
    return str(value).strip().strip("'") if value not in (None, "") else None


def _no_dicom_search_values(cases, candidate_values):
    no_dicom_values = set()
    for case in cases:
        status = str(case.get("case_status", "")).lower()
        if any(marker in status for marker in ("no study", "no dicom", "no order")):
            value = _response_search_value(case)
            if value in candidate_values:
                no_dicom_values.add(value)
    return no_dicom_values


def _unresolved_search_values(search_values, dashboard_values, no_dicom_values):
    resolved_values = set(dashboard_values) | set(no_dicom_values)
    return [value for value in search_values if value not in resolved_values]


def _assert_search_values_resolved(
    search_values,
    dashboard_values,
    no_dicom_values,
    search_type=ANALYTICS_SEARCH_TYPE,
):
    unresolved_values = _unresolved_search_values(
        search_values, dashboard_values, no_dicom_values
    )
    if search_type in ("case_number", "case_no") and unresolved_values:
        assert not unresolved_values, (
            f"{_NO_CASE_RECORDS_MESSAGE}\n"
            f"Unresolved case number count: {len(unresolved_values)}"
        )
    assert not unresolved_values, (
        "Expected every search value to match a dashboard case or be classified "
        "as No DICOM by the ORM fallback. "
        f"Unresolved value count: {len(unresolved_values)}"
    )


@pytest.mark.usefixtures("capture_swagger_http")
def test_search_analytics_cases_by_case_or_accession_number(request):
    if not BEARER_TOKEN:
        pytest.skip("Set BEARER_TOKEN in ic_modules/.env before calling the analytics API")

    search_values = _search_values()
    token = BEARER_TOKEN
    if not token.lower().startswith("bearer "):
        token = f"Bearer {token}"
    token = (
        BEARER_TOKEN
        if BEARER_TOKEN.lower().startswith("bearer ")
        else "Bearer " + BEARER_TOKEN
    )
    headers = {"Accept": "application/json", "Authorization": token}

    cases_by_status = {status: {} for status in _STATUSES}
    fallback_values = []
    fallback_result_count = 0
    fallback_payload = None
    no_dicom_results = []
    found_values = set()
    search_payload = _search_payload(search_values)
    for status in _STATUSES:
        url = f"{ANALYTICS_API_BASE_URL}/{status}/{ANALYTICS_IMAGING_CENTER_ID}"
        status_code, body = _post_json(
            url,
            search_payload,
            headers,
            f"{status} dashboard endpoint",
        )
        content = _matching_dashboard_cases(
            body, f"{status} dashboard endpoint", search_values
        )
        for case in content:
            cases_by_status[status].setdefault(_case_key(case), case)
            response_value = _response_search_value(case)
            found_values.add(response_value)
        print(
            f"{_STATUS_LABELS[status]}: HTTP {status_code}, "
            f"{len(content)} case(s)"
        )

    fallback_values = [value for value in search_values if value not in found_values]
    fallback_content = []
    if fallback_values:
        print(
            f"No dashboard match for {len(fallback_values)} input value(s)"
        )

    unique_domain_cases = {}
    for cases in cases_by_status.values():
        unique_domain_cases.update(cases)
    dashboard_total = len(unique_domain_cases)

    if fallback_values and _search_field("") == "assession_number":
        fallback_payload = {
            "accession_numbers": fallback_values,
            "img_center_id": int(ANALYTICS_IMAGING_CENTER_ID),
        }
        status_code, body = _post_json(
            ORM_MESSAGES_API_URL,
            fallback_payload,
            headers,
            "ORM messages fallback endpoint",
        )
        fallback_content = _response_cases(body, "ORM messages fallback endpoint")
        fallback_result_count = len(fallback_content)
        no_dicom_results = [
            {
                key: case.get(key)
                for key in ("case_number", "assession_number", "case_status")
                if case.get(key) not in (None, "")
            }
            for case in fallback_content
            if any(
                marker in str(case.get("case_status", "")).lower()
                for marker in ("no study", "no dicom", "no order")
            )
        ]
        print(
            f"\nNo dashboard case for {len(fallback_values)} input value(s); "
            f"ORM messages fallback HTTP {status_code}: {fallback_result_count} result(s)"
        )
        print(f"No DICOM result count: {len(no_dicom_results)}")

    no_dicom_values = _no_dicom_search_values(fallback_content, fallback_values)
    dashboard_counts = {
        _STATUS_LABELS[status]: len(cases)
        for status, cases in cases_by_status.items()
    }
    dashboard_counts["No DICOM"] = len(no_dicom_results)
    domain_total = dashboard_total + len(no_dicom_results)
    dashboard_case_records = {
        _STATUS_LABELS[status]: [
            _case_summary(case) for case in cases.values()
        ]
        for status, cases in cases_by_status.items()
    }
    no_dicom_records = [
        _case_summary(case)
        for case in fallback_content
        if _response_search_value(case) in no_dicom_values
    ]
    request.node.user_properties.extend([
        ("search_value_count", len(search_values)),
        ("dashboard_total_case_count", dashboard_total),
        ("domain_total_case_count", domain_total),
        ("orm_fallback_result_count", fallback_result_count),
        ("no_dicom_result_count", len(no_dicom_results)),
        ("dashboard_case_counts", dashboard_counts),
        ("dashboard_case_records", dashboard_case_records),
        ("search_values", search_values),
        ("search_payload", search_payload),
        ("orm_fallback_values", fallback_values),
        ("orm_fallback_payload", fallback_payload if fallback_values else None),
        ("no_dicom_records", no_dicom_records),
    ])
    _assert_search_values_resolved(search_values, found_values, no_dicom_values)

    print("\nFinal consolidated case counts:")
    print(f"Domain total cases (including No DICOM): {domain_total}")
    for label, count in dashboard_counts.items():
        print(f"{label}: {count}")


def test_no_dicom_fallback_resolves_only_matching_requested_accessions():
    cases = [
        {"assession_number": "ACC-123", "case_status": "No DICOM"},
        {"assession_number": "ACC-999", "case_status": "No DICOM"},
        {"assession_number": "ACC-456", "case_status": "In progress"},
    ]

    assert _no_dicom_search_values(cases, ["ACC-123"]) == {"ACC-123"}


def test_search_outcome_fails_when_any_value_is_unresolved():
    with pytest.raises(AssertionError, match="Unresolved value count: 1"):
        _assert_search_values_resolved(
            ["ACC-123", "ACC-456", "ACC-789"],
            {"ACC-123"},
            {"ACC-456"},
        )


def test_search_outcome_passes_when_each_value_is_resolved():
    _assert_search_values_resolved(
        ["ACC-123", "ACC-456"],
        {"ACC-123"},
        {"ACC-456"},
    )


def test_missing_case_numbers_fail_with_no_records_message():
    with pytest.raises(
        AssertionError,
        match=r"## No records found\s+Check the numbers or change the filters, then search again\.",
    ):
        _assert_search_values_resolved(
            ["12345", "67890"],
            {"12345"},
            set(),
            search_type="case_number",
        )


def test_dashboard_results_must_match_requested_accession_numbers():
    body = {"content": [{"assession_number": "ACC-123"}]}

    assert _matching_dashboard_cases(
        body, "completed dashboard endpoint", ["ACC-123"]
    ) == body["content"]


def test_dashboard_results_reject_unexpected_accession_number():
    body = {"content": [{"assession_number": "ACC-999"}]}

    with pytest.raises(AssertionError, match="unexpected or missing"):
        _matching_dashboard_cases(
            body, "completed dashboard endpoint", ["ACC-123"]
        )


@pytest.mark.parametrize(
    "body",
    [
        [],
        {},
        {"content": {}},
        {"content": [None]},
    ],
)
def test_api_responses_must_contain_a_list_of_case_objects(body):
    with pytest.raises(AssertionError):
        _response_cases(body, "dashboard endpoint")


@pytest.mark.parametrize("status_code", [401, 403])
def test_invalid_token_status_fails_with_clear_message(status_code):
    response = SimpleNamespace(status_code=status_code, text="Unauthorized")

    with pytest.raises(AssertionError, match="rejected BEARER_TOKEN"):
        _assert_valid_token_response(response, "analytics dashboard endpoint")


def test_successful_auth_status_is_accepted():
    response = SimpleNamespace(status_code=200, text="")

    _assert_valid_token_response(response, "analytics dashboard endpoint")


def test_analytics_report_keeps_search_and_response_values(tmp_path):
    from swagger_report import collect_report, write_report

    report = SimpleNamespace(
        failed=False,
        skipped=False,
        longrepr=None,
        sections=[],
        user_properties=[
            ("search_value_count", 1),
            ("search_values", ["ACC-123"]),
            ("search_payload", {"assession_number": "'ACC-123'"}),
            (
                "dashboard_case_counts",
                {
                    "Unassigned": 1,
                    "RTA": 0,
                    "On hold": 0,
                    "Posted": 0,
                    "In progress": 0,
                    "Completed": 0,
                    "No DICOM": 1,
                },
            ),
            (
                "dashboard_case_records",
                {
                    "Unassigned": [
                        {
                            "case_number": "CASE-123",
                            "assession_number": "ACC-123",
                            "case_status": "unassigned",
                        }
                    ],
                    "RTA": [],
                    "On hold": [],
                    "Posted": [],
                    "In progress": [],
                    "Completed": [],
                },
            ),
            ("orm_fallback_values", ["ACC-456"]),
            ("orm_fallback_payload", {"accession_numbers": ["ACC-456"]}),
            (
                "no_dicom_records",
                [{"case_number": "CASE-456", "case_status": "No DICOM"}],
            ),
        ],
        extras=[],
        when="call",
        duration=0.1,
        nodeid="Analytics_test/accession_checker.py::test_search",
    )
    item = SimpleNamespace(
        path=Path("Analytics_test/accession_checker.py"),
        name="test_search",
    )
    config = SimpleNamespace(_swagger_results={})

    collect_report(config, report, item)
    saved_test = config._swagger_results[report.nodeid]
    assert saved_test["nodeid"] == report.nodeid
    assert [call["url"] for call in saved_test["calls"]] == [
        "/analytics/Unassigned",
        "/analytics/RTA",
        "/analytics/On hold",
        "/analytics/Posted",
        "/analytics/In progress",
        "/analytics/Completed",
        "/orm/messages/fallback",
    ]
    assert saved_test["calls"][0]["response"]["cases"][0]["assession_number"] == "ACC-123"
    assert saved_test["calls"][-1]["response"]["cases"][0]["case_number"] == "CASE-456"
    assert all(not call["response"].get("truncated") for call in saved_test["calls"])

    report_path = tmp_path / "report.html"
    run_timing = {
        "start_ist": "2026-11-05T15:04:40.592+05:30",
        "end_ist": "2026-11-05T15:04:41.549+05:30",
        "duration_seconds": 0.956,
        "request_duration_seconds": 0.935,
    }
    write_report(report_path, config._swagger_results, run_timing)

    html_report = report_path.read_text(encoding="utf-8")
    assert "Overall Run Timing" in html_report
    assert "Start (IST)" in html_report and run_timing["start_ist"] in html_report
    assert "End (IST)" in html_report and run_timing["end_ist"] in html_report
    assert "0.956" in html_report
    assert "0.935" in html_report
    assert "ACC-123" in html_report
    assert "CASE-456" in html_report
    assert "/analytics/Unassigned" in html_report
    assert "/analytics/RTA" in html_report
    assert "/analytics/On hold" in html_report
    assert "/analytics/Posted" in html_report
    assert "/analytics/In progress" in html_report
    assert "/analytics/Completed" in html_report
    assert "/orm/messages/fallback" in html_report
    assert '"truncated": true' not in html_report
    assert '"module_name": "Accession Checker"' in html_report
    assert 'role="tablist"' in html_report


def test_run_timing_sums_captured_requests_in_ist():
    from swagger_report import finish_run_timing, start_run_timing

    session = SimpleNamespace(
        items=[
            SimpleNamespace(_swagger_calls=[{"seconds": 0.25}, {"seconds": 1.5}]),
            SimpleNamespace(_swagger_calls=[{"seconds": 0.75}]),
            SimpleNamespace(),
        ]
    )
    timing = finish_run_timing(session, start_run_timing())

    assert timing["request_duration_seconds"] == 2.5
    assert timing["duration_seconds"] >= 0
    assert timing["start_ist"].endswith("+05:30")
    assert timing["end_ist"].endswith("+05:30")


# Offline HTTP capture checks for this Analytics workflow.
_ORIGINAL_REQUEST = Session.request


def test_offline_tests_do_not_patch_clients(request):
    assert "capture_swagger_http" not in request.fixturenames
    assert Session.request is _ORIGINAL_REQUEST
    assert not hasattr(request.node, "_swagger_calls")


def test_explicit_capture_records_requests_without_importing_playwright(request, monkeypatch):
    response = SimpleNamespace(status_code=200, headers={"content-type": "application/json"},
                               text='{"content": []}')
    monkeypatch.setattr(Session, "request", lambda *args, **kwargs: response)
    original_import = builtins.__import__

    def reject_playwright(name, *args, **kwargs):
        if name.startswith("playwright"):
            raise AssertionError("Analytics capture must not depend on Playwright")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_playwright)
    request.getfixturevalue("capture_swagger_http")
    assert requests.post("https://example.invalid/search", json={"case_number": "123"}) is response
    calls = request.node._swagger_calls
    assert len(calls) == 1
    assert calls[0]["method"] == "POST"
    assert calls[0]["request"] == "[Request body omitted]"
    assert calls[0]["status"] == 200
    assert calls[0]["response"] == "[Response body omitted]"


def test_live_analytics_test_requests_capture():
    assert any(mark.name == "usefixtures" and "capture_swagger_http" in mark.args
               for mark in test_search_analytics_cases_by_case_or_accession_number.pytestmark)
