"""WL_001–WL_012: validate worklist APIs and dashboard refresh behavior.

Run from this folder:
    ../.venv/bin/python -m pytest tests/test_search_for_anything.py -v

Set WORKLIST_SEARCH_USER_ID to choose the IC account. The empty-worklist
scenario defaults to IC user 4323 and can be overridden with
WORKLIST_SEARCH_EMPTY_USER_ID.
"""

import json
import re

import pytest

pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from ..ic_config import (
    ANALYTICS_BASE_URL,
    BEARER_TOKEN,
    IC_EMAIL,
    IC_PASSWORD,
    MARKETPLACE_API_URL,
    get_setting,
)
from ..ui_login import login_imaging_center


# Response assertions are local to this API test module.
import json as _response_json
import re as _response_re
from time import perf_counter as _response_clock

_MAX_RESPONSE_MS = 45_000
_MAX_RESPONSE_BYTES = 10_485_760
_NO_ERROR = (None, False, 0, '0', '', [], {})
_SERVER_EXCEPTION = _response_re.compile(
    r'Traceback \(most recent call last\)|Fatal error:|Unhandled exception|'
    r'System\.[A-Za-z.]*Exception\s*:|SQLSTATE\[', _response_re.I)


def assert_no_response_errors(value, label='$', *, allow_business_errors=False):
    """Inspect nested dictionaries/arrays; diagnostic empty strings are valid."""
    if isinstance(value, list):
        for index, child in enumerate(value):
            assert_no_response_errors(child, f'{label}[{index}]',
                                      allow_business_errors=allow_business_errors)
    elif isinstance(value, dict):
        for key, child in value.items():
            field = _response_re.sub(r'[^a-z0-9]', '', str(key).lower())
            path = f'{label}.{key}'
            if field in {'exception', 'exceptions', 'stacktrace'}:
                assert child in _NO_ERROR, f'Exceptions or errors inside response: {path}'
            if not allow_business_errors:
                if field in {'error', 'errors'}:
                    assert child in _NO_ERROR, f'Exceptions or errors inside response: {path}'
                if field == 'success':
                    assert child not in (False, 0, '0', 'false'), f'Response contents assertion: {path}=false'
                if field == 'status':
                    assert str(child).lower() not in {'error', 'failed', 'failure'}, (
                        f'Response contents assertion: failure status at {path}')
            assert_no_response_errors(child, path, allow_business_errors=allow_business_errors)


def assert_success_body(body, label='$', *, allow_empty=False):
    assert isinstance(body, (dict, list)), f'Response pattern: {label} must be a JSON object/array'
    if not allow_empty:
        assert body, f'Null or empty: {label}'
    assert_no_response_errors(body, label)
    return body


def assert_required_fields(body, fields, label='$'):
    """Require all named fields without rejecting unrelated optional null fields."""
    assert isinstance(body, dict), f'Response pattern: {label} must be an object'
    for field in fields:
        assert field in body, f'Response pattern: missing {label}.{field}'
        value = body[field]
        assert value is not None and value not in ('', [], {}), f'Null or empty: {label}.{field}'
        if isinstance(value, str):
            assert value.strip(), f'Null or empty: {label}.{field}'


def assert_response_pattern(actual, expected, path='$'):
    """Require every expected element, including every nested array position.

    Inputs are the existing scenario's normalized values, so documented PHP/C#
    naming, ordering and role differences remain handled by that scenario.
    """
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f'Response pattern: {path} must be an object'
        for key, child in expected.items():
            assert key in actual, f'Response pattern: missing {path}.{key}'
            assert_response_pattern(actual[key], child, f'{path}.{key}')
    elif isinstance(expected, (list, tuple)):
        assert type(actual) is type(expected), f'Response pattern: array type differs at {path}'
        assert len(actual) == len(expected), f'Response pattern: element count differs at {path}'
        for index, child in enumerate(expected):
            assert_response_pattern(actual[index], child, f'{path}[{index}]')
    elif expected is None:
        assert actual is None, f'Response pattern: expected null at {path}'
    elif isinstance(expected, bool) or isinstance(actual, bool):
        assert type(actual) is type(expected), f'Response pattern: boolean type differs at {path}'
    elif isinstance(expected, (str, int, float)):
        # JSON integers/floats are both numbers; normalized IDs remain strings.
        valid_type = isinstance(actual, (int, float)) if isinstance(expected, (int, float)) else isinstance(actual, str)
        assert valid_type, f'Response pattern: scalar type differs at {path}'


