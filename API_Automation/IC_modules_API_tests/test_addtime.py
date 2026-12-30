"""TAT_001–TAT_013: verify the Add Time assignment API.

Run with:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_addtime.py -v -s

The POST scenarios change case data and are enabled by default.
"""

import json
import re
import uuid

import pytest


def require_test_data(condition, reason):
    if not condition:
        pytest.skip("Test data unavailable: " + reason)


pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from input_data import (
    ADD_TIME_CASE_NUMBER,
    ANALYTICS_BASE_URL,
    BEARER_TOKEN,
    MARKETPLACE_API_URL,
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
        if isinstance(body, str):
            try:
                body = _response_json.loads(body)
            except ValueError:
                raise AssertionError(
                    'Response pattern: JSON string did not contain a JSON object/array'
                ) from None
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




ADD_TIME_URL = (
    ANALYTICS_BASE_URL
    + "/roomsexceptionapi/analytics/assignment/Addtime/{case_id}"
)
POSTED_CASE_LIST_URL = (
    MARKETPLACE_API_URL + "/case/imaging_center/posted/{user_id}"
)
TESTS_ENABLED = get_setting("ADD_TIME_TESTS_ENABLED", "true").strip().lower()
POSTED_DASHBOARD_USER_ID = get_setting("ADD_TIME_POSTED_USER_ID", "4159").strip()
CASE_INDEX = {
    "TAT_001": 0,
    "TAT_002": 1,
    "TAT_003": 2,
    "INVALID_TAT": 3,
    "TAT_010": 4,
    "TAT_011": 5,
    "TAT_013": 6,
}
CASE_NUMBER_BY_ID = {}
TAT_FIELDS = {
    "tat",
    "turnaroundtime",
    "turnaroundtimehours",
    "reportrequiredby",
    "duedate",
    "dueat",
    "expectedreporttime",
    "expectedreportby",
    "reportdueat",
}


@pytest.fixture(scope="module")
def add_time_api(playwright):
    if TESTS_ENABLED not in {"1", "true", "yes"}:
        pytest.skip(
            "Set ADD_TIME_TESTS_ENABLED=true to enable live Add Time POST tests"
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
def posted_worklist(add_time_api):
    case_numbers = [
        value.strip()
        for value in ADD_TIME_CASE_NUMBER.split(",")
        if value.strip()
    ]
    if not case_numbers:
        pytest.skip(
            "Set one or more comma-separated Posted case numbers in "
            "ADD_TIME_CASE_NUMBER in ic_config.json"
        )
    invalid_numbers = [value for value in case_numbers if not value.isdigit()]
    if invalid_numbers:
        require_test_data(False, "ADD_TIME_CASE_NUMBER must contain only comma-separated numeric "
            f"case numbers; invalid: {invalid_numbers}")
    if len(set(case_numbers)) != len(case_numbers):
        require_test_data(False, "ADD_TIME_CASE_NUMBER contains duplicate case numbers")
    if not POSTED_DASHBOARD_USER_ID.isdigit():
        require_test_data(False, "ADD_TIME_POSTED_USER_ID must be numeric")
    token = BEARER_TOKEN.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    response = checked_api_call(add_time_api.get,
        POSTED_CASE_LIST_URL.format(user_id=POSTED_DASHBOARD_USER_ID),
        params={
            "date_sort": "desc",
            "limit": 5000,
            "offset": 0,
            "tag_order": "",
            "fetch_sequence": "true",
            "token": token,
            "correlationId": str(uuid.uuid4()),
        },
        max_redirects=0,
    )
    assert response.status == 200, (
        f"Posted dashboard returned HTTP {response.status}"
    )
    content_type = response.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        documents = event_stream_documents(response)
    else:
        body = response_json(response, "Posted dashboard")
        documents = [body]

    records_by_number = {}
    for document in documents:
        for record in case_records(document):
            status = get_field(record, "case_status", "status")
            if status and compact_key(status) != "posted":
                continue
            case_id = get_field(record, "case_id")
            if not str(case_id or "").isdigit() or int(case_id) <= 0:
                continue
            case_number = get_field(record, "case_number", "case_no")
            text_number = str(case_number or "").strip()
            if text_number in case_numbers:
                records_by_number.setdefault(text_number, record)
    missing_numbers = [
        number for number in case_numbers if number not in records_by_number
    ]
    if missing_numbers:
        require_test_data(False, "Configured Add Time cases were not found as Posted cases "
            f"for user {POSTED_DASHBOARD_USER_ID}: {missing_numbers}")
    records = [records_by_number[number] for number in case_numbers]
    CASE_NUMBER_BY_ID.update(
        {
            int(get_field(record, "case_id")): number
            for number, record in records_by_number.items()
        }
    )
    return records


def compact_key(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def case_records(value):
    if isinstance(value, dict):
        normalized = {compact_key(key): child for key, child in value.items()}
        if "caseid" in normalized and (
            "casenumber" in normalized or "caseno" in normalized
        ):
            yield value
        for child in value.values():
            yield from case_records(child)
    elif isinstance(value, list):
        for child in value:
            yield from case_records(child)


def get_field(record, *keys):
    normalized = {compact_key(key): value for key, value in record.items()}
    for key in keys:
        value = normalized.get(compact_key(key))
        if value not in (None, ""):
            return value
    return None


def event_stream_documents(response):
    documents = []
    data_lines = []
    for line in response.text().splitlines() + [""]:
        if not line:
            if data_lines:
                data = "\n".join(data_lines).strip()
                data_lines = []
                if data and data != "[DONE]":
                    try:
                        documents.append(json.loads(data))
                    except ValueError:
                        pytest.fail(
                            "Posted dashboard event stream contained invalid JSON",
                            pytrace=False,
                        )
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    assert documents, "Posted dashboard event stream contained no JSON"
    assert_success_body(documents, "event_stream_documents")
    return documents


def response_json(response, label):
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{label} returned invalid JSON", pytrace=False)
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            pass
    assert isinstance(body, (dict, list)), (
        f"{label} returned an unexpected response shape"
    )
    return body


def response_json_or_none(response):
    try:
        body = response.json()
    except ValueError:
        return None
    if isinstance(body, str):
        try:
            return json.loads(body)
        except ValueError:
            return body
    return body


def response_messages(value):
    messages = []
    if isinstance(value, dict):
        for key, child in value.items():
            if compact_key(key) in {
                "error", "message", "msg", "detail", "title", "sysmsg",
            } and isinstance(child, (str, int)):
                text = str(child).strip()
                if text:
                    messages.append(text)
            elif isinstance(child, (dict, list)):
                messages.extend(response_messages(child))
    elif isinstance(value, list):
        for child in value:
            messages.extend(response_messages(child))
    return " | ".join(dict.fromkeys(messages))


def application_error(body):
    if isinstance(body, list):
        return any(application_error(item) for item in body)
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
        if str(envelope.get("status", "")).lower() in {
            "error", "failed", "failure",
        }:
            return True
    return False


def assert_success(response, label):
    body = response_json(response, label)
    assert response.status in (200, 201, 202), (
        f"{label} returned HTTP {response.status}: {response_messages(body)}"
    )
    assert not application_error(body), (
        f"{label} returned an API error: {response_messages(body)}"
    )
    assert_success_body(body, "assert_success")
    return body


def assert_rejected(response, label):
    body = response_json_or_none(response)
    message = response_messages(body)
    explicit_rejection = response.status in (
        400, 401, 403, 404, 405, 409, 410, 422,
    )
    validation_message = re.search(
        r"\b(invalid|required|not found|does not exist|must be|not allowed|"
        r"validation|cannot be empty|bad request|unsupported|unauthorized|"
        r"forbidden)\b",
        message,
        re.IGNORECASE,
    )
    assert response.status < 500, (
        f"{label} caused a server error (HTTP {response.status}; {message})"
    )
    assert explicit_rejection or application_error(body) or validation_message, (
        f"{label} was not explicitly rejected "
        f"(HTTP {response.status}; {message})"
    )
    return body


def selected_case_id(records, scenario):
    index = CASE_INDEX[scenario]
    if len(records) <= index:
        pytest.skip(
            f"{scenario} requires Posted case index {index}; "
            f"only {len(records)} eligible cases were returned"
        )
    record = records[index]
    case_id = get_field(record, "case_id")
    assert str(case_id or "").isdigit(), (
        f"Posted dashboard record for {scenario} has no numeric case ID"
    )
    return int(case_id)


def record_case_selection(record_property, case_id):
    record_property("case_id", case_id)
    case_number = CASE_NUMBER_BY_ID.get(int(case_id))
    if case_number is not None:
        record_property("case_number", case_number)


def posted_case_snapshot(api, case_id):
    token = BEARER_TOKEN.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    response = checked_api_call(api.get,
        POSTED_CASE_LIST_URL.format(user_id=POSTED_DASHBOARD_USER_ID),
        params={
            "date_sort": "desc",
            "limit": 5000,
            "offset": 0,
            "tag_order": "",
            "fetch_sequence": "true",
            "token": token,
            "correlationId": str(uuid.uuid4()),
        },
        max_redirects=0,
    )
    assert response.status == 200, (
        f"Posted dashboard refresh returned HTTP {response.status}"
    )
    if "text/event-stream" in response.headers.get("content-type", "").lower():
        documents = event_stream_documents(response)
    else:
        documents = [response_json(response, "Posted dashboard refresh")]
    for document in documents:
        for record in case_records(document):
            if str(get_field(record, "case_id")) == str(case_id):
                return record
    pytest.fail(f"Case {case_id} was not present after refreshing Posted worklist")


def tat_snapshot(value):
    fields = {}

    def visit(item, path=""):
        if isinstance(item, dict):
            for key, child in item.items():
                normalized = compact_key(key)
                child_path = f"{path}.{normalized}" if path else normalized
                if normalized in TAT_FIELDS and child is not None:
                    fields[child_path] = child
                visit(child, child_path)
        elif isinstance(item, list):
            for index, child in enumerate(item):
                visit(child, f"{path}[{index}]")

    visit(value)
    return fields


def assert_tat_changed(before, after, label):
    assert before, f"{label} before-response exposed no TAT or due-time fields"
    assert after, f"{label} after-response exposed no TAT or due-time fields"
    changed = {
        key: (before.get(key), after.get(key))
        for key in before.keys() | after.keys()
        if before.get(key) != after.get(key)
    }
    assert changed, f"{label} did not reflect a TAT-related change"
    return changed


def assert_tat_unchanged(before, after, label):
    assert before, f"{label} before-response exposed no TAT or due-time fields"
    assert after, f"{label} after-response exposed no TAT or due-time fields"
    assert_expected_response(before, after, label=lambda: (f"{label} changed despite an invalid or no-op request: "
        f"before={before}, after={after}"))


def post_add_time(api, case_id, payload):
    endpoint = (
        ADD_TIME_URL.format(case_id=case_id)
        if case_id is not None
        else ADD_TIME_URL.rsplit("/", 1)[0] + "/"
    )
    return checked_api_call(api.post,
        endpoint, allow_business_errors=True,
        data=json.dumps(payload),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )


def assert_invalid_tat_does_not_change_worklist(api, case_id, payload, label):
    before = tat_snapshot(posted_case_snapshot(api, case_id))
    response = post_add_time(api, case_id, payload)
    assert_rejected(response, label)
    after = tat_snapshot(posted_case_snapshot(api, case_id))
    assert_tat_unchanged(before, after, label)
    return response


def test_TAT_001_add_valid_tat(add_time_api, posted_worklist, record_property):
    case_id = selected_case_id(posted_worklist, "TAT_001")
    response = post_add_time(add_time_api, case_id, {"tat": 1})
    assert_success(response, "Add 1 hour TAT")
    record_case_selection(record_property, case_id)
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Valid TAT request was accepted")


def test_TAT_002_add_multiple_hours(add_time_api, posted_worklist, record_property):
    case_id = selected_case_id(posted_worklist, "TAT_002")
    response = post_add_time(add_time_api, case_id, {"tat": 5})
    assert_success(response, "Add 5 hours TAT")
    record_case_selection(record_property, case_id)
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Five-hour TAT request was accepted")


def test_TAT_003_verify_worklist_update(
    add_time_api, posted_worklist, record_property,
):
    case_id = selected_case_id(posted_worklist, "TAT_003")
    before = tat_snapshot(posted_case_snapshot(add_time_api, case_id))
    response = post_add_time(add_time_api, case_id, {"tat": 1})
    assert_success(response, "Add 1 hour before worklist verification")
    after = tat_snapshot(posted_case_snapshot(add_time_api, case_id))
    changes = assert_tat_changed(before, after, "Posted worklist")
    record_case_selection(record_property, case_id)
    record_property("tat_changes", json.dumps(changes, sort_keys=True, default=str))
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Refreshed worklist reflects the TAT update")


def test_TAT_004_nonexistent_case_id(add_time_api, record_property):
    invalid_case_id = get_setting(
        "ADD_TIME_NONEXISTENT_CASE_ID", "2147483647"
    ).strip()
    if not invalid_case_id.isdigit() or int(invalid_case_id) <= 0:
        require_test_data(False, "ADD_TIME_NONEXISTENT_CASE_ID must be positive and numeric")
    response = post_add_time(
        add_time_api, int(invalid_case_id), {"tat": 1}
    )
    assert_rejected(response, "Add Time request for nonexistent case")
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Nonexistent case request was rejected")


def test_TAT_005_missing_case_id(add_time_api, record_property):
    response = post_add_time(add_time_api, None, {"tat": 1})
    assert_rejected(response, "Add Time request with missing case ID")
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Missing case ID route was rejected")


def test_TAT_006_missing_tat_property(
    add_time_api, posted_worklist, record_property,
):
    case_id = selected_case_id(posted_worklist, "INVALID_TAT")
    response = assert_invalid_tat_does_not_change_worklist(
        add_time_api, case_id, {}, "Add Time request without tat"
    )
    record_case_selection(record_property, case_id)
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Missing tat was rejected without changes")


def test_TAT_007_null_tat(add_time_api, posted_worklist, record_property):
    case_id = selected_case_id(posted_worklist, "INVALID_TAT")
    response = assert_invalid_tat_does_not_change_worklist(
        add_time_api, case_id, {"tat": None}, "Add Time request with null tat"
    )
    record_case_selection(record_property, case_id)
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Null tat was rejected without changes")


def test_TAT_008_non_numeric_tat(
    add_time_api, posted_worklist, record_property,
):
    case_id = selected_case_id(posted_worklist, "INVALID_TAT")
    response = assert_invalid_tat_does_not_change_worklist(
        add_time_api,
        case_id,
        {"tat": "abc"},
        "Add Time request with nonnumeric tat",
    )
    record_case_selection(record_property, case_id)
    record_property("actual_status_code", response.status)
    record_property(
        "expected_result",
        "Nonnumeric tat was rejected without changes",
    )


def test_TAT_009_negative_tat(
    add_time_api, posted_worklist, record_property,
):
    case_id = selected_case_id(posted_worklist, "INVALID_TAT")
    response = assert_invalid_tat_does_not_change_worklist(
        add_time_api,
        case_id,
        {"tat": -1},
        "Add Time request with negative tat",
    )
    record_case_selection(record_property, case_id)
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Negative tat was rejected without changes")


def test_TAT_010_zero_tat(add_time_api, posted_worklist, record_property):
    case_id = selected_case_id(posted_worklist, "TAT_010")
    before = tat_snapshot(posted_case_snapshot(add_time_api, case_id))
    response = post_add_time(add_time_api, case_id, {"tat": 0})
    if response.status >= 500:
        pytest.fail(f"Zero tat caused HTTP {response.status}")
    after = tat_snapshot(posted_case_snapshot(add_time_api, case_id))
    if application_error(response_json_or_none(response)):
        assert_tat_unchanged(before, after, "Rejected zero TAT request")
        behavior = "rejected without change"
    else:
        assert_tat_unchanged(before, after, "Accepted zero TAT request")
        behavior = "accepted as a no-op"
    record_case_selection(record_property, case_id)
    record_property("observed_behavior", behavior)
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Zero tat has no unintended TAT effect")


def test_TAT_011_decimal_tat(add_time_api, posted_worklist, record_property):
    case_id = selected_case_id(posted_worklist, "TAT_011")
    before = tat_snapshot(posted_case_snapshot(add_time_api, case_id))
    response = post_add_time(add_time_api, case_id, {"tat": 1.5})
    if response.status >= 500:
        pytest.fail(f"Decimal tat caused HTTP {response.status}")
    after = tat_snapshot(posted_case_snapshot(add_time_api, case_id))
    body = response_json_or_none(response)
    if application_error(body) or response.status in (
        400, 401, 403, 404, 405, 409, 410, 422,
    ):
        assert_tat_unchanged(before, after, "Rejected decimal TAT request")
        behavior = "rejected without change"
    else:
        changes = assert_tat_changed(before, after, "Accepted decimal TAT request")
        behavior = "accepted; worklist changed"
        record_property(
            "tat_changes",
            json.dumps(changes, sort_keys=True, default=str),
        )
    record_case_selection(record_property, case_id)
    record_property("observed_behavior", behavior)
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Decimal precision behavior was verified")


def test_TAT_012_missing_authentication(
    playwright, add_time_api, posted_worklist, record_property,
):
    case_id = selected_case_id(posted_worklist, "TAT_001")
    before = tat_snapshot(posted_case_snapshot(add_time_api, case_id))
    anonymous_api = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    try:
        response = post_add_time(anonymous_api, case_id, {"tat": 1})
        body = response_json_or_none(response)
        status = response.status
    finally:
        anonymous_api.dispose()

    message = response_messages(body)
    denied = (
        status in (401, 403)
        or application_error(body)
        or re.search(
            r"\b(unauthori[sz]ed|authentication|required|access denied|"
            r"forbidden|invalid token|token required|not authenticated)\b",
            message,
            re.IGNORECASE,
        )
    )
    assert denied, (
        "Unauthenticated Add Time request was not denied "
        f"(HTTP {status}; {message})"
    )
    after = tat_snapshot(posted_case_snapshot(add_time_api, case_id))
    assert_tat_unchanged(before, after, "Unauthenticated Add Time request")
    record_case_selection(record_property, case_id)
    record_property("actual_status_code", status)
    record_property("expected_result", "Unauthenticated request was denied")


def test_TAT_013_verify_persisted_tat(
    add_time_api, posted_worklist, record_property,
):
    case_id = selected_case_id(posted_worklist, "TAT_013")
    before = tat_snapshot(posted_case_snapshot(add_time_api, case_id))
    response = post_add_time(add_time_api, case_id, {"tat": 1})
    assert_success(response, "Add 1 hour before persisted-TAT verification")
    after = tat_snapshot(posted_case_snapshot(add_time_api, case_id))
    changes = assert_tat_changed(before, after, "Persisted Posted worklist TAT")
    record_case_selection(record_property, case_id)
    record_property("tat_changes", json.dumps(changes, sort_keys=True, default=str))
    record_property("actual_status_code", response.status)
    record_property(
        "expected_result",
        "Reloaded Posted worklist reflects the persisted TAT",
    )
