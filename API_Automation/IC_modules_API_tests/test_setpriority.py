"""PRI_001–PRI_014: verify setting priority on completed PHP cases.

Run with:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_setpriority.py -v -s

The SetPriority PUT changes case attributes and is enabled by default.
"""

import json

import pytest

pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from input_data import (
    BEARER_TOKEN,
    MARKETPLACE_API_URL,
    SET_PRIORITY_CASE_NUMBERS,
    get_setting,
)
from settings_loader import TIMEOUT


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




SET_PRIORITY_URL = MARKETPLACE_API_URL + "/CasesAttribute/set/{case_id}/SetPriority"
CASE_DETAIL_URL = MARKETPLACE_API_URL + "/case/{case_id}"
COMPLETED_CASES_URL = MARKETPLACE_API_URL + "/case/imaging_center/completed/{user_id}"
TESTS_ENABLED = get_setting(
    "SET_PRIORITY_TESTS_ENABLED", "true"
).strip().lower()
USER_ID = get_setting("SET_PRIORITY_USER_ID", "4110").strip()
NONEXISTENT_CASE_ID = get_setting(
    "SET_PRIORITY_NONEXISTENT_CASE_ID", "2147483647"
).strip()
UNAUTHORIZED_TOKEN = get_setting("SET_PRIORITY_UNAUTHORIZED_TOKEN", "").strip()
INVALID_TOKEN = "invalid-set-priority-test-token"
COMPLETED_CASE_QUERY = {
    "date_sort": "desc",
    "limit": 500,
    "offset": 0,
    "case_number": "",
    "state": "",
    "assession_number": "",
    "first_name": "",
    "last_name": "",
    "gender": "",
    "mrn": "",
    "patent_age": "",
    "location": "",
    "read_type": "",
    "organisation_name": "",
    "description": "",
    "modality": "",
    "patent_birthdate": "",
    "studyDate": "",
    "rad_name": "",
    "sort_type": "",
    "sort_column": "",
    "tag_order": "",
}


@pytest.fixture(scope="module")
def set_priority_api(playwright):
    if TESTS_ENABLED not in {"1", "true", "yes"}:
        pytest.skip(
            "SET_PRIORITY_TESTS_ENABLED is false; live SetPriority PUTs are disabled"
        )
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
        timeout=TIMEOUT,
    )
    try:
        yield context
    finally:
        context.dispose()


@pytest.fixture(scope="module")
def anonymous_api(playwright, set_priority_api):
    context = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    try:
        yield context
    finally:
        context.dispose()


@pytest.fixture(scope="module")
def invalid_token_api(playwright, set_priority_api):
    context = playwright.request.new_context(
        extra_http_headers={
            "Accept": "application/json",
            "Authorization": "Bearer " + INVALID_TOKEN,
        },
        timeout=TIMEOUT,
    )
    try:
        yield context
    finally:
        context.dispose()


@pytest.fixture(scope="module")
def unauthorized_user_api(playwright, set_priority_api):
    if not UNAUTHORIZED_TOKEN:
        pytest.skip(
            "Set SET_PRIORITY_UNAUTHORIZED_TOKEN to credentials for a user "
            "without SetPriority permission"
        )
    token = UNAUTHORIZED_TOKEN
    if not token.lower().startswith("bearer "):
        token = "Bearer " + token
    context = playwright.request.new_context(
        extra_http_headers={
            "Accept": "application/json",
            "Authorization": token,
        },
        timeout=TIMEOUT,
    )
    try:
        yield context
    finally:
        context.dispose()