def assert_expected_response(actual, expected, *, label=None):
    """Assert both full expected pattern and contents, preserving scenario diagnostics."""
    try:
        assert_response_pattern(actual, expected)
        assert actual == expected, 'Response contents assertion: actual differs from expected'
    except AssertionError as error:
        context = label() if callable(label) else label
        raise AssertionError(f'{error}' + (f' — {context}' if context else '')) from None
    return True


def assert_transport_response(response, duration_ms, method='GET', *,
                              allow_business_errors=False, allow_empty=False):
    """Validate the full decoded body (not truncated report previews)."""
    status = getattr(response, 'status', getattr(response, 'status_code', None))
    assert isinstance(status, int) and 200 <= status < 500, (
        f'Response code: unexpected HTTP {status}; 5xx server failures are not valid responses')
    assert 0 <= duration_ms <= _MAX_RESPONSE_MS, (
        f'Response duration assertion: {duration_ms:.1f} ms outside 0–{_MAX_RESPONSE_MS} ms')
    raw = response.body() if callable(getattr(response, 'body', None)) else response.content
    # HEAD, no-content, redirects and HTTP error responses may have no body.
    # Their specific status/body contracts are still checked by the scenario.
    minimum = 0 if allow_empty or method.upper() == 'HEAD' or status in (204, 205, 304) or 300 <= status < 500 else 1
    assert minimum <= len(raw) <= _MAX_RESPONSE_BYTES, (
        f'Response size assertion: {len(raw)} bytes outside {minimum}–{_MAX_RESPONSE_BYTES}')
    if minimum:
        assert raw.strip(), 'Null or empty: response body is whitespace'
    media = response.headers.get('content-type', '').lower()
    if not raw or not any(part in media for part in ('json', 'text', 'xml', 'html')):
        return
    text = raw.decode('utf-8', errors='replace')
    assert not _SERVER_EXCEPTION.search(text), 'Exceptions or errors inside response: server exception/stack trace'
    if 'json' in media:
        try:
            body = _response_json.loads(text)
        except ValueError:
            raise AssertionError('Response pattern: invalid JSON response') from None
        if body is None and allow_empty:
            return
        assert isinstance(body, (dict, list)), 'Response pattern: expected a JSON object/array'
        if not allow_empty:
            assert body, 'Null or empty: JSON response'
        # Some negative scenarios intentionally return business errors with HTTP 200.
        # Their callers assert the specific rejection and absence of state changes.
        assert_no_response_errors(
            body, allow_business_errors=allow_business_errors or status >= 300)
    elif 'event-stream' in media:
        chunks, lines = [], []
        for line in text.splitlines() + ['']:
            if line.startswith('data:'):
                lines.append(line[5:].lstrip())
            elif not line:
                if lines:
                    chunks.append('\n'.join(lines))
                    lines = []
        assert chunks or allow_empty, 'Null or empty: event-stream has no data events'
        data_events = 0
        for chunk in chunks:
            if chunk.strip() == '[DONE]':
                continue
            try:
                body = _response_json.loads(chunk)
            except ValueError:
                raise AssertionError('Response pattern: invalid event-stream JSON') from None
            data_events += 1
            assert isinstance(body, (dict, list)), 'Response pattern: expected a JSON event object/array'
            assert body or allow_empty, 'Null or empty: event-stream data'
            assert_no_response_errors(
                body, allow_business_errors=allow_business_errors or status >= 300)
        assert data_events or allow_empty, 'Null or empty: event-stream has no JSON data events'



