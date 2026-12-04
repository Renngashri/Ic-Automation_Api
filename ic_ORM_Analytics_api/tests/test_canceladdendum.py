"""CAN_001–CAN_011: verify cancellation of addendum requests.

Run with:
    python -m pytest tests/test_canceladdendum.py -v -s

Valid cancellation POSTs change case workflow data; all live tests are enabled
by default and can be disabled with CANCEL_ADDENDUM_TESTS_ENABLED=false.
"""

import json
import re

import pytest

pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from ..ic_config import (
    BEARER_TOKEN,
    MARKETPLACE_API_URL,
    TIMEOUT,
    WORKSPACE_API_URL,
    get_setting,
)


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




PHP_CANCEL_URL = MARKETPLACE_API_URL + "/case/cancel_addendum_request"
CSHARP_CANCEL_URL = WORKSPACE_API_URL + "/case/cancel_addendum_request"
PHP_CLINICAL_DASHBOARD_URL = MARKETPLACE_API_URL + "/clinical_dashboard"
PHP_DETAIL_URL = MARKETPLACE_API_URL + "/case/{case_id}"
CSHARP_DETAIL_URL = WORKSPACE_API_URL + "/case/{case_id}"
TESTS_ENABLED = get_setting(
    "CANCEL_ADDENDUM_TESTS_ENABLED", "true"
).strip().lower()
PHP_USER_ID = get_setting("CANCEL_ADDENDUM_PHP_USER_ID", "4110").strip()
NONEXISTENT_CASE_ID = get_setting(
    "CANCEL_ADDENDUM_NONEXISTENT_CASE_ID", "2147483647"
).strip()
CLINICAL_DASHBOARD_FILTERS = {
    "case_status": "completed",
    "difference": 330,
    "from": get_setting("CANCEL_ADDENDUM_FROM_DATE", "10-18-2026").strip(),
    "ic_id": "",
    "limit": 0,
    "sweep_status": "addendum_request_pending",
    "time": "23:59:59",
    "to": get_setting("CANCEL_ADDENDUM_TO_DATE", "11-16-2026").strip(),
}
CASE_PAIRS = {
    "CAN_004": (
        get_setting("CANCEL_ADDENDUM_CAN_004_PHP_CASE_ID", "2009261").strip(),
        get_setting("CANCEL_ADDENDUM_CAN_004_CSHARP_CASE_ID", "2009293").strip(),
    ),
    "CAN_005": (
        get_setting("CANCEL_ADDENDUM_CAN_005_PHP_CASE_ID", "").strip(),
        get_setting("CANCEL_ADDENDUM_CAN_005_CSHARP_CASE_ID", "").strip(),
    ),
}
PENDING_FIELDS = {
    "addendumrequestreason",
    "addendumrequestedat",
    "addendumrequestrad",
}
PENDING_FLAGS = {"requeststatus", "pending", "isaddendumpending"}
DISCOVERED_CASE_INDEX = {
    "CAN_001": {"php": 0, "csharp": 1},
    "CAN_002": {"php": 2, "csharp": 3},
    "CAN_003": {"php": 4, "csharp": 5},
    "CAN_005": {"php": 0, "csharp": 1},
}
MAX_DISCOVERED_CASES = max(
    index
    for backend_indexes in DISCOVERED_CASE_INDEX.values()
    for index in backend_indexes.values()
) + 1
COMPLETED_CASE_INDEX = DISCOVERED_CASE_INDEX["CAN_005"]
MAX_COMPLETED_CASES = max(COMPLETED_CASE_INDEX.values()) + 1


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


def clinical_dashboard_body(response):
    content_type = response.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        messages = []
        for line in response.text().splitlines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload:
                try:
                    messages.append(json.loads(payload))
                except ValueError:
                    pytest.fail(
                        "Clinical dashboard returned invalid event-stream JSON",
                        pytrace=False,
                    )
        assert messages, "Clinical dashboard returned no event-stream data"
        assert_success_body(messages, "clinical_dashboard_body")
        return messages
    body = parse_json(response, "Clinical dashboard")
    assert isinstance(body, (dict, list)), (
        "Clinical dashboard returned an empty or invalid response"
    )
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


