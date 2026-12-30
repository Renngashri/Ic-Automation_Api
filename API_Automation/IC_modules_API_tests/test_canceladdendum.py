"""CAN_001–CAN_011: verify cancellation of addendum requests.

Run with:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_canceladdendum.py -v -s

Valid cancellation POSTs change case workflow data; all live tests are enabled
by default and can be disabled with CANCEL_ADDENDUM_TESTS_ENABLED=false.
"""

import json
import re

import pytest


def require_test_data(condition, reason):
    if not condition:
        pytest.skip("Test data unavailable: " + reason)


def require_case_lookup(response, case_number, source):
    require_test_data(
        response.status not in (404, 410),
        f"Configured case {case_number} was not found in {source} (HTTP {response.status})",
    )
    if response.status != 200:
        return
    try:
        body = response.json()
    except ValueError:
        return
    if isinstance(body, dict):
        result = body.get("response", body)
        if isinstance(result, dict):
            message = str(result.get("message", "")).strip().lower()
            missing = any(text in message for text in (
                "case not found", "case does not exist", "no case found",
            ))
            require_test_data(
                not missing,
                f"Configured case {case_number} was not found in {source}: {message}",
            )


pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from input_data import (
    BEARER_TOKEN,
    CANCEL_ADDENDUM_COMPLETED_CASE_NUMBERS,
    CANCEL_ADDENDUM_NONEXISTENT_CASE_ID,
    CANCEL_ADDENDUM_PENDING_CASE_NUMBERS,
    MARKETPLACE_API_URL,
    WORKSPACE_API_URL,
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
                              allow_business_errors=False, allow_empty=False,
                              allow_server_error=False):
    """Validate the full decoded body (not truncated report previews)."""
    status = getattr(response, 'status', getattr(response, 'status_code', None))
    assert isinstance(status, int) and (
        200 <= status < 500 or (allow_server_error and 500 <= status < 600)
    ), (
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



def checked_api_call(send, *args, allow_business_errors=False, allow_empty=False,
                     allow_server_error=False, **kwargs):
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
                              allow_business_errors=allow_business_errors,
                              allow_empty=allow_empty,
                              allow_server_error=allow_server_error)
    return response




PHP_CANCEL_URL = MARKETPLACE_API_URL + "/case/cancel_addendum_request"
CSHARP_CANCEL_URL = WORKSPACE_API_URL + "/case/cancel_addendum_request"
CSHARP_CASE_DETAILS_BY_NUMBER_URL = (
    WORKSPACE_API_URL + "/ost/case_details/{case_number}"
)
PHP_DETAIL_URL = MARKETPLACE_API_URL + "/case/{case_id}"
CSHARP_DETAIL_URL = WORKSPACE_API_URL + "/case/{case_id}"
TESTS_ENABLED = get_setting(
    "CANCEL_ADDENDUM_TESTS_ENABLED", "true"
).strip().lower()
PHP_USER_ID = get_setting("CANCEL_ADDENDUM_PHP_USER_ID", "4110").strip()
DISCOVERED_CASE_INDEX = {
    "CAN_001": {"php": 0, "csharp": 1},
    "CAN_002": {"php": 2, "csharp": 3},
    "CAN_003": {"php": 4, "csharp": 5},
    "CAN_004": {"php": 0, "csharp": 1},
    "CAN_005": {"php": 2, "csharp": 3},
}
MAX_DISCOVERED_CASES = max(
    index
    for backend_indexes in DISCOVERED_CASE_INDEX.values()
    for index in backend_indexes.values()
) + 1
COMPLETED_CASE_INDEX = {
    scenario: DISCOVERED_CASE_INDEX[scenario]
    for scenario in ("CAN_004", "CAN_005")
}
MAX_COMPLETED_CASES = max(
    index for indexes in COMPLETED_CASE_INDEX.values()
    for index in indexes.values()
) + 1
CASE_NUMBER_BY_ID = {}