def checked_api_call(send, *args, allow_business_errors=False, allow_empty=False, **kwargs):
    """Measure and validate this file's actual HTTP request, including body read."""
    started = _response_clock()
    response = send(*args, **kwargs)
    if callable(getattr(response, 'body', None)):
        response.body()
    else:
        _ = response.content
    method = kwargs.get('method', getattr(send, '__name__', 'GET')).upper()
    request = getattr(response, 'request', None)
    method = getattr(request, 'method', method)
    assert_transport_response(response, (_response_clock() - started) * 1000, method,
                              allow_business_errors=allow_business_errors, allow_empty=allow_empty)
    return response




TIMEOUT_MS = 45000
BATCH_SIZE = 5
IC_USER_ID = get_setting("WORKLIST_SEARCH_USER_ID", "4110").strip()
UI_USER_ID = get_setting("WORKLIST_SEARCH_UI_USER_ID", IC_USER_ID).strip()
EMPTY_USER_ID = get_setting("WORKLIST_SEARCH_EMPTY_USER_ID", "4323").strip()

PHP_WORKLIST_URL = (
    MARKETPLACE_API_URL + "/case/imaging_center/{status}/{user_id}"
)
CSHARP_GET_CASES_URL = (
    ANALYTICS_BASE_URL + "/roomsexceptionapi/analytics/cases/get_cases"
)

WORKLISTS = {
    "unassigned": {
        "label": "Unassigned",
        "limit": 5000,
    },
    "readytoassign": {
        "label": "Ready to Assign",
        "limit": 5000,
    },
    "posted": {
        "label": "Posted",
        "limit": 5000,
    },
    "inprogress": {
        "label": "In Progress",
        "limit": 5000,
    },
    "completed": {
        "label": "Completed",
        "limit": 500,
        "filters": {
            "case_number": "",
            "state": "",
            "assession_number": "",
            "first_name": "",
            "last_name": "",
            "gender": "",
            "mrn": "",
            "patent_age": "",
            "location": "",
            "read_type": "'B-Read'",
            "organisation_name": "",
            "description": "",
            "modality": "",
            "patent_birthdate": "",
            "studyDate": "",
            "rad_name": "",
            "sort_type": "",
            "sort_column": "",
        },
    },
}

UI_TAB_LABELS = {
    "Unassigned": "unassigned",
    "Ready to Assign": "readytoassign",
    "Posted": "posted",
    "In Progress": "inprogress",
    "Completed": "completed",
}


@pytest.fixture(scope="module")
def worklist_api(playwright):
    if not BEARER_TOKEN or not BEARER_TOKEN.strip():
        pytest.skip("Set BEARER_TOKEN in ic_modules/.env")
    token = BEARER_TOKEN.strip()
    if not token.lower().startswith("bearer "):
        token = "Bearer " + token
    context = playwright.request.new_context(
        extra_http_headers={
            "Accept": "application/json",
            "Authorization": token,
        },
        timeout=TIMEOUT_MS,
    )
    try:
        yield context
    finally:
        context.dispose()


def php_list_params(status, date_sort="desc"):
    params = {
        "date_sort": date_sort,
        "limit": WORKLISTS[status]["limit"],
        "offset": 0,
        "tag_order": "",
        "fetch_sequence": "true",
    }
    params.update(WORKLISTS[status].get("filters", {}))
    return params