def case_id_for(scenario, backend, discovered_case_ids=None):
    case_indexes = (
        COMPLETED_CASE_INDEX
        if scenario == "CAN_005"
        else DISCOVERED_CASE_INDEX.get(scenario)
    )
    if case_indexes is not None:
        discovered_index = case_indexes[backend]
        required_count = (
            MAX_COMPLETED_CASES
            if scenario == "CAN_005"
            else MAX_DISCOVERED_CASES
        )
        if not discovered_case_ids or len(discovered_case_ids) <= discovered_index:
            pytest.skip(
                f"The clinical dashboard returned fewer than "
                f"{required_count} distinct cases for {scenario}"
            )
        return discovered_case_ids[discovered_index]

    index = 0 if backend == "php" else 1
    raw_id = CASE_PAIRS[scenario][index]
    if not raw_id:
        other_id = CASE_PAIRS[scenario][1 - index]
        if other_id:
            raw_id = other_id
    if not raw_id:
        pytest.skip(
            f"Set CANCEL_ADDENDUM_{scenario}_{backend.upper()}_CASE_ID "
            "to a dedicated test case ID"
        )
    if not raw_id.isdigit() or int(raw_id) <= 0:
        pytest.fail(
            f"CANCEL_ADDENDUM_{scenario}_{backend.upper()}_CASE_ID "
            "must be a positive numeric ID"
        )
    return int(raw_id)


def dashboard_case_ids(api, sweep_status, required_count):
    filters = dict(CLINICAL_DASHBOARD_FILTERS)
    filters["sweep_status"] = sweep_status
    response = checked_api_call(api.post,
        PHP_CLINICAL_DASHBOARD_URL,
        data=json.dumps(filters),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )
    assert response.status == 200, (
        f"PHP clinical dashboard ({sweep_status}) returned HTTP {response.status}"
    )
    body = clinical_dashboard_body(response)
    assert not has_application_error(body), (
        f"PHP clinical dashboard ({sweep_status}) reported an API error: "
        + "; ".join(response_messages(body))
    )

    case_ids = []
    seen = set()
    for record in walk_dicts(body):
        normalized = {compact_key(key): value for key, value in record.items()}
        case_id = normalized.get("caseid")
        if case_id is None:
            continue
        case_id = str(case_id).strip()
        if not case_id.isdigit() or int(case_id) <= 0 or case_id in seen:
            continue
        case_ids.append(int(case_id))
        seen.add(case_id)
        if len(case_ids) == required_count:
            break
    return case_ids


def assert_cases_absent_from_dashboard(api, case_ids, label):
    pending_ids = set(
        dashboard_case_ids(
            api,
            "addendum_request_pending",
            required_count=None,
        )
    )
    still_pending = {
        backend: case_id
        for backend, case_id in case_ids.items()
        if case_id in pending_ids
    }
    assert not still_pending, (
        f"{label}: cases are still listed as pending addendum requests: "
        f"{still_pending}"
    )


@pytest.fixture(scope="module")
def pending_dashboard_case_ids(cancel_addendum_api):
    return dashboard_case_ids(
        cancel_addendum_api,
        "addendum_request_pending",
        MAX_DISCOVERED_CASES,
    )


@pytest.fixture(scope="module")
def completed_addendum_dashboard_case_ids(cancel_addendum_api):
    return dashboard_case_ids(
        cancel_addendum_api,
        "addendum_request_completed",
        MAX_COMPLETED_CASES,
    )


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


def addendum_pending_state(detail):
    explicit_flags = []
    request_values = []
    for record in walk_dicts(detail):
        for key, value in record.items():
            normalized = compact_key(key)
            if normalized in PENDING_FLAGS:
                if value in (True, 1, "1", "true", "True", "pending", "Pending"):
                    explicit_flags.append(True)
                elif value in (False, 0, "0", "false", "False", "cancelled", "canceled"):
                    explicit_flags.append(False)
            elif normalized in PENDING_FIELDS:
                if value not in (None, "", [], {}):
                    request_values.append(value)
            elif normalized == "addendum" and value not in (None, "", [], {}):
                request_values.append(value)
    if any(explicit_flags):
        return True
    if request_values:
        return True
    if explicit_flags:
        return False
    return None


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


def require_pending_addendum(detail, backend, case_id):
    state = addendum_pending_state(detail)
    if state is not True:
        reason = (
            "no pending addendum was found"
            if state is False
            else "the detail response does not expose a pending-addendum indicator"
        )
        pytest.skip(
            f"{backend.upper()} case {case_id} cannot be used: {reason}"
        )


def preflight_cases(
    api, scenario, require_pending, discovered_case_ids=None,
):
    case_ids = {
        backend: case_id_for(scenario, backend, discovered_case_ids)
        for backend in ("php", "csharp")
    }
    details = {
        backend: detail_body(api, backend, case_id)
        for backend, case_id in case_ids.items()
    }
    for backend, case_id in case_ids.items():
        detail = details[backend]
        assert_completed_case(detail, backend, case_id)
        if require_pending is True:
            require_pending_addendum(detail, backend, case_id)
    return case_ids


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


def assert_invalid_cancel_request(response, body, label):
    assert response.status < 500, (
        f"{label} returned server error HTTP {response.status}"
    )
    if response.status >= 400 or has_application_error(body):
        return
    response_text = response.text()
    messages = " ".join(response_messages(body) + [response_text]).casefold()
    assert re.search(
        r"\b(invalid|missing|required|not found|does not exist|"
        r"validation|case id|case_id)\b",
        messages,
    ), f"{label} was not rejected: HTTP {response.status}, body={body!r}"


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


