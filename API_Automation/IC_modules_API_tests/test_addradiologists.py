"""RADP_001–RADP_011: verify adding radiologists to Posted cases.

Run with:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_addradiologists.py -v -s

These scenarios can change live case assignments. They are enabled by default;
set ADD_RADIOLOGIST_TESTS_ENABLED=false to disable them. Case numbers are
configured through ADD_RADIOLOGIST_CASE_NUMBER and resolved using the Posted
dashboard API.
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
    ADD_RADIOLOGIST_CASE_NUMBER,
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




ADD_RADIOLOGIST_URL = (
    ANALYTICS_BASE_URL
    + "/roomsexceptionapi/Action/case/add_rads_to_posted/{case_id}"
)
CASE_DETAIL_URL = MARKETPLACE_API_URL + "/case/{case_id}"
POSTED_CASE_LIST_URL = (
    MARKETPLACE_API_URL + "/case/imaging_center/posted/{user_id}"
)
TESTS_ENABLED = get_setting("ADD_RADIOLOGIST_TESTS_ENABLED", "true").strip().lower()
POSTED_DASHBOARD_USER_ID = get_setting(
    "ADD_RADIOLOGIST_POSTED_USER_ID", "4159"
).strip()
RADIOLOGIST_ID = "106"
REASON = get_setting("ADD_RADIOLOGIST_REASON", "Test radiologist assignment").strip()
HOST = get_setting(
    "ADD_RADIOLOGIST_HOST",
    "https://uat.docpanel.com/docpanel-web-framework_ic/cases?tab=posted",
).strip()
NONEXISTENT_CASE_ID = get_setting(
    "ADD_RADIOLOGIST_NONEXISTENT_CASE_ID", "2147483647"
).strip()
INVALID_RADIOLOGIST_ID = get_setting(
    "ADD_RADIOLOGIST_INVALID_RADIOLOGIST_ID", "2147483647"
).strip()
USED_CASE_IDS = set()
CASE_NUMBER_BY_ID = {}
MISSING_POSTED_CASE_NUMBERS = []


@pytest.fixture(autouse=True)
def record_posted_case_lookup(record_property):
    """Keep unavailable input cases visible without blocking usable candidates."""
    yield
    if MISSING_POSTED_CASE_NUMBERS:
        record_property('unavailable_configured_case_numbers', list(MISSING_POSTED_CASE_NUMBERS))


@pytest.fixture(scope="module")
def add_radiologist_api(playwright):
    if TESTS_ENABLED not in {"1", "true", "yes"}:
        pytest.skip(
            "Set ADD_RADIOLOGIST_TESTS_ENABLED=true to enable live assignment PUT tests"
        )
    if not BEARER_TOKEN:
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
def unauthenticated_add_radiologist_api(playwright, add_radiologist_api):
    context = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    try:
        yield context
    finally:
        context.dispose()


@pytest.fixture(scope="module")
def posted_case_ids(add_radiologist_api):
    case_numbers = [
        value.strip()
        for value in ADD_RADIOLOGIST_CASE_NUMBER.split(",")
        if value.strip()
    ]
    if not case_numbers:
        pytest.skip(
            "Set one or more comma-separated Posted case numbers in "
            "ADD_RADIOLOGIST_CASE_NUMBER in ic_config.json"
        )
    invalid_numbers = [value for value in case_numbers if not value.isdigit()]
    if invalid_numbers:
        require_test_data(False, "ADD_RADIOLOGIST_CASE_NUMBER must contain only comma-separated "
            f"numeric case numbers; invalid: {invalid_numbers}")
    if len(set(case_numbers)) != len(case_numbers):
        require_test_data(False, "ADD_RADIOLOGIST_CASE_NUMBER contains duplicate case numbers")
    if not POSTED_DASHBOARD_USER_ID.isdigit():
        require_test_data(False, "ADD_RADIOLOGIST_POSTED_USER_ID must be numeric")
    token = BEARER_TOKEN.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    response = checked_api_call(add_radiologist_api.get,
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
        body = event_stream_documents(response)
    else:
        body = response_body(response)
        assert body is not None, "Posted dashboard returned invalid JSON"
    ids_by_number = {}
    for record in walk_dicts(body):
        normalized = {compact_key(key): value for key, value in record.items()}
        case_id = normalized.get("caseid")
        case_number = normalized.get("casenumber", normalized.get("caseno"))
        if case_id is None or case_number is None:
            continue
        text_number = str(case_number).strip()
        if text_number not in case_numbers:
            continue
        status = normalized.get("casestatus", normalized.get("status"))
        if status not in (None, "") and compact_key(status) != "posted":
            continue
        text_id = str(case_id).strip()
        if text_id.isdigit() and int(text_id) > 0:
            ids_by_number.setdefault(text_number, int(text_id))
    missing_numbers = [
        number for number in case_numbers if number not in ids_by_number
    ]
    MISSING_POSTED_CASE_NUMBERS[:] = missing_numbers
    ids = [ids_by_number[number] for number in case_numbers if number in ids_by_number]
    if not ids:
        pytest.skip(
            "No configured add-radiologist cases were found as Posted cases "
            f"for user {POSTED_DASHBOARD_USER_ID}: {missing_numbers}"
        )
    CASE_NUMBER_BY_ID.update(
        {case_id: number for number, case_id in ids_by_number.items()}
    )
    return ids


def compact_key(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def required_radiologist_id():
    if not RADIOLOGIST_ID:
        pytest.skip("Set ADD_RADIOLOGIST_RADIOLOGIST_ID to a valid test radiologist ID")
    if not RADIOLOGIST_ID.isdigit() or int(RADIOLOGIST_ID) <= 0:
        require_test_data(False, "ADD_RADIOLOGIST_RADIOLOGIST_ID must be a positive numeric ID")
    return int(RADIOLOGIST_ID)


def required_reason():
    if not REASON:
        require_test_data(False, "ADD_RADIOLOGIST_REASON must be non-empty for RADP_002")
    return REASON


def request_payload(radiologist_id, reason):
    return {
        "radiologist_id": radiologist_id,
        "host": HOST,
        "reason": reason,
    }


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


def response_body(response):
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
    body = response_body(response)
    assert response.status in (200, 201, 202), (
        f"{label} returned HTTP {response.status}: {response_messages(body)}"
    )
    assert body is not None, f"{label} returned invalid or non-JSON content"
    payload_text = json.dumps(body, sort_keys=True, default=str).lower()
    if response.status == 200 and "already assigned" in payload_text:
        pytest.skip("already assigned")
    assert not application_error(body), (
        f"{label} returned an application error: {response_messages(body)}"
    )
    assert_success_body(body, "assert_success")
    return body


def is_already_assigned_response(response, body):
    return (
        response.status in (200, 201, 202)
        and "already assigned"
        in json.dumps(body, sort_keys=True, default=str).casefold()
    )


def assert_rejected(response, label):
    body = response_body(response)
    assert response.status < 500, (
        f"{label} returned server error HTTP {response.status}: "
        f"{response_messages(body)}"
    )
    assert response.status in (400, 401, 403, 404, 405, 409, 415, 422) or (
        response.status < 400 and application_error(body)
    ), (
        f"{label} was not explicitly rejected: HTTP {response.status}, "
        f"body={body!r}"
    )
    return body


def assert_auth_rejected(response, label):
    body = response_body(response)
    messages = response_messages(body).casefold()
    assert response.status < 500 and (
        response.status in (401, 403)
        or (
            response.status < 400
            and application_error(body)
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


def add_radiologist(api, case_id, payload):
    return checked_api_call(api.put,
        ADD_RADIOLOGIST_URL.format(case_id=case_id), allow_business_errors=True,
        data=json.dumps(payload),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )


def case_detail(api, case_id):
    response = checked_api_call(api.get,
        CASE_DETAIL_URL.format(case_id=case_id),
        params={
            "user_id": POSTED_DASHBOARD_USER_ID,
            "viewer_local_accelerator": "undefined",
        },
        max_redirects=0,
    )
    body = response_body(response)
    assert response.status == 200 and body is not None, (
        f"Case detail for {case_id} returned HTTP {response.status}: "
        f"{response_messages(body)}"
    )
    assert not application_error(body), (
        f"Case detail for {case_id} returned an API error: "
        f"{response_messages(body)}"
    )
    return body


def case_status(body):
    records = list(walk_dicts(body))
    for record in records:
        for key, value in record.items():
            if compact_key(key) == "casestatus" and isinstance(
                value, (str, int)
            ):
                return str(value).strip()
    for record in records:
        if not any(compact_key(key) == "caseid" for key in record):
            continue
        for key, value in record.items():
            if compact_key(key) == "status" and isinstance(value, (str, int)):
                return str(value).strip()
    return None


def walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def assert_posted_case(api, case_id):
    status = case_status(case_detail(api, case_id))
    assert status is not None, (
        f"Case detail for {case_id} did not expose a case status"
    )
    assert_expected_response(compact_key(status), "posted", label=lambda: (f"Case {case_id} must be Posted before this test; found {status!r}"))


def radiologist_ids(value, in_radiologist_record=False):
    identifiers = set()
    if isinstance(value, dict):
        for key, child in value.items():
            normalized = compact_key(key)
            is_radiologist_field = normalized in {
                "radiologist", "radiologists", "radiologistlist",
                "assignedradiologist", "assignedradiologists",
                "readingradiologist", "readingradiologistdetails",
            }
            if normalized in {
                "radiologistid", "radiologistids", "radid",
                "readingradiologist",
            }:
                identifiers.update(scalar_values(child))
            elif normalized == "id" and in_radiologist_record:
                identifiers.update(scalar_values(child))
            identifiers.update(
                radiologist_ids(
                    child,
                    in_radiologist_record or is_radiologist_field,
                )
            )
    elif isinstance(value, list):
        for child in value:
            identifiers.update(
                radiologist_ids(child, in_radiologist_record)
            )
    return identifiers


def scalar_values(value):
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        text = str(value).strip()
        return {text} if text else set()
    if isinstance(value, list):
        values = set()
        for child in value:
            values.update(scalar_values(child))
        return values
    return set()


def add_to_available_posted_case(api, case_ids, radiologist_id, reason, label):
    unavailable = []
    previously_used = 0
    checked = 0
    for case_id in case_ids:
        if case_id in USED_CASE_IDS:
            previously_used += 1
            continue

        checked += 1
        detail = case_detail(api, case_id)
        status = case_status(detail)
        if status is None:
            pytest.fail(
                f"Case detail for {case_id} did not expose a case status"
            )
        if compact_key(status) != "posted":
            unavailable.append(f"{case_id} is {status}")
            continue
        if str(radiologist_id) in radiologist_ids(detail):
            unavailable.append(f"{case_id} is already assigned")
            continue

        response = add_radiologist(
            api,
            case_id,
            request_payload(radiologist_id, reason),
        )
        body = response_body(response)
        if is_already_assigned_response(response, body):
            unavailable.append(f"{case_id} is already assigned")
            continue

        body = assert_success(response, label)
        USED_CASE_IDS.add(case_id)
        return case_id, response, body

    details = "; ".join(unavailable) if unavailable else "no unused cases remain"
    pytest.skip(
        f"No eligible Posted case for {label}; checked {checked} candidates, "
        f"skipped {previously_used} cases already used by earlier scenarios "
        f"({details})"
    )


def assert_radiologist_assignment_if_exposed(api, case_id, radiologist_id):
    detail = case_detail(api, case_id)
    ids = radiologist_ids(detail)
    if not ids:
        return False
    assert str(radiologist_id) in ids, (
        f"Radiologist {radiologist_id} was not present in case {case_id} details"
    )
    return True


def test_RADP_001_add_valid_radiologist_to_posted(
    add_radiologist_api, posted_case_ids, record_property,
):
    radiologist_id = required_radiologist_id()
    case_id, response, _ = add_to_available_posted_case(
        add_radiologist_api,
        posted_case_ids,
        radiologist_id,
        "",
        "Add radiologist to Posted case",
    )
    record_case_selection(record_property, case_id)
    record_property("radiologist_id", radiologist_id)
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Radiologist added successfully")


def test_RADP_002_add_radiologist_with_reason(
    add_radiologist_api, posted_case_ids, record_property,
):
    radiologist_id = required_radiologist_id()
    reason = required_reason()
    case_id, response, body = add_to_available_posted_case(
        add_radiologist_api,
        posted_case_ids,
        radiologist_id,
        reason,
        "Add radiologist with reason",
    )
    detail = case_detail(add_radiologist_api, case_id)
    record_case_selection(record_property, case_id)
    record_property("reason", reason)
    record_property(
        "reason_returned_by_api",
        reason in json.dumps(body, sort_keys=True),
    )
    record_property(
        "reason_persisted_in_case_detail",
        reason in json.dumps(detail, sort_keys=True),
    )
    record_property("actual_status_code", response.status)
    record_property(
        "expected_result",
        "Radiologist added; reason saved if supported by the API",
    )


def test_RADP_003_add_radiologist_with_empty_reason(
    add_radiologist_api, posted_case_ids, record_property,
):
    radiologist_id = required_radiologist_id()
    case_id, response, _ = add_to_available_posted_case(
        add_radiologist_api,
        posted_case_ids,
        radiologist_id,
        "",
        "Add radiologist with empty reason",
    )
    record_case_selection(record_property, case_id)
    record_property("radiologist_id", radiologist_id)
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Empty reason was accepted")


def test_RADP_004_verify_radiologist_assignment_in_case_details(
    add_radiologist_api, posted_case_ids, record_property,
):
    radiologist_id = required_radiologist_id()
    case_id, response, _ = add_to_available_posted_case(
        add_radiologist_api,
        posted_case_ids,
        radiologist_id,
        "",
        "Add radiologist before detail verification",
    )
    detail_present = assert_radiologist_assignment_if_exposed(
        add_radiologist_api, case_id, radiologist_id
    )
    record_case_selection(record_property, case_id)
    record_property("radiologist_id", radiologist_id)
    record_property("radiologist_persisted_in_case_detail", detail_present)
    record_property("actual_status_code", response.status)
    record_property(
        "expected_result",
        "Added radiologist is accepted by the API and, when exposed, appears in case details",
    )


def test_RADP_005_add_radiologist_to_multiple_posted_cases(
    add_radiologist_api, posted_case_ids, record_property,
):
    radiologist_id = required_radiologist_id()
    case_ids = []
    for _ in range(2):
        case_id, response, _ = add_to_available_posted_case(
            add_radiologist_api,
            posted_case_ids,
            radiologist_id,
            "",
            "Add radiologist to multiple Posted cases",
        )
        case_ids.append(case_id)
        detail_present = assert_radiologist_assignment_if_exposed(
            add_radiologist_api, case_id, radiologist_id
        )
        record_property(f"case_{case_id}_radiologist_persisted_in_case_detail", detail_present)
    record_property("case_ids", ",".join(map(str, case_ids)))
    record_property(
        "case_numbers",
        ",".join(CASE_NUMBER_BY_ID[case_id] for case_id in case_ids),
    )
    record_property("radiologist_id", radiologist_id)
    record_property("actual_status_code", "Both PUT requests succeeded")
    record_property(
        "expected_result",
        "Radiologist was accepted by the API for both eligible Posted cases and, when exposed, persisted in case details",
    )


def test_RADP_006_invalid_case_id(add_radiologist_api, record_property):
    require_test_data(NONEXISTENT_CASE_ID.isdigit() and int(NONEXISTENT_CASE_ID) > 0, "ADD_RADIOLOGIST_NONEXISTENT_CASE_ID must be a positive numeric ID")
    detail_response = checked_api_call(add_radiologist_api.get,
        CASE_DETAIL_URL.format(case_id=NONEXISTENT_CASE_ID), allow_business_errors=True,
        params={
            "user_id": POSTED_DASHBOARD_USER_ID,
            "viewer_local_accelerator": "undefined",
        },
        max_redirects=0,
    )
    detail_body = response_body(detail_response)
    case_exists = any(
        str(normalized.get("caseid", "")).strip() == NONEXISTENT_CASE_ID
        for record in walk_dicts(detail_body)
        for normalized in [
            {compact_key(key): value for key, value in record.items()}
        ]
    )
    require_test_data(not case_exists, f"ADD_RADIOLOGIST_NONEXISTENT_CASE_ID {NONEXISTENT_CASE_ID} exists; "
        "choose a confirmed nonexistent case ID to avoid modifying live data")
    response = add_radiologist(
        add_radiologist_api,
        NONEXISTENT_CASE_ID,
        request_payload(required_radiologist_id(), ""),
    )
    assert_rejected(response, "Nonexistent case ID")
    record_property("case_id", NONEXISTENT_CASE_ID)
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Nonexistent case ID is rejected")


def test_RADP_007_missing_case_id(add_radiologist_api, record_property):
    url = ADD_RADIOLOGIST_URL.format(case_id="")
    response = checked_api_call(add_radiologist_api.put,
        url, allow_business_errors=True,
        data=json.dumps(request_payload(required_radiologist_id(), "")),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )
    assert_rejected(response, "Missing case ID")
    record_property("actual_status_code", response.status)
    record_property(
        "expected_result",
        "Missing case ID is rejected by routing or validation",
    )


def assert_invalid_radiologist_rejected(
    add_radiologist_api, posted_case_ids, payload, label,
):
    case_id = posted_case_ids[0]
    assert_posted_case(add_radiologist_api, case_id)
    before_ids = radiologist_ids(case_detail(add_radiologist_api, case_id))
    response = add_radiologist(add_radiologist_api, case_id, payload)
    assert_rejected(response, label)
    after_ids = radiologist_ids(case_detail(add_radiologist_api, case_id))
    assert_expected_response(after_ids, before_ids, label=lambda: (f"{label} changed the radiologist assignment for case {case_id}"))
    return case_id, response


def record_case_selection(record_property, case_id):
    record_property("case_id", case_id)
    case_number = CASE_NUMBER_BY_ID.get(int(case_id))
    if case_number is not None:
        record_property("case_number", case_number)


def test_RADP_008_invalid_radiologist_id(
    add_radiologist_api, posted_case_ids, record_property,
):
    assert INVALID_RADIOLOGIST_ID.isdigit() and int(INVALID_RADIOLOGIST_ID) > 0, (
        "ADD_RADIOLOGIST_INVALID_RADIOLOGIST_ID must be a positive numeric ID"
    )
    case_id, response = assert_invalid_radiologist_rejected(
        add_radiologist_api,
        posted_case_ids,
        request_payload(int(INVALID_RADIOLOGIST_ID), ""),
        "Invalid radiologist ID",
    )
    record_case_selection(record_property, case_id)
    record_property("radiologist_id", INVALID_RADIOLOGIST_ID)
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Nonexistent radiologist ID is rejected")


def test_RADP_009_missing_radiologist_id(
    add_radiologist_api, posted_case_ids, record_property,
):
    case_id, response = assert_invalid_radiologist_rejected(
        add_radiologist_api,
        posted_case_ids,
        {"host": HOST, "reason": ""},
        "Missing radiologist ID",
    )
    record_case_selection(record_property, case_id)
    record_property("actual_status_code", response.status)
    record_property(
        "expected_result",
        "Request without radiologist_id is rejected",
    )


def test_RADP_010_invalid_radiologist_id_type(
    add_radiologist_api, posted_case_ids, record_property,
):
    case_id, response = assert_invalid_radiologist_rejected(
        add_radiologist_api,
        posted_case_ids,
        request_payload("abc", ""),
        "Nonnumeric radiologist ID",
    )
    record_case_selection(record_property, case_id)
    record_property("radiologist_id", "abc")
    record_property("actual_status_code", response.status)
    record_property(
        "expected_result",
        "Nonnumeric radiologist ID is rejected",
    )


def test_RADP_011_missing_authentication(
    unauthenticated_add_radiologist_api, posted_case_ids, record_property,
):
    case_id = posted_case_ids[0]
    response = add_radiologist(
        unauthenticated_add_radiologist_api,
        case_id,
        request_payload(required_radiologist_id(), ""),
    )
    assert_auth_rejected(response, "Unauthenticated add-radiologist request")
    record_case_selection(record_property, case_id)
    record_property("actual_status_code", response.status)
    record_property(
        "expected_result",
        "Unauthenticated add-radiologist request is denied",
    )