def decode_php_worklist(response, status):
    assert response.status == 200, (
        f"PHP {status} worklist returned HTTP {response.status}"
    )
    try:
        if "text/event-stream" in response.headers.get("content-type", "").lower():
            messages = []
            for line in response.text().splitlines():
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    if payload:
                        messages.append(json.loads(payload))
            assert messages, f"PHP {status} worklist returned no SSE data"
            rows = []
            last_envelope = None
            for message in messages:
                assert isinstance(message, dict), (
                    f"PHP {status} worklist SSE message must be an object"
                )
                assert_success_body(message, "PHP worklist event")
                envelope = message.get("response")
                if isinstance(envelope, dict):
                    last_envelope = envelope
                content = message.get("content")
                if isinstance(content, list):
                    rows.extend(content)
        else:
            body = response.json()
            assert isinstance(body, dict), (
                f"PHP {status} worklist response must be an object"
            )
            assert_success_body(body, "PHP worklist")
            rows = body.get("content")
            last_envelope = body.get("response")
    except (ValueError, json.JSONDecodeError):
        pytest.fail(f"PHP {status} worklist returned invalid JSON", pytrace=False)

    assert isinstance(last_envelope, dict), (
        f"PHP {status} worklist is missing its response envelope"
    )
    assert "error" in last_envelope, "Response pattern: PHP worklist envelope is missing error"
    assert last_envelope.get("error") in (None, False, 0, "0", ""), (
        f"PHP {status} worklist reported an application error"
    )
    assert isinstance(rows, list), (
        f"PHP {status} worklist content must be a list"
    )
    assert all(isinstance(row, dict) for row in rows), (
        f"PHP {status} worklist contains a non-object row"
    )

    unique = {}
    for row in rows:
        case_number = row.get("case_number")
        assert case_number is not None and str(case_number).strip(), (
            f"PHP {status} worklist row is missing case_number"
        )
        unique[str(case_number)] = row
    return list(unique.values())


def get_php_worklist(api, status, user_id):
    response = checked_api_call(api.get,
        PHP_WORKLIST_URL.format(status=status, user_id=user_id),
        params=php_list_params(status),
        max_redirects=0,
    )
    return decode_php_worklist(response, status)


def canonical_field(row, aliases):
    for alias in aliases:
        if alias in row:
            return row[alias]
    return None


def canonical_case_number(row):
    value = canonical_field(row, ("case_number", "case_no"))
    return None if value is None else str(value)


def get_csharp_cases(api, case_numbers):
    """Fetch in small batches; the endpoint can truncate larger requests."""
    records = {}
    for offset in range(0, len(case_numbers), BATCH_SIZE):
        batch = case_numbers[offset:offset + BATCH_SIZE]
        response = checked_api_call(api.post,
            CSHARP_GET_CASES_URL,
            data=json.dumps({"case_no": batch, "ismode": "string"}),
            headers={"Content-Type": "application/json"},
            max_redirects=0,
        )
        assert response.status == 200, (
            f"C# get_cases returned HTTP {response.status} for a batch of "
            f"{len(batch)} case numbers"
        )
        assert "json" in response.headers.get("content-type", "").lower(), (
            "C# get_cases did not return JSON"
        )
        try:
            body = response.json()
        except ValueError:
            pytest.fail("C# get_cases returned invalid JSON", pytrace=False)
        assert isinstance(body, dict), "C# get_cases response must be an object"
        assert_success_body(body, "C# worklist")
        envelope = body.get("response")
        assert isinstance(envelope, dict), (
            "C# get_cases response is missing its response envelope"
        )
        assert "error" in envelope, "Response pattern: C# worklist envelope is missing error"
        assert envelope.get("error") in (None, False, 0, "0", ""), (
            "C# get_cases reported an application error"
        )
        result_rows = body.get("content")
        assert isinstance(result_rows, list), (
            "C# get_cases content must be a list"
        )
        for row in result_rows:
            assert isinstance(row, dict), "C# get_cases returned a non-object row"
            case_number = canonical_case_number(row)
            assert case_number is not None and str(case_number).strip(), (
                "C# get_cases returned a row without case_number/case_no"
            )
            records[case_number] = row
    return records


def validate_worklist_apis(api, status, user_id):
    php_rows = get_php_worklist(api, status, user_id)
    case_numbers = [str(row["case_number"]) for row in php_rows]
    csharp_rows = get_csharp_cases(api, case_numbers) if case_numbers else {}

    unexpected = sorted(set(csharp_rows) - set(case_numbers))
    assert not unexpected, (
        f"C# get_cases returned case numbers not requested from the PHP "
        f"{status} worklist: {unexpected}"
    )
    return len(php_rows), len(csharp_rows)