@pytest.fixture(scope="module")
def completed_case_ids(set_priority_api):
    case_numbers = [number.strip() for number in SET_PRIORITY_CASE_NUMBERS.split(",")]
    assert case_numbers and all(
        number.isdigit() and int(number) > 0 for number in case_numbers
    ), "SET_PRIORITY_CASE_NUMBERS must contain positive numeric case numbers"
    assert len(set(case_numbers)) == len(case_numbers), (
        "SET_PRIORITY_CASE_NUMBERS must not contain duplicates"
    )

    response = checked_api_call(set_priority_api.get,
        COMPLETED_CASES_URL.format(user_id=USER_ID),
        params=COMPLETED_CASE_QUERY,
        max_redirects=0,
    )
    assert response.status == 200, (
        f"Completed cases dashboard returned HTTP {response.status}"
    )
    body = json_body(response, "Completed cases dashboard")
    assert not has_application_error(body), (
        "Completed cases dashboard reported an API error"
    )
    rows = body.get("content")
    assert isinstance(rows, list), "Completed cases dashboard content must be a list"
    case_ids = []
    for case_number in case_numbers:
        matches = [
            row for row in rows
            if isinstance(row, dict)
            and str(row.get("case_number", "")).strip() == case_number
        ]
        assert len(matches) == 1, (
            f"Expected one Completed case {case_number}; found {len(matches)}"
        )
        row = matches[0]
        assert str(row.get("case_status", row.get("status", ""))).strip().casefold() == "completed", (
            f"Case {case_number} is not Completed"
        )
        case_id = row.get("case_id")
        assert str(case_id or "").isdigit() and int(case_id) > 0, (
            f"Invalid case ID for configured case {case_number}"
        )
        case_ids.append(int(case_id))
    assert len(set(case_ids)) == len(case_ids), (
        "Configured Set Priority case numbers resolved to duplicate case IDs"
    )
    return case_ids


