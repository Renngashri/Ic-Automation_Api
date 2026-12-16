"""WR_001–WR_010: compare IC worklist tab counts across PHP, C# and the UI.

Run from this folder:
    ../.venv/bin/python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_total_rows.py -v

Override WORKLIST_IC_USER_ID, WORKLIST_EMPTY_USER_ID,
WORKLIST_NONEXISTENT_USER_ID, or WORKLIST_UI_USER_ID in this folder's .env or
process environment.
"""

import re

import pytest

pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from input_data import (
    BEARER_TOKEN,
    IC_EMAIL,
    IC_PASSWORD,
    MARKETPLACE_API_URL,
    WORKSPACE_API_URL,
    get_setting,
)
from ui_login import login_imaging_center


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




TIMEOUT_MS = 30000
IC_USER_ID = get_setting("WORKLIST_IC_USER_ID", "4110").strip()
EMPTY_USER_ID = get_setting("WORKLIST_EMPTY_USER_ID", "4323").strip()
NONEXISTENT_USER_ID = get_setting(
    "WORKLIST_NONEXISTENT_USER_ID", "2147483647"
).strip()
UI_USER_ID = get_setting("WORKLIST_UI_USER_ID", IC_USER_ID).strip()

PHP_TAB_COUNT_URL = MARKETPLACE_API_URL + "/case/tab_count/imaging_center/{user_id}"
CSHARP_TAB_COUNT_URL = (
    WORKSPACE_API_URL + "/cases/tab_count/imaging_center/{user_id}"
)

EXPECTED_TABS = {
    "unassigned",
    "posted",
    "overflow",
    "inprogress",
    "completed",
    "archived",
    "readytoassign",
    "onhold",
}
UI_TAB_LABELS = {
    "unassigned": "Unassigned",
    "readytoassign": "Ready to Assign",
    "onhold": "On Hold",
    "posted": "Posted",
    "inprogress": "In Progress",
    "completed": "Completed",
}


@pytest.fixture(scope="module")
def tab_count_api(playwright):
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


def validate_user_id(user_id, setting_name):
    assert user_id.isdecimal() and int(user_id) > 0, (
        f"{setting_name} must be a positive numeric Imaging Center user ID"
    )