def assert_both_backends_reject(api, payload, label, raw_body=None):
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
        )


def test_CAN_001_cancel_valid_pending_addendum(
    cancel_addendum_api, pending_dashboard_case_ids, record_property,
):
    case_ids = preflight_cases(
        cancel_addendum_api,
        "CAN_001",
        True,
        pending_dashboard_case_ids,
    )
    for backend, case_id in case_ids.items():
        response, body = submit_cancel(cancel_addendum_api, backend, case_id)
        assert_cancel_success(response, body, backend, case_id)
    record_property("case_ids", json.dumps(case_ids, sort_keys=True))
    record_property("expected_result", "Pending addendum requests were cancelled")


def test_CAN_002_compare_cancellation_responses(
    cancel_addendum_api, pending_dashboard_case_ids, record_property,
):
    responses = {}
    case_ids = preflight_cases(
        cancel_addendum_api,
        "CAN_002",
        True,
        pending_dashboard_case_ids,
    )
    for backend, case_id in case_ids.items():
        response, body = submit_cancel(cancel_addendum_api, backend, case_id)
        assert_cancel_success(response, body, backend, case_id)
        responses[backend] = outcome(response, body)
    assert_expected_response(responses["php"], responses["csharp"], label=lambda: ("PHP and C# cancellation outcomes differ: "
        f"PHP={responses['php']}, C#={responses['csharp']}"))
    record_property("cancellation_outcome", json.dumps(responses, sort_keys=True))
    record_property("expected_result", "Cancellation statuses and results match")


def test_CAN_003_verify_status_after_cancellation(
    cancel_addendum_api, pending_dashboard_case_ids, record_property,
):
    case_ids = preflight_cases(
        cancel_addendum_api,
        "CAN_003",
        True,
        pending_dashboard_case_ids,
    )
    for backend, case_id in case_ids.items():
        response, body = submit_cancel(cancel_addendum_api, backend, case_id)
        assert_cancel_success(response, body, backend, case_id)
    for backend, case_id in case_ids.items():
        updated_detail = detail_body(cancel_addendum_api, backend, case_id)
        assert_completed_case(updated_detail, backend, case_id)
    assert_cases_absent_from_dashboard(
        cancel_addendum_api,
        case_ids,
        "Post-cancellation verification",
    )
    record_property("case_ids", json.dumps(case_ids, sort_keys=True))
    record_property("expected_result", "Both cases no longer have pending addenda")


def test_CAN_004_cancel_already_cancelled_request(
    cancel_addendum_api, record_property,
):
    outcomes = {}
    case_ids = preflight_cases(cancel_addendum_api, "CAN_004", None)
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
        None,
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
    assert_cases_absent_from_dashboard(
        cancel_addendum_api,
        case_ids,
        "No-pending-addendum verification",
    )
    assert_expected_response(outcomes["php"], outcomes["csharp"], label=lambda: ("PHP and C# no-pending-addendum outcomes differ: "
        f"PHP={outcomes['php']}, C#={outcomes['csharp']}"))
    record_property("cancellation_outcome", json.dumps(outcomes, sort_keys=True))
    record_property(
        "expected_result",
        "No-pending-addendum requests were handled without creating a request",
    )


def test_CAN_006_nonexistent_case_id(cancel_addendum_api, record_property):
    assert NONEXISTENT_CASE_ID.isdigit() and int(NONEXISTENT_CASE_ID) > 0, (
        "CANCEL_ADDENDUM_NONEXISTENT_CASE_ID must be a positive numeric ID"
    )
    assert_both_backends_reject(
        cancel_addendum_api,
        {"case_id": int(NONEXISTENT_CASE_ID)},
        "nonexistent case ID",
    )
    record_property("case_id", NONEXISTENT_CASE_ID)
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
    cancel_addendum_api, unauthenticated_cancel_api, record_property,
):
    assert NONEXISTENT_CASE_ID.isdigit() and int(NONEXISTENT_CASE_ID) > 0, (
        "CANCEL_ADDENDUM_NONEXISTENT_CASE_ID must be a positive numeric ID"
    )
    for backend in ("php", "csharp"):
        response, body = submit_cancel_payload(
            unauthenticated_cancel_api,
            backend,
            payload={"case_id": int(NONEXISTENT_CASE_ID)},
        )
        assert_unauthenticated_rejected(
            response,
            body,
            f"{backend.upper()} missing-auth cancellation",
        )
    record_property("case_id", NONEXISTENT_CASE_ID)
    record_property(
        "expected_result",
        "Both APIs reject unauthenticated cancellation requests",
    )