@pytest.mark.parametrize(
    "status",
    [
        pytest.param("unassigned", id="WL_001_unassigned"),
        pytest.param("readytoassign", id="WL_002_ready_to_assign"),
        pytest.param("posted", id="WL_003_posted"),
        pytest.param("inprogress", id="WL_004_in_progress"),
        pytest.param("completed", id="WL_005_completed"),
    ],
)
def test_refresh_worklist_apis_return_valid_data(worklist_api, status):
    """Both APIs return valid responses; row counts and values may differ."""
    validate_worklist_apis(worklist_api, status, IC_USER_ID)


def test_WL_006_empty_worklist_returns_no_cases(worklist_api):
    if not EMPTY_USER_ID:
        pytest.skip(
            "Set WORKLIST_SEARCH_EMPTY_USER_ID to an IC user with an empty tab"
        )
    for status in WORKLISTS:
        php_rows = get_php_worklist(worklist_api, status, EMPTY_USER_ID)
        assert_expected_response(php_rows, [], label=lambda: (f"Expected an empty PHP {status} worklist for the configured empty IC"))
        csharp_rows = get_csharp_cases(
            worklist_api,
            [str(row["case_number"]) for row in php_rows],
        ) if php_rows else {}
        assert_expected_response(csharp_rows, {}, label=lambda: (f"C# returned cases although the PHP {status} list was empty"))


def test_WL_007_worklist_apis_return_valid_data_for_all_tabs(worklist_api):
    for status in WORKLISTS:
        validate_worklist_apis(worklist_api, status, IC_USER_ID)


@pytest.mark.parametrize(
    "status",
    [
        pytest.param("unassigned", id="WL_008_unassigned"),
        pytest.param("readytoassign", id="WL_008_ready_to_assign"),
        pytest.param("posted", id="WL_008_posted"),
        pytest.param("inprogress", id="WL_008_in_progress"),
        pytest.param("completed", id="WL_008_completed"),
    ],
)
def test_WL_008_returned_cases_are_requested_cases(worklist_api, status):
    """C# results belong to the requested PHP case-number lookup."""
    validate_worklist_apis(worklist_api, status, IC_USER_ID)


def read_dashboard_tab_counts(page):
    tabs = page.locator("a.tab-padding-left:visible")
    tabs.first.wait_for(state="visible", timeout=60000)
    page.wait_for_function(
        """labels => {
            const tabs = Array.from(document.querySelectorAll(
                'a.tab-padding-left'
            )).filter(tab => tab.getClientRects().length);
            return labels.every(label => {
                const matching = tabs.filter(tab =>
                    tab.innerText.replace(/\\s+/g, ' ').trim()
                        .toLowerCase().startsWith(label.toLowerCase())
                );
                return matching.length === 1 &&
                    /(?:[-:]\\s*|\\s+)\\d+\\s*$/.test(
                        matching[0].innerText.replace(/\\s+/g, ' ').trim()
                    );
            });
        }""",
        arg=list(UI_TAB_LABELS),
        timeout=60000,
    )
    tab_texts = tabs.all_inner_texts()
    counts = {}
    for label, status in UI_TAB_LABELS.items():
        matching = [
            " ".join(text.split())
            for text in tab_texts
            if re.match(
                r"^" + re.escape(label) + r"(?:\s|$)",
                " ".join(text.split()),
                re.IGNORECASE,
            )
        ]
        if not matching:
            continue
        assert len(matching) == 1, f"Dashboard contains duplicate {label} tabs"
        count_match = re.search(r"(?:[-:]\s*|\s+)(\d+)\s*$", matching[0])
        assert count_match, (
            f"Dashboard {label} tab does not display a numeric count: "
            f"{matching[0]!r}"
        )
        counts[status] = int(count_match.group(1))
    assert counts, "No supported worklist tab counts were visible on the dashboard"
    return counts