def read_tab_counts(api, backend, user_id):
    validate_user_id(user_id, f"{backend.upper()} worklist user ID")
    url = PHP_TAB_COUNT_URL if backend == "php" else CSHARP_TAB_COUNT_URL
    response = checked_api_call(api.get,
        url.format(user_id=user_id),
        max_redirects=0,
    )
    assert response.status == 200, (
        f"{backend.upper()} tab-count API returned HTTP {response.status}"
    )
    assert "json" in response.headers.get("content-type", "").lower(), (
        f"{backend.upper()} tab-count API did not return JSON"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{backend.upper()} tab-count API returned invalid JSON", pytrace=False)

    assert isinstance(body, dict), (
        f"{backend.upper()} tab-count response must be a JSON object"
    )
    envelope = body.get("response")
    assert isinstance(envelope, dict), (
        f"{backend.upper()} tab-count response is missing its response envelope"
    )
    assert envelope.get("error") in (None, False, 0, "0", ""), (
        f"{backend.upper()} tab-count API reported an application error"
    )
    counts = body.get("content")
    assert isinstance(counts, dict), (
        f"{backend.upper()} tab-count response content must be an object"
    )

    normalized = {re.sub(r"[^a-z0-9]", "", str(key).lower()): value
                  for key, value in counts.items()}
    missing = EXPECTED_TABS - normalized.keys()
    assert not missing, (
        f"{backend.upper()} tab-count response is missing tabs: {sorted(missing)}"
    )
    result = {}
    for tab in EXPECTED_TABS:
        count = normalized[tab]
        assert type(count) is int and count >= 0, (
            f"{backend.upper()} {tab} count must be a non-negative integer"
        )
        result[tab] = count
    assert_success_body(body, "read_tab_counts")
    return result


def compare_backend_counts(api, user_id):
    return (
        read_tab_counts(api, "php", user_id),
        read_tab_counts(api, "csharp", user_id),
    )


def test_WR_001_refresh_unassigned_tab_count(tab_count_api, record_property):
    php, csharp = compare_backend_counts(tab_count_api, IC_USER_ID)
    assert_expected_response(php["unassigned"], csharp["unassigned"], label=lambda: ("PHP and C# Unassigned tab counts differ"))
    record_property("unassigned_count", php["unassigned"])
    record_property("expected_result", "Equivalent Unassigned tab counts")


def test_WR_002_refresh_completed_tab_count(tab_count_api, record_property):
    php, csharp = compare_backend_counts(tab_count_api, IC_USER_ID)
    assert_expected_response(php["completed"], csharp["completed"], label=lambda: ("PHP and C# Completed tab counts differ"))
    record_property("completed_count", php["completed"])
    record_property("expected_result", "Equivalent Completed tab counts")


def test_WR_003_retrieve_all_worklist_tab_counts(tab_count_api):
    php, csharp = compare_backend_counts(tab_count_api, IC_USER_ID)
    assert_expected_response(php.keys(), csharp.keys())
    assert_expected_response(php, csharp, label=lambda: ("PHP and C# worklist tab counts differ"))


def test_WR_004_refresh_empty_worklist(tab_count_api):
    if not EMPTY_USER_ID:
        pytest.skip(
            "Set WORKLIST_EMPTY_USER_ID to a valid IC user with an empty worklist"
        )
    php, csharp = compare_backend_counts(tab_count_api, EMPTY_USER_ID)
    assert_expected_response(php, csharp, label=lambda: ("PHP and C# empty-worklist tab counts differ"))
    nonzero = {tab: count for tab, count in php.items() if count != 0}
    assert not nonzero, (
        f"Expected zero counts for the configured empty worklist, got {nonzero}"
    )


def test_WR_005_nonexistent_user_id_follows_missing_user_behavior(tab_count_api):
    php, csharp = compare_backend_counts(tab_count_api, NONEXISTENT_USER_ID)
    assert_expected_response(php, csharp, label=lambda: ("PHP and C# missing-user tab-count behavior differs"))
    assert all(count == 0 for count in php.values()), (
        "Expected both tab-count APIs to return zero for a nonexistent numeric user ID"
    )


def test_WR_006_missing_user_id_returns_routing_or_validation_error(
    tab_count_api, record_property,
):
    requests = {
        "php": (
            checked_api_call(tab_count_api.get,
                PHP_TAB_COUNT_URL.format(user_id=""), allow_business_errors=True,
                max_redirects=0,
            ),
            301,
        ),
        "csharp": (
            checked_api_call(tab_count_api.get,
                CSHARP_TAB_COUNT_URL.format(user_id=""), allow_business_errors=True,
                max_redirects=0,
            ),
            404,
        ),
    }
    observed = {}
    for backend, (response, expected_status) in requests.items():
        assert response.status == expected_status, (
            f"{backend.upper()} missing-user route returned HTTP {response.status}; "
            f"expected HTTP {expected_status}"
        )
        observed[backend] = response.status
    record_property("missing_user_route_statuses", str(observed))


def invalid_id_outcome(response, backend):
    """Map API-specific invalid-ID responses to a common validation result."""
    try:
        body = response.json()
    except ValueError:
        body = None
    envelope = body.get("response") if isinstance(body, dict) else None
    counts = body.get("content") if isinstance(body, dict) else None
    has_error = (
        isinstance(envelope, dict)
        and envelope.get("error") not in (None, False, 0, "0", "")
    )
    if backend == "php":
        assert response.status == 200 and has_error, (
            f"PHP invalid ID should return its validation envelope; got HTTP "
            f"{response.status}"
        )
    else:
        assert response.status == 400 and has_error, (
            f"C# invalid ID should return HTTP 400 with a validation envelope; "
            f"got HTTP {response.status}"
        )
    assert counts in ([], None), (
        f"{backend.upper()} exposed tab counts for an alphabetic user ID"
    )
    return "validation_error"


def test_WR_007_invalid_user_id_format_is_handled_consistently(
    tab_count_api, record_property,
):
    outcomes = {}
    for backend, url in (
        ("php", PHP_TAB_COUNT_URL),
        ("csharp", CSHARP_TAB_COUNT_URL),
    ):
        response = checked_api_call(tab_count_api.get,
            url.format(user_id="not-a-number"), allow_business_errors=True,
            max_redirects=0,
        )
        outcomes[backend] = invalid_id_outcome(response, backend)
    assert_expected_response(outcomes["php"], outcomes["csharp"])
    record_property("invalid_id_outcome", str(outcomes))


def test_WR_008_worklist_counts_require_authentication(playwright, record_property):
    anonymous_api = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT_MS,
    )
    observed = {}
    try:
        for backend, url in (
            ("php", PHP_TAB_COUNT_URL),
            ("csharp", CSHARP_TAB_COUNT_URL),
        ):
            response = checked_api_call(anonymous_api.get,
                url.format(user_id=IC_USER_ID), allow_business_errors=True,
                max_redirects=0,
            )
            assert response.status in (401, 403), (
                f"Unauthenticated {backend.upper()} tab-count request returned "
                f"HTTP {response.status}"
            )
            try:
                body = response.json()
            except ValueError:
                body = None
            assert not (
                isinstance(body, dict) and isinstance(body.get("content"), dict)
            ), f"Unauthenticated {backend.upper()} response exposed tab-count data"
            observed[backend] = response.status
    finally:
        anonymous_api.dispose()
    record_property("unauthenticated_statuses", str(observed))