@pytest.fixture(scope="module")
def cancel_addendum_api(playwright):
    if TESTS_ENABLED not in {"1", "true", "yes"}:
        pytest.skip(
            "CANCEL_ADDENDUM_TESTS_ENABLED is false; live cancellation POSTs are disabled"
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
def unauthenticated_cancel_api(playwright, cancel_addendum_api):
    context = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    try:
        yield context
    finally:
        context.dispose()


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


def parse_json(response, label):
    if "json" not in response.headers.get("content-type", "").lower():
        return None
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{label} returned invalid JSON", pytrace=False)
    if isinstance(body, str):
        try:
            return json.loads(body)
        except ValueError:
            return body
    return body


def response_messages(body):
    messages = []
    for record in walk_dicts(body):
        for key, value in record.items():
            if compact_key(key) in {
                "message", "msg", "sysmsg", "detail", "title",
            } and isinstance(value, (str, int)):
                text = str(value).strip()
                if text:
                    messages.append(text)
    return list(dict.fromkeys(messages))


def has_application_error(body):
    if isinstance(body, list):
        return any(has_application_error(item) for item in body)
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


def normalized_result(body):
    if isinstance(body, dict):
        result = {}
        for key, value in body.items():
            normalized = compact_key(key)
            if normalized in {
                "message", "msg", "sysmsg", "detail", "title",
                "traceid", "correlationid",
            }:
                continue
            normalized_value = normalized_result(value)
            if normalized == "content" and normalized_value in ({}, []):
                normalized_value = []
            result[normalized] = normalized_value
        return result
    if isinstance(body, list):
        return [normalized_result(item) for item in body]
    if isinstance(body, str):
        return " ".join(body.split()).casefold()
    return body


def configured_case_numbers(value, setting_name, minimum_count):
    numbers = [item.strip() for item in value.split(",") if item.strip()]
    if not numbers:
        pytest.skip(
            f"Set at least {minimum_count} comma-separated case numbers in "
            f"{setting_name} in ic_config.json"
        )
    invalid = [number for number in numbers if not number.isdigit()]
    if invalid:
        require_test_data(False, f"{setting_name} must contain only numeric case numbers; "
            f"invalid values: {invalid}")
    if len(set(numbers)) != len(numbers):
        require_test_data(False, f"{setting_name} contains duplicate case numbers")
    return numbers


def case_id_for(scenario, backend, discovered_case_records):
    case_indexes = DISCOVERED_CASE_INDEX[scenario]
    discovered_index = case_indexes[backend]
    if len(discovered_case_records) <= discovered_index:
        require_test_data(False, f"Configured case list did not resolve enough cases for {scenario}")
    return discovered_case_records[discovered_index]["case_id"]


def case_id_records_by_number(api, case_numbers):
    records_by_number = {}
    for case_number in case_numbers:
        response = checked_api_call(
            api.get,
            CSHARP_CASE_DETAILS_BY_NUMBER_URL.format(case_number=case_number),
            max_redirects=0,
            allow_business_errors=True,
        )
        require_case_lookup(response, case_number, 'cancel-addendum case lookup')
        if response.status != 200:
            pytest.fail(
                f"Case-details GET for case number {case_number} returned "
                f"HTTP {response.status}",
                pytrace=False,
            )
        body = parse_json(response, f"Case details for case number {case_number}")
        if not isinstance(body, (dict, list)) or has_application_error(body):
            pytest.fail(
                f"Case-details GET did not return valid case {case_number}: "
                + "; ".join(response_messages(body)),
                pytrace=False,
            )
        matches = []
        for record in walk_dicts(body):
            normalized = {compact_key(key): value for key, value in record.items()}
            returned_number = normalized.get("casenumber", normalized.get("caseno"))
            case_id = normalized.get("caseid")
            if (
                str(returned_number or "").strip() == case_number
                and str(case_id or "").strip().isdigit()
                and int(case_id) > 0
            ):
                matches.append(int(case_id))
        require_test_data(matches, f"Configured cancel-addendum case {case_number} was not found by the case-details lookup")
        if len(set(matches)) != 1:
            pytest.fail(
                f"Case-details GET returned multiple case IDs for "
                f"case number {case_number}: {sorted(set(matches))}",
                pytrace=False,
            )
        case_id = matches[0]
        records_by_number[case_number] = {
            "case_id": case_id,
            "case_number": case_number,
        }
        CASE_NUMBER_BY_ID[case_id] = case_number
    return [records_by_number[number] for number in case_numbers]


@pytest.fixture(scope="module")
def pending_dashboard_case_ids(cancel_addendum_api):
    case_numbers = configured_case_numbers(
        CANCEL_ADDENDUM_PENDING_CASE_NUMBERS,
        "CANCEL_ADDENDUM_PENDING_CASE_NUMBERS",
        MAX_DISCOVERED_CASES,
    )
    return case_id_records_by_number(cancel_addendum_api, case_numbers)


@pytest.fixture(scope="module")
def completed_addendum_dashboard_case_ids(cancel_addendum_api):
    case_numbers = configured_case_numbers(
        CANCEL_ADDENDUM_COMPLETED_CASE_NUMBERS,
        "CANCEL_ADDENDUM_COMPLETED_CASE_NUMBERS",
        MAX_COMPLETED_CASES,
    )
    return case_id_records_by_number(cancel_addendum_api, case_numbers)


def detail_body(api, backend, case_id):
    endpoint = PHP_DETAIL_URL if backend == "php" else CSHARP_DETAIL_URL
    params = (
        {"user_id": PHP_USER_ID, "viewer_local_accelerator": "undefined"}
        if backend == "php"
        else None
    )
    response = checked_api_call(api.get,
        endpoint.format(case_id=case_id),
        params=params,
        max_redirects=0,
    )
    label = f"{backend.upper()} case detail {case_id}"
    assert response.status == 200, (
        f"{label} returned HTTP {response.status}"
    )
    body = parse_json(response, label)
    assert isinstance(body, (dict, list)) and body, (
        f"{label} returned an empty or invalid response"
    )
    assert not has_application_error(body), (
        f"{label} reported an API error: {'; '.join(response_messages(body))}"
    )
    return body


def assert_completed_case(detail, backend, case_id):
    statuses = [
        str(value).strip().casefold()
        for record in walk_dicts(detail)
        for key, value in record.items()
        if compact_key(key) in {"casestatus", "status"}
        and isinstance(value, (str, int))
        and str(value).strip()
    ]
    assert "completed" in statuses, (
        f"{backend.upper()} case {case_id} must be completed; "
        f"found statuses {statuses}"
    )


def preflight_cases(api, scenario, dashboard_case_records=None):
    case_ids = {
        backend: case_id_for(scenario, backend, dashboard_case_records)
        for backend in ("php", "csharp")
    }
    details = {
        backend: detail_body(api, backend, case_id)
        for backend, case_id in case_ids.items()
    }
    for backend, case_id in case_ids.items():
        statuses = [str(value).strip().casefold() for row in walk_dicts(details[backend]) for key, value in row.items() if compact_key(key) == "casestatus"]
        assert statuses, f"{backend.upper()} case {case_id}: API response is missing case status"
        require_test_data("completed" in statuses, f"{scenario} | {backend.upper()} configured case {CASE_NUMBER_BY_ID.get(case_id, case_id)} must be Completed; current statuses: {statuses}")
    return case_ids


def verified_nonexistent_case_id(api):
    case_id = str(CANCEL_ADDENDUM_NONEXISTENT_CASE_ID).strip()
    if not case_id.isdigit() or int(case_id) <= 0:
        require_test_data(False, "Set CANCEL_ADDENDUM_NONEXISTENT_CASE_ID in ic_config.json to a "
            "positive numeric case ID confirmed nonexistent in both APIs")

    for backend in ("php", "csharp"):
        endpoint = PHP_DETAIL_URL if backend == "php" else CSHARP_DETAIL_URL
        params = (
            {"user_id": PHP_USER_ID, "viewer_local_accelerator": "undefined"}
            if backend == "php"
            else None
        )
        response = checked_api_call(
            api.get,
            endpoint.format(case_id=case_id),
            params=params,
            allow_business_errors=True,
            allow_server_error=True,
            max_redirects=0,
        )
        if response.status in (404, 410):
            continue
        body = parse_json(response, f"{backend.upper()} case detail {case_id}")
        messages = " ".join(response_messages(body)).casefold()
        explicit_not_found = re.search(
            r"\b(case not found|case does not exist|case doesn't exist|"
            r"no such case|not found)\b",
            messages,
        )
        if response.status >= 500 and not explicit_not_found:
            pytest.fail(
                f"{backend.upper()} case-details API returned HTTP "
                f"{response.status} without a clear nonexistent-case message: "
                f"{body!r}",
                pytrace=False,
            )
        status_code = None
        if isinstance(body, dict):
            status_code = body.get("statuscode", body.get("status_code"))
        detail_error = (
            has_application_error(body)
            or (
                str(status_code).isdigit()
                and not 200 <= int(status_code) < 300
            )
        )
        if detail_error and explicit_not_found:
            continue
        case_found = any(
            str(record.get(key, "")).strip() == case_id
            for record in walk_dicts(body)
            for key in record
            if compact_key(key) == "caseid"
        )
        if case_found:
            require_test_data(False, f"CANCEL_ADDENDUM_NONEXISTENT_CASE_ID={case_id} exists in "
                f"the {backend.upper()} case-details API; choose another ID")
        pytest.fail(
            f"{backend.upper()} case-details API did not clearly confirm that "
            f"case ID {case_id} is nonexistent (HTTP {response.status}, "
            f"body={body!r})",
            pytrace=False,
        )
    return int(case_id)


def record_case_selection(record_property, case_ids):
    record_property("case_ids", json.dumps(case_ids, sort_keys=True))
    record_property(
        "case_numbers",
        json.dumps(
            {
                backend: CASE_NUMBER_BY_ID.get(case_id)
                for backend, case_id in case_ids.items()
            },
            sort_keys=True,
        ),
    )


def submit_cancel(api, backend, case_id):
    return submit_cancel_payload(api, backend, {"case_id": case_id})


def submit_cancel_payload(api, backend, payload=None, raw_body=None):
    endpoint = PHP_CANCEL_URL if backend == "php" else CSHARP_CANCEL_URL
    request_data = raw_body if raw_body is not None else json.dumps(payload)
    response = checked_api_call(api.post,
        endpoint, allow_business_errors=True,
        data=request_data,
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )
    body = parse_json(response, f"{backend.upper()} cancel addendum")
    return response, body


def outcome(response, body):
    messages = [
        message.casefold()
        for message in response_messages(body)
        if message.strip().casefold() not in {"successfully created!", "success"}
    ]
    return {
        "http_status": response.status,
        "application_error": has_application_error(body),
        "messages": sorted(messages),
        "result": normalized_result(body),
    }


def assert_cancel_success(response, body, backend, case_id):
    assert response.status in (200, 201, 202), (
        f"{backend.upper()} cancellation for {case_id} returned HTTP "
        f"{response.status}: {'; '.join(response_messages(body))}"
    )
    assert body is not None, (
        f"{backend.upper()} cancellation for {case_id} returned no JSON response"
    )
    assert not has_application_error(body), (
        f"{backend.upper()} cancellation for {case_id} reported an error: "
        f"{'; '.join(response_messages(body))}"
    )
    assert_success_body(body, "assert_cancel_success")


def assert_cancel_rejected_or_noop(response, body, label):
    assert response.status < 500, (
        f"{label} returned server error HTTP {response.status}"
    )
    assert body is not None, f"{label} returned no JSON response"
    if response.status >= 400 or has_application_error(body):
        return
    messages = " ".join(response_messages(body)).casefold()
    assert re.search(
        r"\b(already|not pending|no pending|not found|cancelled|canceled|"
        r"nothing to cancel|no request)\b",
        messages,
    ), f"{label} returned neither an error nor an already-cancelled/no-op result"


def assert_invalid_cancel_request(
    response, body, label, *, allow_not_found_server_error=False,
):
    response_text = response.text()
    messages = " ".join(response_messages(body) + [response_text]).casefold()
    validation_message = re.search(
        r"\b(invalid|missing|required|not found|does not exist|"
        r"validation|case id|case_id|null|numeric|number|empty|"
        r"must be|cannot be|can't be)\b",
        messages,
    )
    explicit_not_found = re.search(
        r"\b(case not found|case does not exist|case doesn't exist|"
        r"no such case|not found)\b",
        messages,
    )
    status_code = None
    if isinstance(body, dict):
        status_code = body.get("statuscode", body.get("status_code"))
    assert response.status < 500 or (
        allow_not_found_server_error and explicit_not_found
    ), (
        f"{label} did not return a validation response: HTTP {response.status}; "
        f"API statuscode={status_code!r}; message={messages!r}; body={body!r}"
    )
    assert validation_message, (
        f"{label} was not rejected with a clear validation message: "
        f"HTTP {response.status}; API statuscode={status_code!r}; "
        f"message={messages!r}; body={body!r}. "
        "Expected an explicit message explaining that case_id is missing, "
        "null, nonnumeric, or invalid."
    )


def assert_unauthenticated_rejected(response, body, label):
    assert response.status < 500, (
        f"{label} returned server error HTTP {response.status}"
    )
    if response.status in (401, 403):
        return
    messages = " ".join(response_messages(body)).casefold()
    assert has_application_error(body) and re.search(
        r"\b(unauthori[sz]ed|authentication|credentials|token|access denied)\b",
        messages,
    ), (
        f"{label} did not clearly reject unauthenticated access: "
        f"HTTP {response.status}, messages={messages!r}"
    )


def assert_both_backends_reject(
    api, payload, label, raw_body=None, *, allow_not_found_server_error=False,
):
    for backend in ("php", "csharp"):
        response, body = submit_cancel_payload(
            api,
            backend,
            payload=payload,
            raw_body=raw_body,
        )
        assert_invalid_cancel_request(
            response,
            body,
            f"{backend.upper()} {label}",
            allow_not_found_server_error=allow_not_found_server_error,
        )


def test_CAN_001_cancel_valid_pending_addendum(
    cancel_addendum_api, pending_dashboard_case_ids, record_property,
):
    case_ids = preflight_cases(
        cancel_addendum_api,
        "CAN_001",
        pending_dashboard_case_ids,
    )
    for backend, case_id in case_ids.items():
        response, body = submit_cancel(cancel_addendum_api, backend, case_id)
        assert_cancel_success(response, body, backend, case_id)
    record_case_selection(record_property, case_ids)
    record_property("expected_result", "Pending addendum requests were cancelled")


def test_CAN_002_compare_cancellation_responses(
    cancel_addendum_api, pending_dashboard_case_ids, record_property,
):
    responses = {}
    case_ids = preflight_cases(
        cancel_addendum_api,
        "CAN_002",
        pending_dashboard_case_ids,
    )
    for backend, case_id in case_ids.items():
        response, body = submit_cancel(cancel_addendum_api, backend, case_id)
        assert_cancel_success(response, body, backend, case_id)
        responses[backend] = outcome(response, body)
    assert_expected_response(responses["php"], responses["csharp"], label=lambda: ("PHP and C# cancellation outcomes differ: "
        f"PHP={responses['php']}, C#={responses['csharp']}"))
    record_case_selection(record_property, case_ids)
    record_property("cancellation_outcome", json.dumps(responses, sort_keys=True))
    record_property("expected_result", "Cancellation statuses and results match")


def test_CAN_003_verify_status_after_cancellation(
    cancel_addendum_api, pending_dashboard_case_ids, record_property,
):
    case_ids = preflight_cases(
        cancel_addendum_api,
        "CAN_003",
        pending_dashboard_case_ids,
    )
    for backend, case_id in case_ids.items():
        response, body = submit_cancel(cancel_addendum_api, backend, case_id)
        assert_cancel_success(response, body, backend, case_id)
    for backend, case_id in case_ids.items():
        updated_detail = detail_body(cancel_addendum_api, backend, case_id)
        assert_completed_case(updated_detail, backend, case_id)
    record_case_selection(record_property, case_ids)
    record_property("expected_result", "Both cases remain Completed after cancellation")


def test_CAN_004_cancel_already_cancelled_request(
    cancel_addendum_api, completed_addendum_dashboard_case_ids, record_property,
):
    outcomes = {}
    case_ids = preflight_cases(
        cancel_addendum_api,
        "CAN_004",
        completed_addendum_dashboard_case_ids,
    )
    for backend, case_id in case_ids.items():
        response, body = submit_cancel(cancel_addendum_api, backend, case_id)
        assert_cancel_rejected_or_noop(
            response,
            body,
            f"{backend.upper()} repeated cancellation for case {case_id}",
        )
        outcomes[backend] = outcome(response, body)
    assert_expected_response(outcomes["php"], outcomes["csharp"], label=lambda: ("PHP and C# already-cancelled outcomes differ: "
        f"PHP={outcomes['php']}, C#={outcomes['csharp']}"))
    record_case_selection(record_property, case_ids)
    record_property("cancellation_outcome", json.dumps(outcomes, sort_keys=True))
    record_property(
        "expected_result",
        "Already-cancelled requests were rejected or handled as a no-op",
    )


def test_CAN_005_case_without_pending_addendum(
    cancel_addendum_api, completed_addendum_dashboard_case_ids, record_property,
):
    outcomes = {}
    case_ids = preflight_cases(
        cancel_addendum_api,
        "CAN_005",
        completed_addendum_dashboard_case_ids,
    )
    for backend, case_id in case_ids.items():
        response, body = submit_cancel(cancel_addendum_api, backend, case_id)
        assert_cancel_rejected_or_noop(
            response,
            body,
            f"{backend.upper()} cancellation without a pending addendum",
        )
        outcomes[backend] = outcome(response, body)
    assert_expected_response(outcomes["php"], outcomes["csharp"], label=lambda: ("PHP and C# no-pending-addendum outcomes differ: "
        f"PHP={outcomes['php']}, C#={outcomes['csharp']}"))
    record_case_selection(record_property, case_ids)
    record_property("cancellation_outcome", json.dumps(outcomes, sort_keys=True))
    record_property(
        "expected_result",
        "No-pending-addendum requests were handled without creating a request",
    )


def test_CAN_006_nonexistent_case_id(
    cancel_addendum_api, record_property,
):
    nonexistent_case_id = verified_nonexistent_case_id(cancel_addendum_api)
    assert_both_backends_reject(
        cancel_addendum_api,
        {"case_id": nonexistent_case_id},
        "nonexistent case ID",
        allow_not_found_server_error=True,
    )
    record_property("case_id", nonexistent_case_id)
    record_property("expected_result", "Both APIs reject a nonexistent case ID")


def test_CAN_007_missing_case_id(cancel_addendum_api, record_property):
    assert_both_backends_reject(
        cancel_addendum_api,
        {},
        "missing case ID",
    )
    record_property("expected_result", "Both APIs reject a request without case_id")


def test_CAN_008_null_case_id(cancel_addendum_api, record_property):
    assert_both_backends_reject(
        cancel_addendum_api,
        {"case_id": None},
        "null case ID",
    )
    record_property("expected_result", "Both APIs reject a null case_id")


def test_CAN_009_non_numeric_case_id(cancel_addendum_api, record_property):
    assert_both_backends_reject(
        cancel_addendum_api,
        {"case_id": "abc"},
        "nonnumeric case ID",
    )
    record_property("expected_result", "Both APIs reject a nonnumeric case_id")


def test_CAN_010_empty_request_body(cancel_addendum_api, record_property):
    assert_both_backends_reject(
        cancel_addendum_api,
        None,
        "empty request body",
        raw_body="",
    )
    record_property("expected_result", "Both APIs reject an empty request body")


def test_CAN_011_missing_authentication(
    cancel_addendum_api, unauthenticated_cancel_api,
    pending_dashboard_case_ids, record_property,
):
    case_id = pending_dashboard_case_ids[0]["case_id"]
    for backend in ("php", "csharp"):
        response, body = submit_cancel_payload(
            unauthenticated_cancel_api,
            backend,
            payload={"case_id": case_id},
        )
        assert_unauthenticated_rejected(
            response,
            body,
            f"{backend.upper()} missing-auth cancellation",
        )
    record_property("case_id", case_id)
    record_property("case_number", CASE_NUMBER_BY_ID.get(case_id))
    record_property(
        "expected_result",
        "Both APIs reject unauthenticated cancellation requests",
    )