def test_WL_009_dashboard_counts_are_retained_after_refresh(
    browser, record_property,
):
    """Reload the dashboard and verify its original visible tab counts persist."""
    if not IC_EMAIL or not IC_PASSWORD:
        pytest.skip("Set IC_EMAIL and IC_PASSWORD for the worklist UI refresh test")

    page = browser.new_page(viewport={"width": 1920, "height": 1080})
    try:
        login_imaging_center(page)
        initial_counts = read_dashboard_tab_counts(page)

        page.reload(wait_until="domcontentloaded", timeout=90000)
        refreshed_counts = read_dashboard_tab_counts(page)

        assert_expected_response(refreshed_counts, initial_counts, label=lambda: ("Dashboard tab counts changed after page refresh: "
            f"before={initial_counts}, after={refreshed_counts}"))
        record_property("dashboard_counts_before_refresh", str(initial_counts))
        record_property("dashboard_counts_after_refresh", str(refreshed_counts))
    finally:
        page.close()


def test_WL_011_invalid_case_number_returns_no_unrelated_csharp_data(
    worklist_api, record_property,
):
    """A nonexistent C# case number does not return unrelated case records."""
    invalid_case_number = "9999999"
    response = checked_api_call(worklist_api.post,
        CSHARP_GET_CASES_URL, allow_business_errors=True,
        data=json.dumps({
            "case_no": [invalid_case_number],
            "ismode": "string",
        }),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )
    assert response.status == 200, (
        f"C# get_cases returned HTTP {response.status} for a nonexistent "
        "case number"
    )
    assert "json" in response.headers.get("content-type", "").casefold(), (
        "C# get_cases did not return JSON for a nonexistent case number"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail("C# get_cases returned invalid JSON", pytrace=False)
    assert isinstance(body, dict), "C# get_cases response must be an object"
    assert isinstance(body.get("response"), dict), (
        "C# get_cases response is missing its response envelope"
    )
    assert "content" in body, "Response pattern: missing C# content for nonexistent case"
    content = body.get("content")
    assert content in (None, []), (
        "C# get_cases returned case data for a nonexistent case number: "
        f"{content!r}"
    )
    record_property("invalid_case_number", invalid_case_number)
    record_property("returned_case_count", 0)


def response_is_authentication_denial(response):
    if response.status in (401, 403):
        return True
    try:
        body = response.json()
    except ValueError:
        body = response.text()

    def values(value):
        if isinstance(value, dict):
            for child in value.values():
                yield from values(child)
        elif isinstance(value, list):
            for child in value:
                yield from values(child)
        elif isinstance(value, (str, int)):
            yield str(value)

    messages = " ".join(values(body)).casefold()
    return any(
        term in messages
        for term in (
            "unauthorized",
            "unauthenticated",
            "forbidden",
            "invalid token",
            "token required",
            "not authenticated",
        )
    )


@pytest.mark.parametrize("backend", ("php", "csharp"))
@pytest.mark.parametrize("credential_mode", ("missing", "invalid"))
def test_WL_012_missing_or_invalid_authentication_is_denied(
    playwright, backend, credential_mode,
):
    """PHP and C# protected worklist APIs deny missing and invalid credentials."""
    headers = {"Accept": "application/json"}
    if credential_mode == "invalid":
        headers["Authorization"] = "Bearer invalid-worklist-test-token"
    api = playwright.request.new_context(
        extra_http_headers=headers,
        timeout=TIMEOUT_MS,
    )
    try:
        if backend == "php":
            response = checked_api_call(api.get,
                PHP_WORKLIST_URL.format(status="posted", user_id=IC_USER_ID), allow_business_errors=True,
                params=php_list_params("posted"),
                max_redirects=0,
            )
        else:
            response = checked_api_call(api.post,
                CSHARP_GET_CASES_URL, allow_business_errors=True,
                data=json.dumps({
                    "case_no": ["2015462"],
                    "ismode": "string",
                }),
                headers={"Content-Type": "application/json"},
                max_redirects=0,
            )
        assert response_is_authentication_denial(response), (
            f"{backend.upper()} did not deny {credential_mode} authentication: "
            f"HTTP {response.status}, body={response.body()[:300]!r}"
        )
    finally:
        api.dispose()