def json_body(response, label):
    assert "json" in response.headers.get("content-type", "").lower(), (
        f"{label} did not return JSON"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{label} returned invalid JSON", pytrace=False)
    assert isinstance(body, dict), f"{label} must return a JSON object"
    return body


def has_application_error(body):
    if not isinstance(body, dict):
        return False
    for envelope in (body, body.get("response")):
        if not isinstance(envelope, dict):
            continue
        if envelope.get("success") in (False, 0, "0", "false"):
            return True
        if "error" in envelope and envelope["error"] not in (
            None, False, 0, "0", "",
        ):
            return True
        if str(envelope.get("status", "")).casefold() in {
            "error", "failed", "failure",
        }:
            return True
    return False


def response_messages(body):
    messages = []
    for record in walk_dicts(body):
        for key, value in record.items():
            if str(key).replace("_", "").casefold() in {
                "message", "msg", "sysmsg", "detail",
            } and isinstance(value, (str, int)):
                text = str(value).strip()
                if text:
                    messages.append(text)
    return messages


def walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def set_priority(api, case_id):
    response, body = put_priority(api, case_id)
    assert response.status in (200, 201, 202), (
        f"SetPriority for case {case_id} returned HTTP {response.status}: "
        f"{'; '.join(response_messages(body))}"
    )
    assert not has_application_error(body), (
        f"SetPriority for case {case_id} reported an API error: "
        f"{'; '.join(response_messages(body))}"
    )
    assert_success_body(body, "set_priority")
    return response, body


def put_priority(api, case_id):
    response = checked_api_call(api.put,
        SET_PRIORITY_URL.format(case_id=case_id), allow_business_errors=True,
        max_redirects=0,
    )
    body = json_body(response, f"SetPriority for case {case_id}")
    return response, body


def put_priority_raw(api, url):
    response = checked_api_call(api.put,url, allow_business_errors=True, max_redirects=0)
    try:
        body = response.json()
    except ValueError:
        body = None
    return response, body


def assert_priority_rejected(response, body, label):
    if response.status in (400, 401, 403, 404, 405, 409, 422):
        return
    messages = " ".join(response_messages(body or {})).casefold()
    assert response.status < 500 and (
        has_application_error(body or {})
        or any(
            phrase in messages
            for phrase in (
                "invalid",
                "not found",
                "does not exist",
                "required",
                "unauthorized",
                "forbidden",
                "access denied",
                "validation",
            )
        )
    ), (
        f"{label} was not explicitly rejected: HTTP {response.status}, "
        f"body={body!r}"
    )


def assert_auth_rejected(response, body, label):
    messages = " ".join(response_messages(body or {})).casefold()
    assert response.status < 500 and (
        response.status in (401, 403)
        or (
            has_application_error(body or {})
            and any(
                phrase in messages
                for phrase in (
                    "unauthorized",
                    "unauthorised",
                    "authentication",
                    "invalid token",
                    "access denied",
                    "forbidden",
                )
            )
        )
    ), (
        f"{label} was not clearly denied: HTTP {response.status}, "
        f"body={body!r}"
    )


def case_detail(api, case_id):
    response = checked_api_call(api.get,
        CASE_DETAIL_URL.format(case_id=case_id),
        params={
            "user_id": USER_ID,
            "viewer_local_accelerator": "undefined",
        },
        max_redirects=0,
    )
    label = f"Case detail for {case_id}"
    assert response.status == 200, f"{label} returned HTTP {response.status}"
    body = json_body(response, label)
    assert not has_application_error(body), (
        f"{label} reported an API error: {'; '.join(response_messages(body))}"
    )
    rows = body.get("content")
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        rows = [
            record
            for record in walk_dicts(body)
            if "case_id" in record
        ]
    matching = [
        row for row in rows
        if isinstance(row, dict) and str(row.get("case_id")) == str(case_id)
    ]
    assert matching, f"{label} did not include case_id {case_id}"
    return matching[0]


def assert_completed(case, case_id):
    status = str(case.get("case_status", case.get("status", ""))).strip().casefold()
    assert status == "completed", (
        f"Case {case_id} must be Completed; received status {status!r}"
    )


def assert_priority_set(case, case_id):
    value = case.get("set_priority")
    assert value in (1, "1", True), (
        f"Case {case_id} was expected to have set_priority=1; "
        f"received {value!r}"
    )


def assert_successful_response_shape(response, body, case_id):
    assert response.status == 200, (
        f"SetPriority for case {case_id} should return HTTP 200, "
        f"received {response.status}"
    )
    assert isinstance(body, dict) and body, (
        f"SetPriority for case {case_id} returned an empty response object"
    )
    assert "response" in body and isinstance(body["response"], dict), (
        f"SetPriority for case {case_id} is missing the response envelope"
    )
    assert "error" in body["response"], (
        f"SetPriority for case {case_id} response envelope is missing error"
    )
    assert not has_application_error(body), (
        f"SetPriority for case {case_id} reported an API error"
    )
    assert_success_body(body, "assert_successful_response_shape")


def prepare_completed_case(api, case_id):
    case = case_detail(api, case_id)
    assert_completed(case, case_id)
    return case_id, case


def test_PRI_001_set_priority_for_completed_case(
    set_priority_api, completed_case_ids, record_property,
):
    case_id, before = prepare_completed_case(
        set_priority_api,
        completed_case_ids[0],
    )
    response, body = set_priority(set_priority_api, case_id)
    assert_successful_response_shape(response, body, case_id)
    record_property("case_id", case_id)
    record_property("priority_before", before.get("set_priority"))
    record_property("expected_result", "SetPriority action succeeds for completed case")


def test_PRI_002_verify_priority_after_update(
    set_priority_api, completed_case_ids, record_property,
):
    case_id, before = prepare_completed_case(
        set_priority_api,
        completed_case_ids[0],
    )
    response, _ = set_priority(set_priority_api, case_id)
    assert response.status == 200, (
        f"SetPriority for case {case_id} returned HTTP {response.status}"
    )
    after = case_detail(set_priority_api, case_id)
    assert_priority_set(after, case_id)
    record_property("case_id", case_id)
    record_property("priority_before", before.get("set_priority"))
    record_property("priority_after", after.get("set_priority"))
    record_property("expected_result", "Case detail reflects set_priority=1")


def test_PRI_003_set_priority_for_another_completed_case(
    set_priority_api, completed_case_ids, record_property,
):
    if len(completed_case_ids) < 2:
        pytest.skip(
            "This test needs a second configured case number; "
            "add a second number to SET_PRIORITY_CASE_NUMBERS"
        )
    case_id, _ = prepare_completed_case(
        set_priority_api,
        completed_case_ids[1],
    )
    response, body = set_priority(set_priority_api, case_id)
    assert_successful_response_shape(response, body, case_id)
    record_property("case_id", case_id)
    record_property("expected_result", "Second eligible case accepts SetPriority")


def test_PRI_004_repeat_set_priority_request(
    set_priority_api, completed_case_ids, record_property,
):
    case_id, _ = prepare_completed_case(
        set_priority_api,
        completed_case_ids[0],
    )
    first_response, first_body = set_priority(set_priority_api, case_id)
    second_response, second_body = set_priority(set_priority_api, case_id)
    assert first_response.status == second_response.status == 200, (
        f"Repeated SetPriority returned HTTP statuses "
        f"{first_response.status} and {second_response.status}"
    )
    assert not has_application_error(first_body)
    assert not has_application_error(second_body)
    final_case = case_detail(set_priority_api, case_id)
    assert_priority_set(final_case, case_id)
    record_property("case_id", case_id)
    record_property("first_status", first_response.status)
    record_property("second_status", second_response.status)
    record_property("expected_result", "Repeated SetPriority remains successful")


def test_PRI_005_verify_response_structure(
    set_priority_api, completed_case_ids, record_property,
):
    case_id, _ = prepare_completed_case(
        set_priority_api,
        completed_case_ids[0],
    )
    response, body = set_priority(set_priority_api, case_id)
    assert_successful_response_shape(response, body, case_id)
    record_property("case_id", case_id)
    record_property("actual_status_code", response.status)
    record_property("response_fields", json.dumps(sorted(body.keys())))
    record_property("expected_result", "HTTP 200 and response envelope are present")


def test_PRI_006_invalid_case_id(set_priority_api, record_property):
    assert NONEXISTENT_CASE_ID.isdigit() and int(NONEXISTENT_CASE_ID) > 0, (
        "SET_PRIORITY_NONEXISTENT_CASE_ID must be a positive numeric ID"
    )
    response, body = put_priority_raw(
        set_priority_api,
        SET_PRIORITY_URL.format(case_id=NONEXISTENT_CASE_ID),
    )
    assert_priority_rejected(response, body, "Nonexistent case ID")
    record_property("case_id", NONEXISTENT_CASE_ID)
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Nonexistent case ID is rejected")


def test_PRI_007_missing_case_id(set_priority_api, record_property):
    url = SET_PRIORITY_URL.format(case_id="").replace("//SetPriority", "/SetPriority")
    response, body = put_priority_raw(set_priority_api, url)
    assert_priority_rejected(response, body, "Missing case ID")
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Missing case ID is rejected by routing or validation")


def assert_invalid_case_path(set_priority_api, record_property, case_id, label, test_id):
    response, body = put_priority_raw(
        set_priority_api,
        SET_PRIORITY_URL.format(case_id=case_id),
    )
    assert_priority_rejected(response, body, label)
    record_property("case_id", case_id)
    record_property("actual_status_code", response.status)
    record_property("expected_result", f"{test_id}: {label} is rejected or treated as nonexistent")


def test_PRI_008_non_numeric_case_id(set_priority_api, record_property):
    assert_invalid_case_path(
        set_priority_api, record_property, "abc", "Nonnumeric case ID", "PRI_008"
    )


def test_PRI_009_negative_case_id(set_priority_api, record_property):
    assert_invalid_case_path(
        set_priority_api, record_property, "-1", "Negative case ID", "PRI_009"
    )


def test_PRI_010_zero_case_id(set_priority_api, record_property):
    assert_invalid_case_path(
        set_priority_api, record_property, "0", "Zero case ID", "PRI_010"
    )


def test_PRI_011_missing_authentication(
    set_priority_api, anonymous_api, completed_case_ids, record_property,
):
    case_id = completed_case_ids[0]
    before = case_detail(set_priority_api, case_id)
    response, body = put_priority_raw(
        anonymous_api,
        SET_PRIORITY_URL.format(case_id=case_id),
    )
    assert_auth_rejected(response, body, "Missing-auth SetPriority")
    after = case_detail(set_priority_api, case_id)
    assert_expected_response(after.get("set_priority"), before.get("set_priority"), label=lambda: (f"Unauthenticated request changed case {case_id} priority"))
    record_property("case_id", case_id)
    record_property("actual_status_code", response.status)
    record_property("priority_before", before.get("set_priority"))
    record_property("priority_after", after.get("set_priority"))
    record_property("expected_result", "Unauthenticated SetPriority is denied")


def test_PRI_012_invalid_authentication_token(
    set_priority_api, invalid_token_api, completed_case_ids, record_property,
):
    case_id = completed_case_ids[0]
    before = case_detail(set_priority_api, case_id)
    response, body = put_priority_raw(
        invalid_token_api,
        SET_PRIORITY_URL.format(case_id=case_id),
    )
    assert_auth_rejected(response, body, "Invalid-token SetPriority")
    after = case_detail(set_priority_api, case_id)
    assert_expected_response(after.get("set_priority"), before.get("set_priority"), label=lambda: (f"Invalid-token request changed case {case_id} priority"))
    record_property("case_id", case_id)
    record_property("actual_status_code", response.status)
    record_property("priority_before", before.get("set_priority"))
    record_property("priority_after", after.get("set_priority"))
    record_property("expected_result", "Invalid-token SetPriority is denied")


def test_PRI_013_unauthorized_user_does_not_change_priority(
    set_priority_api, unauthorized_user_api, completed_case_ids, record_property,
):
    case_id = completed_case_ids[0]
    before = case_detail(set_priority_api, case_id)
    response, body = put_priority_raw(
        unauthorized_user_api,
        SET_PRIORITY_URL.format(case_id=case_id),
    )
    assert_priority_rejected(response, body, "Unauthorized-user SetPriority")
    after = case_detail(set_priority_api, case_id)
    assert_expected_response(after.get("set_priority"), before.get("set_priority"), label=lambda: (f"Unauthorized user changed case {case_id} priority from "
        f"{before.get('set_priority')!r} to {after.get('set_priority')!r}"))
    record_property("case_id", case_id)
    record_property("priority_before", before.get("set_priority"))
    record_property("priority_after", after.get("set_priority"))
    record_property("expected_result", "Access denied and priority unchanged")


def test_PRI_014_verify_priority_in_completed_dashboard(
    set_priority_api, completed_case_ids, record_property,
):
    case_id = completed_case_ids[0]
    _, before = prepare_completed_case(set_priority_api, case_id)
    response, _ = set_priority(set_priority_api, case_id)
    assert response.status == 200
    refreshed = checked_api_call(set_priority_api.get,
        COMPLETED_CASES_URL.format(user_id=USER_ID),
        params=COMPLETED_CASE_QUERY,
        max_redirects=0,
    )
    assert refreshed.status == 200, (
        f"Refreshed Completed dashboard returned HTTP {refreshed.status}"
    )
    body = json_body(refreshed, "Refreshed Completed dashboard")
    assert not has_application_error(body), (
        "Refreshed Completed dashboard reported an API error"
    )
    rows = body.get("content")
    assert isinstance(rows, list), (
        "Refreshed Completed dashboard content must be a list"
    )
    matching = [
        row for row in rows
        if isinstance(row, dict) and str(row.get("case_id")) == str(case_id)
    ]
    assert matching, (
        f"Completed dashboard did not include updated case {case_id}"
    )
    assert_priority_set(matching[0], case_id)
    record_property("case_id", case_id)
    record_property("priority_before", before.get("set_priority"))
    record_property("priority_after", matching[0].get("set_priority"))
    record_property("expected_result", "Completed dashboard shows set_priority=1")