def test_WR_009_compare_all_php_and_csharp_response_counts(tab_count_api):
    php, csharp = compare_backend_counts(tab_count_api, IC_USER_ID)
    assert_expected_response(set(php), EXPECTED_TABS)
    assert_expected_response(set(csharp), EXPECTED_TABS)
    assert_expected_response(php, csharp, label=lambda: ("Mapped PHP and C# tab counts differ for the same IC user and unfiltered request"))


def parse_displayed_tab_count(text, label):
    normalized_text = " ".join(text.split())
    prefix = re.compile(r"^" + re.escape(label) + r"(?:\s|$)", re.I)
    assert prefix.search(normalized_text), (
        f"Expected UI tab {label!r}, received {normalized_text!r}"
    )
    match = re.search(r"(?:[-:]\s*|\s+)(\d+)\s*$", normalized_text)
    return int(match.group(1)) if match else 0


def test_WR_010_refreshed_worklist_ui_counts_match_api(
    tab_count_api, browser, record_property,
):
    if not IC_EMAIL or not IC_PASSWORD:
        pytest.skip("Set IC_EMAIL and IC_PASSWORD for the worklist UI refresh test")
    validate_user_id(UI_USER_ID, "WORKLIST_UI_USER_ID")

    page = browser.new_page()
    try:
        login_imaging_center(page)
        tabs = page.locator("a.tab-padding-left:visible")
        assert tabs.count() > 0, (
            f"IC worklist tabs did not load after login at {page.url}"
        )
        php, csharp = compare_backend_counts(tab_count_api, UI_USER_ID)
        assert_expected_response(php, csharp, label=lambda: ("PHP and C# counts differ before checking the UI"))
        texts = tabs.all_inner_texts()

        checked = {}
        for tab, label in UI_TAB_LABELS.items():
            matching = [
                text for text in texts
                if re.match(r"^" + re.escape(label) + r"(?:\s|$)", " ".join(text.split()), re.I)
            ]
            if not matching:
                continue
            assert len(matching) == 1, f"UI contains duplicate {label} tabs"
            displayed = parse_displayed_tab_count(matching[0], label)
            assert_expected_response(displayed, php[tab], label=lambda: (f"UI {label} count {displayed} differs from API count {php[tab]}"))
            checked[tab] = displayed
        assert checked, "No supported worklist tabs were visible in the IC UI"
        record_property("ui_tab_counts", str(checked))
    finally:
        page.close()
