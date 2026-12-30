"""HOLD_001–HOLD_015: verify the C# update-hold-status API.

Run with:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_hold_case.py -v -s

Configure Ready To Assign case numbers in input_data.py under HOLD_CONFIG.
Cases are used in order and successful scenarios change their status to On Hold.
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
    ANALYTICS_BASE_URL,
    BEARER_TOKEN,
    MARKETPLACE_API_URL,
    WORKSPACE_API_URL,
    get_setting,
)
from settings_loader import TIMEOUT
from input_data import HOLD_CONFIG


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




IC_USER_ID = get_setting("HOLD_IC_USER_ID", "4110")
RTA_USER_ID = get_setting("HOLD_RTA_USER_ID", "4159")
HOLD_URL = (
    ANALYTICS_BASE_URL
    + "/roomsexceptionapi/Action/cases/update_hold_status"
)
RTA_CASE_LIST_URL = (
    MARKETPLACE_API_URL + "/case/imaging_center/readytoassign/{user_id}"
)
PHP_WORKLIST_URL = MARKETPLACE_API_URL + "/case/imaging_center/{status}/{user_id}"
CSHARP_CASE_DETAIL_URL = WORKSPACE_API_URL + "/case/{case_id}"
HOLD_STATUS = "onhold"
HOLD_COMMENTS = get_setting("HOLD_COMMENTS", "pytest hold-status test")
INVALID_CASE_NUMBER = get_setting("HOLD_INVALID_CASE_NUMBER", "2147483647")
USED_CASE_NUMBERS = set()


@pytest.fixture(scope="module")
def hold_api(playwright):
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


def normalized_key(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def normalized_record(value):
    return {normalized_key(key): child for key, child in value.items()}


def case_records(value):
    if isinstance(value, dict):
        normalized = normalized_record(value)
        if (
            "caseid" in normalized
            and ("casenumber" in normalized or "caseno" in normalized)
        ):
            yield value
        for child in value.values():
            yield from case_records(child)
    elif isinstance(value, list):
        for child in value:
            yield from case_records(child)


def get_field(record, *keys):
    normalized = normalized_record(record)
    for key in keys:
        value = normalized.get(normalized_key(key))
        if value not in (None, ""):
            return value
    return None


def api_response_body(response, label):
    assert response.status == 200, f"{label} returned HTTP {response.status}"
    assert "json" in response.headers.get("content-type", "").lower(), (
        f"{label} did not return JSON"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{label} returned invalid JSON", pytrace=False)
    assert isinstance(body, (dict, list)) and body, (
        f"{label} returned an empty response"
    )
    return body


def assert_no_api_error(body, label):
    assert_no_response_errors(body, label)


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
                        pytest.fail("RTA stream contained invalid JSON", pytrace=False)
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    assert documents, "RTA stream contained no JSON case data"
    assert_success_body(documents, "event_stream_documents")
    return documents


def ready_case_records(api):
    token = BEARER_TOKEN.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    response = checked_api_call(api.get,
        RTA_CASE_LIST_URL.format(user_id=RTA_USER_ID),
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
        f"RTA case-list API returned HTTP {response.status}"
    )
    content_type = response.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        documents = event_stream_documents(response)
    else:
        assert "json" in content_type, "RTA case list must return JSON or an event stream"
        documents = [response.json()]
    records = []
    for document in documents:
        for record in case_records(document):
            status = get_field(record, "case_status", "status")
            center = get_field(record, "img_center_id", "imaging_center_id", "center_id")
            case_number = get_field(record, "case_number", "case_no")
            case_id = get_field(record, "case_id")
            if status and normalized_key(status) != "readytoassign":
                continue
            if center is not None and str(center) != str(IC_USER_ID):
                continue
            if not str(case_number or "").isdigit() or not str(case_id or "").isdigit():
                continue
            records.append({
                "case_number": int(case_number),
                "case_id": int(case_id),
            })
    return list({
        item["case_number"]: item for item in records
    }.values())


def worklist_case_numbers(api, status):
    token = BEARER_TOKEN.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    response = checked_api_call(api.get,
        PHP_WORKLIST_URL.format(status=status, user_id=IC_USER_ID),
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
        f"PHP {status} worklist returned HTTP {response.status}"
    )
    content_type = response.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        documents = event_stream_documents(response)
    else:
        assert "json" in content_type, (
            f"PHP {status} worklist must return JSON or an event stream"
        )
        try:
            documents = [response.json()]
        except ValueError:
            pytest.fail(f"PHP {status} worklist returned invalid JSON", pytrace=False)

    rows = []
    for document in documents:
        if not isinstance(document, dict):
            continue
        envelope = document.get("response")
        if isinstance(envelope, dict):
            assert envelope.get("error") in (None, False, 0, "0", ""), (
                f"PHP {status} worklist reported an application error"
            )
        content = document.get("content")
        if isinstance(content, list):
            rows.extend(content)
    assert all(isinstance(row, dict) for row in rows), (
        f"PHP {status} worklist contains a non-object row"
    )
    numbers = set()
    for row in rows:
        number = get_field(row, "case_number", "case_no")
        if number is not None:
            numbers.add(str(number))
    return numbers


def select_ready_cases(api, count=1, reserve=True):
    configured = [
        value.strip()
        for value in str(HOLD_CONFIG["case_numbers"]).split(",")
        if value.strip()
    ]
    require_test_data(
        configured,
        "Configure HOLD_CONFIG['case_numbers'] in input_data.py or set "
        "HOLD_CASE_NUMBERS in .env to comma-separated RTA case numbers",
    )
    require_test_data(
        all(value.isdigit() and int(value) > 0 for value in configured),
        "HOLD case numbers must be positive numeric values",
    )
    require_test_data(
        len(configured) == len(set(configured)),
        "HOLD_CONFIG case numbers must be unique",
    )

    configured = [str(int(number)) for number in configured]
    unreserved = [
        number for number in configured
        if int(number) not in USED_CASE_NUMBERS
    ]
    ready_by_number = {
        str(item["case_number"]): item for item in ready_case_records(api)
    }
    available = [number for number in unreserved if number in ready_by_number]
    require_test_data(
        len(available) >= count,
        f"Need {count} configured case(s) currently in Ready To Assign; "
        f"found {len(available)}. Not currently RTA: "
        f"{', '.join(number for number in unreserved if number not in ready_by_number)}",
    )
    requested = available[:count]
    selected = [ready_by_number[number] for number in requested]
    if reserve:
        USED_CASE_NUMBERS.update(item["case_number"] for item in selected)
    return selected


def hold_payload(case_numbers, comments=HOLD_COMMENTS, status=HOLD_STATUS):
    return {
        "case_number": case_numbers,
        "status": status,
        "comments": comments,
    }


def submit_hold(api, payload, label):
    response = checked_api_call(api.post,
        HOLD_URL, allow_business_errors=True,
        data=json.dumps(payload),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )
    return response, label


def response_json_or_none(response):
    if "json" not in response.headers.get("content-type", "").lower():
        return None
    try:
        return response.json()
    except ValueError:
        return None


def error_message(body):
    messages = []
    if isinstance(body, dict):
        for key, value in body.items():
            if key.lower() in {"error", "message", "msg", "detail", "sys_msg"}:
                if isinstance(value, (str, int)) and str(value).strip():
                    messages.append(str(value).strip())
            elif isinstance(value, (dict, list)):
                nested = error_message(value)
                if nested:
                    messages.append(nested)
    elif isinstance(body, list):
        for value in body:
            nested = error_message(value)
            if nested:
                messages.append(nested)
    return " | ".join(dict.fromkeys(messages))


def assert_hold_success(response, label, record_property):
    body = response_json_or_none(response)
    assert response.status == 200, (
        f"{label} returned HTTP {response.status}: {error_message(body)}"
    )
    assert "json" in response.headers.get("content-type", "").lower(), (
        f"{label} did not return JSON"
    )
    assert isinstance(body, (dict, list)) and body, (
        f"{label} returned an empty response"
    )
    assert_no_api_error(body, label)
    record_property("actual_status_code", response.status)
    assert_success_body(body, "assert_hold_success")
    return body


def assert_hold_rejected(response, label, record_property):
    body = response_json_or_none(response)
    message = error_message(body)
    application_error = False
    if isinstance(body, dict):
        for envelope in (body, body.get("response")):
            if isinstance(envelope, dict):
                application_error = application_error or (
                    envelope.get("success") in (False, 0, "0", "false")
                    or (
                        "error" in envelope
                        and envelope["error"] not in (None, False, 0, "0", "")
                    )
                    or str(envelope.get("status", "")).lower()
                    in {"error", "failed", "failure"}
                )
    validation_message = re.search(
        r"\b(invalid|required|not found|does not exist|must be|not allowed|"
        r"cannot be empty|empty array|validation error)\b",
        message,
        re.IGNORECASE,
    )
    rejected = (
        response.status in (400, 401, 403, 404, 409, 422)
        or application_error
        or validation_message is not None
    )
    assert rejected, (
        f"{label} was not explicitly rejected (HTTP {response.status}; "
        f"{message})"
    )
    record_property("actual_status_code", response.status)
    record_property("validation_message", message[:500])
    return body


def case_status(api, case_id):
    response = checked_api_call(api.get,
        CSHARP_CASE_DETAIL_URL.format(case_id=case_id),
        max_redirects=0,
    )
    body = api_response_body(response, f"C# case detail {case_id}")
    matching_records = [
        record for record in _walk_dicts(body)
        if str(get_field(record, "case_id")) == str(case_id)
    ]
    statuses = []
    for record in matching_records:
        status = get_field(record, "case_status", "status")
        if status:
            statuses.append(str(status).strip())
    assert statuses, f"C# case detail {case_id} did not include case status"
    return statuses[0]


def _walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def test_HOLD_001_put_valid_case_on_hold(hold_api, record_property):
    case = select_ready_cases(hold_api)[0]
    payload = hold_payload([case["case_number"]])
    response, label = submit_hold(hold_api, payload, "Hold one eligible case")
    assert_hold_success(response, label, record_property)
    record_property("case_number", case["case_number"])
    record_property("expected_result", "Eligible case accepted for On Hold status")


def test_HOLD_002_put_multiple_cases_on_hold(hold_api, record_property):
    cases = select_ready_cases(hold_api, count=2)
    case_numbers = [case["case_number"] for case in cases]
    response, label = submit_hold(
        hold_api, hold_payload(case_numbers), "Hold multiple eligible cases"
    )
    assert_hold_success(response, label, record_property)
    record_property("case_numbers", json.dumps(case_numbers))
    record_property("expected_result", "Multiple eligible cases accepted for On Hold")


def test_HOLD_003_put_case_on_hold_with_comments(hold_api, record_property):
    case = select_ready_cases(hold_api)[0]
    comments = get_setting("HOLD_COMMENTS", "pytest hold-status test with comments")
    response, label = submit_hold(
        hold_api,
        hold_payload([case["case_number"]], comments=comments),
        "Hold eligible case with comments",
    )
    assert_hold_success(response, label, record_property)
    record_property("case_number", case["case_number"])
    record_property("comments", comments)
    record_property("expected_result", "Case accepted on hold with supplied comments")


def test_HOLD_004_repeat_hold_action(hold_api, record_property):
    case = select_ready_cases(hold_api)[0]
    payload = hold_payload([case["case_number"]])
    first, _ = submit_hold(hold_api, payload, "Initial hold request")
    assert_hold_success(first, "Initial hold request", record_property)
    second, _ = submit_hold(hold_api, payload, "Repeated hold request")
    body = response_json_or_none(second)
    if second.status == 200 and isinstance(body, (dict, list)) and body:
        message = error_message(body)
        repeat_noop = re.search(
            r"already\s+(on\s+)?hold|no change|already updated|"
            r"no case numbers provided",
            message,
            re.IGNORECASE,
        )
        if not repeat_noop:
            assert_no_api_error(body, "Repeated hold request")
        else:
            record_property("repeat_response_message", message[:500])
    else:
        assert_hold_rejected(second, "Repeated hold request", record_property)
    record_property("actual_status_code", f"{first.status}; {second.status}")
    record_property("case_number", case["case_number"])
    record_property(
        "expected_result",
        "Repeated hold action was safely accepted or returned a documented no-op/rejection",
    )


def test_HOLD_005_verify_case_status_after_update(hold_api, record_property):
    case = select_ready_cases(hold_api)[0]
    before = case_status(hold_api, case["case_id"])
    assert_expected_response(normalized_key(before), "readytoassign", label=lambda: (f"Selected case {case['case_number']} has unexpected initial status {before!r}"))
    response, label = submit_hold(
        hold_api, hold_payload([case["case_number"]]), "Hold case before read-back"
    )
    assert_hold_success(response, label, record_property)
    after = case_status(hold_api, case["case_id"])
    assert normalized_key(after) in {"onhold", "hold"}, (
        f"Expected case status On Hold after update, got {after!r}"
    )
    record_property("case_number", case["case_number"])
    record_property("case_status_before", before)
    record_property("case_status_after", after)
    record_property("expected_result", "Case details show On Hold after update")


def test_HOLD_006_invalid_case_number(hold_api, record_property):
    payload = hold_payload([int(INVALID_CASE_NUMBER)])
    response, _ = submit_hold(hold_api, payload, "Hold nonexistent case number")
    assert_hold_rejected(response, "Hold nonexistent case number", record_property)
    record_property("expected_result", "Nonexistent case number was rejected")


def test_HOLD_007_empty_case_number_array(hold_api, record_property):
    response, _ = submit_hold(
        hold_api, hold_payload([]), "Hold request with empty case_number array"
    )
    assert_hold_rejected(
        response, "Hold request with empty case_number array", record_property
    )
    record_property("expected_result", "Empty case_number array was rejected")


def test_HOLD_008_missing_case_number(hold_api, record_property):
    payload = {"status": HOLD_STATUS, "comments": HOLD_COMMENTS}
    response, _ = submit_hold(
        hold_api, payload, "Hold request without case_number"
    )
    assert_hold_rejected(
        response, "Hold request without case_number", record_property
    )
    record_property("expected_result", "Missing case_number field was rejected")


def test_HOLD_009_invalid_case_number_data_type(hold_api, record_property):
    payload = hold_payload(str(INVALID_CASE_NUMBER))
    response, _ = submit_hold(
        hold_api, payload, "Hold request with string case_number"
    )
    assert_hold_rejected(
        response, "Hold request with string case_number", record_property
    )
    record_property("expected_result", "String case_number was rejected")


def test_HOLD_010_invalid_status_value(hold_api, record_property):
    case = select_ready_cases(hold_api)[0]
    response, _ = submit_hold(
        hold_api,
        hold_payload(
            [case["case_number"]],
            status="invalid",
        ),
        "Hold request with invalid status",
    )
    assert_hold_rejected(
        response, "Hold request with invalid status", record_property
    )
    record_property("case_number", case["case_number"])
    record_property("expected_result", "Invalid hold status value was rejected")


def test_HOLD_011_missing_status(hold_api, record_property):
    case = select_ready_cases(hold_api)[0]
    payload = {"case_number": [case["case_number"]], "comments": HOLD_COMMENTS}
    response, _ = submit_hold(hold_api, payload, "Hold request without status")
    assert_hold_rejected(response, "Hold request without status", record_property)
    record_property("case_number", case["case_number"])
    record_property("expected_result", "Missing status was rejected")


def test_HOLD_012_numeric_comments_are_accepted(hold_api, record_property):
    case = select_ready_cases(hold_api)[0]
    payload = hold_payload([case["case_number"]], comments=12345)
    response, _ = submit_hold(
        hold_api, payload, "Hold request with numeric comments"
    )
    assert_hold_success(response, "Hold request with numeric comments", record_property)
    record_property("case_number", case["case_number"])
    record_property("expected_result", "Numeric comments were accepted")


def test_HOLD_013_missing_authentication(hold_api, playwright, record_property):
    case = select_ready_cases(hold_api)[0]
    anonymous_api = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    try:
        response, _ = submit_hold(
            anonymous_api,
            hold_payload([case["case_number"]]),
            "Unauthenticated hold request",
        )
        body = response_json_or_none(response)
        message = error_message(body)
        denied = response.status in (401, 403)
        if isinstance(body, dict):
            for envelope in (body, body.get("response")):
                if isinstance(envelope, dict):
                    denied = denied or (
                        envelope.get("success") in (False, 0, "0", "false")
                        or (
                            "error" in envelope
                            and envelope["error"] not in (None, False, 0, "0", "")
                        )
                        or str(envelope.get("status", "")).lower()
                        in {"error", "failed", "failure"}
                    )
        denied = denied or bool(
            re.search(
                r"unauthori[sz]ed|authentication required|access denied|"
                r"forbidden|token required",
                message,
                re.IGNORECASE,
            )
        )
        assert denied, (
            "Unauthenticated hold request was not denied "
            f"(HTTP {response.status}; {message})"
        )
        record_property("actual_status_code", response.status)
        record_property("validation_message", message[:500])
        record_property("case_number", case["case_number"])
        record_property("expected_result", "Unauthenticated request was denied")
    finally:
        anonymous_api.dispose()


def test_HOLD_014_verify_case_in_on_hold_worklist(hold_api, record_property):
    case = select_ready_cases(hold_api)[0]
    response, label = submit_hold(
        hold_api,
        hold_payload([case["case_number"]]),
        "Hold case before worklist refresh",
    )
    assert_hold_success(response, label, record_property)
    on_hold_numbers = worklist_case_numbers(hold_api, HOLD_STATUS)
    assert str(case["case_number"]) in on_hold_numbers, (
        f"Case {case['case_number']} did not appear in the On Hold worklist"
    )
    record_property("case_number", case["case_number"])
    record_property("expected_result", "Case appears in refreshed On Hold worklist")


def test_HOLD_015_only_selected_case_is_updated(hold_api, record_property):
    selected, unaffected = select_ready_cases(hold_api, count=2)
    before_ready = worklist_case_numbers(hold_api, "readytoassign")
    expected_numbers = {
        str(selected["case_number"]),
        str(unaffected["case_number"]),
    }
    assert expected_numbers.issubset(before_ready), (
        "Both cases must appear in Ready To Assign before the hold update"
    )

    response, label = submit_hold(
        hold_api,
        hold_payload([selected["case_number"]]),
        "Hold only the selected case",
    )
    assert_hold_success(response, label, record_property)

    after_ready = worklist_case_numbers(hold_api, "readytoassign")
    after_on_hold = worklist_case_numbers(hold_api, HOLD_STATUS)
    assert str(selected["case_number"]) not in after_ready, (
        f"Selected case {selected['case_number']} remained in Ready To Assign"
    )
    assert str(selected["case_number"]) in after_on_hold, (
        f"Selected case {selected['case_number']} is missing from On Hold"
    )
    assert str(unaffected["case_number"]) in after_ready, (
        f"Unselected case {unaffected['case_number']} changed unexpectedly"
    )
    assert str(unaffected["case_number"]) not in after_on_hold, (
        f"Unselected case {unaffected['case_number']} appeared in On Hold"
    )
    record_property("selected_case_number", selected["case_number"])
    record_property("unaffected_case_number", unaffected["case_number"])
    record_property(
        "expected_result",
        "Only the selected case moved from Ready To Assign to On Hold",
    )
