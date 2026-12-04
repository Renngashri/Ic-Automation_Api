"""ADD_001–ADD_014: compare addendum request validation and persistence."""

import json
import random
import re

import pytest

pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from ..ic_config import (
    BASE_URL,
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




PHP_ADDENDUM_REQUEST_URL = MARKETPLACE_API_URL + "/case/addendum_request"
CSHARP_ADDENDUM_REQUEST_URL = WORKSPACE_API_URL + "/case/addendum_request"
PHP_DETAIL_URL = MARKETPLACE_API_URL + "/case/{case_id}"
CSHARP_DETAIL_URL = WORKSPACE_API_URL + "/case/{case_id}"
COMPLETED_CASES_URL = MARKETPLACE_API_URL + "/case/imaging_center/completed/{user_id}"
TESTS_ENABLED = get_setting(
    "ADDENDUM_REQUEST_TESTS_ENABLED", "true"
).strip().lower()
COMPLETED_DASHBOARD_USER_ID = get_setting(
    "ADDENDUM_REQUEST_DASHBOARD_USER_ID", "4159"
).strip()
PHP_CASE_ID = get_setting("ADDENDUM_REQUEST_PHP_CASE_ID", "").strip()
CSHARP_CASE_ID = get_setting("ADDENDUM_REQUEST_CSHARP_CASE_ID", "").strip()
NONEXISTENT_CASE_ID = get_setting(
    "ADDENDUM_REQUEST_NONEXISTENT_CASE_ID", "2147483647"
).strip()
PHP_USER_ID = get_setting("ADDENDUM_REQUEST_PHP_USER_ID", "4110").strip()
HOST = get_setting("ADDENDUM_REQUEST_HOST", BASE_URL + "/web/").strip()
REQUEST_TYPE = get_setting(
    "ADDENDUM_REQUEST_TYPE", "Additional Comparison,"
)
REQUEST_REASON = get_setting(
    "ADDENDUM_REQUEST_REASON",
    "Addendum Request Type : Additional Comparison,\n"
    "Requested By : Rengashri Palanivel\n"
    "Addendum Request Reason : test",
)
RAD_ID = get_setting("ADDENDUM_REQUEST_RAD_ID", "4113").strip()
RAD_TYPE = get_setting("ADDENDUM_REQUEST_RAD_TYPE", "same").strip()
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
    "sort_type": "desc",
    "sort_column": "study_date",
    "tag_order": "",
}


@pytest.fixture(scope="module")
def addendum_request_api(playwright):
    if TESTS_ENABLED not in {"1", "true", "yes"}:
        pytest.skip(
            "Set ADDENDUM_REQUEST_TESTS_ENABLED=true to enable live addendum POSTs"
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
def unauthenticated_addendum_request_api(playwright, addendum_request_api):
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


def response_messages(body):
    keys = {"message", "msg", "sysmsg", "detail", "title"}
    messages = []
    for record in walk_dicts(body):
        for key, value in record.items():
            if compact_key(key) in keys and isinstance(value, (str, int)):
                message = " ".join(str(value).split())
                if message:
                    messages.append(message.casefold())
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


def assert_success(result, backend):
    response = result["response"]
    body = result["body"]
    assert response.status in (200, 201, 202), (
        f"{backend.upper()} addendum request returned HTTP {response.status}: "
        f"{response_messages(body)}"
    )
    assert body is not None, (
        f"{backend.upper()} addendum request returned invalid or non-JSON content"
    )
    assert not has_application_error(body), (
        f"{backend.upper()} addendum request returned an application error: "
        f"{response_messages(body)}"
    )
    assert_success_body(body, "assert_success")


def normalized_response_fields(body):
    ignored = {
        "message", "msg", "sysmsg", "detail", "title",
        "caseid", "addendumrequestid", "requestid", "correlationid",
        "traceid", "createdat", "updatedat", "timestamp",
    }
    if isinstance(body, dict):
        return {
            compact_key(key): normalized_response_fields(value)
            for key, value in body.items()
            if compact_key(key) not in ignored
        }
    if isinstance(body, list):
        return [normalized_response_fields(value) for value in body]
    if isinstance(body, str):
        return " ".join(body.split()).casefold()
    return body


def case_id(backend):
    raw_id = PHP_CASE_ID if backend == "php" else CSHARP_CASE_ID
    setting = (
        "ADDENDUM_REQUEST_PHP_CASE_ID"
        if backend == "php"
        else "ADDENDUM_REQUEST_CSHARP_CASE_ID"
    )
    if not raw_id:
        pytest.skip(f"Set {setting} to an eligible Completed case ID")
    if not raw_id.isdigit() or int(raw_id) <= 0:
        pytest.fail(f"{setting} must be a positive numeric ID")
    return int(raw_id)


def completed_case_rows(api):
    if not COMPLETED_DASHBOARD_USER_ID.isdigit():
        pytest.fail("ADDENDUM_REQUEST_DASHBOARD_USER_ID must be numeric")
    response = checked_api_call(api.get,
        COMPLETED_CASES_URL.format(user_id=COMPLETED_DASHBOARD_USER_ID),
        params=COMPLETED_CASE_QUERY,
        max_redirects=0,
    )
    body = response_body(response)
    assert response.status == 200 and isinstance(body, dict), (
        f"Completed cases dashboard returned HTTP {response.status}: "
        f"{response_messages(body)}"
    )
    assert not has_application_error(body), (
        "Completed cases dashboard returned an API error: "
        f"{response_messages(body)}"
    )
    rows = body.get("content")
    assert isinstance(rows, list), (
        "Completed cases dashboard response content must be a list"
    )
    return [
        row for row in rows
        if isinstance(row, dict)
        and str(row.get("case_status", row.get("status", ""))).strip().casefold()
        == "completed"
        and str(row.get("case_id", row.get("caseId", "")) or "").isdigit()
        and int(row.get("case_id", row.get("caseId", 0))) > 0
    ]


def completed_case_ids(api):
    case_ids = []
    seen = set()
    for row in completed_case_rows(api):
        selected_id = int(row.get("case_id", row.get("caseId")))
        if selected_id not in seen:
            case_ids.append(selected_id)
            seen.add(selected_id)
    return case_ids


def select_case_ids(api, use_configured=True):
    configured = {
        "php": case_id("php") if use_configured and PHP_CASE_ID else None,
        "csharp": case_id("csharp") if use_configured and CSHARP_CASE_ID else None,
    }
    if (
        configured["php"] is not None
        and configured["php"] == configured["csharp"]
    ):
        pytest.fail("PHP and C# addendum requests require distinct case IDs")

    missing_backends = [
        backend for backend, selected_id in configured.items()
        if selected_id is None
    ]
    if missing_backends:
        candidates = [
            selected_id
            for selected_id in completed_case_ids(api)
            if selected_id not in configured.values()
        ]
        random.SystemRandom().shuffle(candidates)
        for backend in missing_backends:
            for selected_id in candidates:
                detail = detail_body(api, backend, selected_id)
                assert_completed_case(detail, backend, selected_id)
                if not has_existing_addendum_request(detail):
                    configured[backend] = selected_id
                    candidates.remove(selected_id)
                    break
            else:
                pytest.skip(
                    "Completed cases dashboard did not return enough distinct "
                    "cases without an existing addendum request"
                )
    return configured


def select_unrelated_case_ids(api, used_case_ids):
    candidates = [
        int(row.get("case_id", row.get("caseId")))
        for row in completed_case_rows(api)
        if int(row.get("case_id", row.get("caseId"))) not in used_case_ids
        and not has_addendum_dashboard_tag(row)
    ]
    random.SystemRandom().shuffle(candidates)
    if len(candidates) < 2:
        pytest.skip(
            "Completed dashboard did not return two cases without an addendum tag"
        )
    selected_ids = random.SystemRandom().sample(candidates, 2)
    return dict(zip(("php", "csharp"), selected_ids))


def has_addendum_dashboard_tag(row):
    status = str(row.get("sub_status", "")).strip().casefold()
    if status == "requested":
        return True
    addendum_fields = {
        "addendum",
        "addendumrequestreason",
        "addendumrequestedat",
        "addendumrequestrad",
        "addendumrequestradtype",
        "addendumsubmittedrads",
        "addendumsubmittedradslist",
        "lastaddendumsubmittedrad",
        "lastaddendumsubmittedradname",
    }
    return any(
        compact_key(key) in addendum_fields and value not in (None, "", [], {})
        for key, value in row.items()
    )


def has_existing_addendum_request(detail):
    request_fields = {
        "addendumrequestreason",
        "addendumrequestedat",
        "addendumrequestrad",
    }
    return any(
        compact_key(key) in request_fields and value not in (None, "", [], {})
        for record in walk_dicts(detail)
        for key, value in record.items()
    )


def detail_body(api, backend, selected_case_id):
    endpoint = PHP_DETAIL_URL if backend == "php" else CSHARP_DETAIL_URL
    params = (
        {"user_id": PHP_USER_ID, "viewer_local_accelerator": "undefined"}
        if backend == "php"
        else None
    )
    response = checked_api_call(api.get,
        endpoint.format(case_id=selected_case_id),
        params=params,
        max_redirects=0,
    )
    body = response_body(response)
    assert response.status == 200 and isinstance(body, (dict, list)), (
        f"{backend.upper()} case detail {selected_case_id} returned "
        f"HTTP {response.status}: {response_messages(body)}"
    )
    assert not has_application_error(body), (
        f"{backend.upper()} case detail {selected_case_id} returned an API error: "
        f"{response_messages(body)}"
    )
    return body


def assert_completed_case(detail, backend, selected_case_id):
    statuses = [
        str(value).strip().casefold()
        for record in walk_dicts(detail)
        for key, value in record.items()
        if compact_key(key) in {"casestatus", "status"}
        and isinstance(value, (str, int))
        and str(value).strip()
    ]
    assert "completed" in statuses, (
        f"{backend.upper()} case {selected_case_id} must be Completed; "
        f"found statuses {statuses}"
    )


def php_payload(selected_case_id):
    return {
        "case_id": selected_case_id,
        "host": HOST,
        "addendum_request_type": REQUEST_TYPE,
        "request_reason": REQUEST_REASON,
        "addendum_request_rad": int(RAD_ID),
        "addendum_request_rad_type": RAD_TYPE,
    }


def csharp_payload(selected_case_id):
    return {
        "case_id": selected_case_id,
        "host": HOST,
        "addendum_request_type": REQUEST_TYPE,
        "request_reason": REQUEST_REASON,
        "addendum_request_rad": int(RAD_ID),
        "addendum_request_rad_type": RAD_TYPE,
    }


def request_payload(selected_case_id, overrides=None, omitted=()):
    payload = php_payload(selected_case_id)
    if overrides:
        payload.update(overrides)
    for key in omitted:
        payload.pop(key, None)
    return payload


def submit_payload(api, backend, payload):
    endpoint = (
        PHP_ADDENDUM_REQUEST_URL
        if backend == "php"
        else CSHARP_ADDENDUM_REQUEST_URL
    )
    response = checked_api_call(api.post,
        endpoint, allow_business_errors=True,
        data=json.dumps(payload),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )
    return {"response": response, "body": response_body(response)}


def submit_request(api, backend, selected_case_id):
    return submit_payload(
        api,
        backend,
        request_payload(selected_case_id),
    )


def assert_rejected(result, label):
    response = result["response"]
    body = result["body"]
    assert response.status < 500, (
        f"{label} returned server error HTTP {response.status}: "
        f"{response_messages(body)}"
    )
    assert response.status in (400, 401, 403, 404, 409, 422) or has_application_error(
        body
    ), (
        f"{label} was not explicitly rejected "
        f"(HTTP {response.status}; {response_messages(body)})"
    )


def assert_unauthorized(result, label):
    assert_rejected(result, label)
    response = result["response"]
    if response.status in (401, 403):
        return
    messages = " ".join(response_messages(result["body"]))
    assert re.search(
        r"\b(unauthori[sz]ed|authentication|credentials|token|access denied)\b",
        messages,
        re.IGNORECASE,
    ), (
        f"{label} did not clearly reject unauthenticated access: "
        f"HTTP {response.status}, messages={messages!r}"
    )


def saved_request_snapshot(detail):
    fields = {
        "addendumrequestreason",
        "addendumrequestrad",
        "addendumrequestradtype",
    }
    values = tuple(sorted(
        (compact_key(key), str(value))
        for record in walk_dicts(detail)
        for key, value in record.items()
        if compact_key(key) in fields and value not in (None, "")
    ))
    instruction_entries = []
    for record in walk_dicts(detail):
        for key, value in record.items():
            if compact_key(key) != "instructions" or not isinstance(value, str):
                continue
            try:
                instructions = json.loads(value)
            except ValueError:
                continue
            for instruction in walk_dicts(instructions):
                normalized = {
                    compact_key(name): value
                    for name, value in instruction.items()
                }
                event_type = str(normalized.get("eventtype", "")).casefold()
                text = str(normalized.get("instruction", ""))
                if "addendum" in event_type or "addendum request type" in text.casefold():
                    instruction_entries.append((event_type, text))
    return values, tuple(sorted(instruction_entries))


@pytest.fixture(scope="module")
def addendum_request_results(addendum_request_api):
    case_ids = select_case_ids(addendum_request_api)
    if not REQUEST_TYPE.strip() or not REQUEST_REASON.strip():
        pytest.fail("Addendum request type and reason must not be empty")
    if not HOST or not RAD_ID.isdigit() or int(RAD_ID) <= 0:
        pytest.fail("Addendum request host and radiologist ID must be valid")

    for backend, selected_case_id in case_ids.items():
        detail = detail_body(addendum_request_api, backend, selected_case_id)
        assert_completed_case(detail, backend, selected_case_id)
        assert not has_existing_addendum_request(detail), (
            f"{backend.upper()} case {selected_case_id} already has an "
            "addendum request"
        )

    return {
        "case_ids": case_ids,
        "responses": {
            backend: submit_request(addendum_request_api, backend, selected_case_id)
            for backend, selected_case_id in case_ids.items()
        },
    }


def saved_field_values(detail, aliases):
    aliases = set(aliases)
    return [
        value
        for record in walk_dicts(detail)
        for key, value in record.items()
        if compact_key(key) in aliases and isinstance(value, str)
    ]


def assert_saved_value(detail, backend, selected_case_id, aliases, expected, label):
    values = saved_field_values(detail, aliases)
    assert expected in values, (
        f"{backend.upper()} case {selected_case_id} did not preserve the "
        f"requested {label}; expected {expected!r}, found {values!r}"
    )


def test_ADD_001_submit_valid_addendum_request(
    addendum_request_results, record_property,
):
    for backend, result in addendum_request_results["responses"].items():
        assert_success(result, backend)
    record_property(
        "case_ids", json.dumps(addendum_request_results["case_ids"], sort_keys=True)
    )
    record_property(
        "expected_result",
        "Both APIs successfully created addendum requests for Completed cases",
    )


def test_ADD_002_compare_api_responses(addendum_request_results, record_property):
    responses = addendum_request_results["responses"]
    for backend, result in responses.items():
        assert_success(result, backend)
    php = responses["php"]["response"]
    csharp = responses["csharp"]["response"]
    assert php.status == csharp.status, (
        f"HTTP statuses differ: PHP={php.status}, C#={csharp.status}"
    )
    php_body = responses["php"]["body"]
    csharp_body = responses["csharp"]["body"]
    assert_expected_response(response_messages(php_body), response_messages(csharp_body), label=lambda: ("PHP and C# response messages differ: "
        f"PHP={response_messages(php_body)}, "
        f"C#={response_messages(csharp_body)}"))
    assert_expected_response(normalized_response_fields(php_body), normalized_response_fields(
        csharp_body
    ), label=lambda: ("PHP and C# response fields differ after excluding case/request IDs "
        "and timestamps"))
    record_property("actual_status_code", php.status)
    record_property("expected_status", csharp.status)
    record_property(
        "expected_result",
        "PHP and C# returned equivalent successful response outcomes",
    )


def test_ADD_003_verify_persistence(addendum_request_api, addendum_request_results):
    for backend, selected_case_id in addendum_request_results["case_ids"].items():
        assert_success(addendum_request_results["responses"][backend], backend)
        detail = detail_body(addendum_request_api, backend, selected_case_id)
        assert_completed_case(detail, backend, selected_case_id)
        assert_saved_value(
            detail,
            backend,
            selected_case_id,
            {"addendumrequestreason", "requestreason", "addendumreason"},
            REQUEST_REASON,
            "complete reason text",
        )


def test_ADD_004_compare_request_type(
    addendum_request_api, addendum_request_results,
):
    for backend, selected_case_id in addendum_request_results["case_ids"].items():
        detail = detail_body(addendum_request_api, backend, selected_case_id)
        request_types = saved_field_values(
            detail, {"addendumrequesttype", "requesttype"}
        )
        request_reasons = saved_field_values(
            detail,
            {"addendumrequestreason", "requestreason", "addendumreason"},
        )
        assert REQUEST_TYPE in request_types or any(
            REQUEST_TYPE in reason for reason in request_reasons
        ), (
            f"{backend.upper()} case {selected_case_id} did not preserve "
            f"request type {REQUEST_TYPE!r} in saved request data"
        )


def test_ADD_005_compare_reason_text(
    addendum_request_api, addendum_request_results,
):
    for backend, selected_case_id in addendum_request_results["case_ids"].items():
        detail = detail_body(addendum_request_api, backend, selected_case_id)
        assert_saved_value(
            detail,
            backend,
            selected_case_id,
            {"addendumrequestreason", "requestreason", "addendumreason"},
            REQUEST_REASON,
            "complete reason text",
        )


def test_ADD_006_duplicate_request(addendum_request_api, record_property):
    case_ids = select_case_ids(addendum_request_api, use_configured=False)
    for backend, selected_case_id in case_ids.items():
        before = detail_body(addendum_request_api, backend, selected_case_id)
        assert_completed_case(before, backend, selected_case_id)
        assert not has_existing_addendum_request(before), (
            f"{backend.upper()} case {selected_case_id} already has an "
            "addendum request"
        )

        first = submit_request(addendum_request_api, backend, selected_case_id)
        assert_success(first, backend)
        after_first = detail_body(addendum_request_api, backend, selected_case_id)
        first_snapshot = saved_request_snapshot(after_first)
        assert first_snapshot[0], (
            f"{backend.upper()} case {selected_case_id} did not save the first request"
        )

        duplicate = submit_request(addendum_request_api, backend, selected_case_id)
        after_duplicate = detail_body(
            addendum_request_api, backend, selected_case_id
        )
        if duplicate["response"].status in (200, 201, 202) and not has_application_error(
            duplicate["body"]
        ):
            assert_expected_response(saved_request_snapshot(after_duplicate), first_snapshot, label=lambda: (f"{backend.upper()} duplicate request changed saved request data "
                f"for case {selected_case_id}"))
        else:
            assert_rejected(
                duplicate,
                f"{backend.upper()} duplicate addendum request "
                f"for case {selected_case_id}",
            )
            assert_expected_response(saved_request_snapshot(after_duplicate), first_snapshot, label=lambda: (f"{backend.upper()} rejected duplicate request changed saved data "
                f"for case {selected_case_id}"))
    record_property(
        "case_ids", json.dumps(case_ids, sort_keys=True)
    )
    record_property(
        "expected_result",
        "Duplicate requests are rejected or handled without creating another request",
    )


def test_ADD_007_nonexistent_case_id(addendum_request_api, record_property):
    assert NONEXISTENT_CASE_ID.isdigit() and int(NONEXISTENT_CASE_ID) > 0, (
        "ADDENDUM_REQUEST_NONEXISTENT_CASE_ID must be a positive numeric ID"
    )
    assert int(NONEXISTENT_CASE_ID) not in completed_case_ids(addendum_request_api), (
        "ADDENDUM_REQUEST_NONEXISTENT_CASE_ID appears on the Completed dashboard; "
        "configure a confirmed nonexistent ID"
    )
    for backend in ("php", "csharp"):
        result = submit_payload(
            addendum_request_api,
            backend,
            request_payload(int(NONEXISTENT_CASE_ID)),
        )
        assert_rejected(
            result,
            f"{backend.upper()} nonexistent case {NONEXISTENT_CASE_ID}",
        )
    record_property("case_id", NONEXISTENT_CASE_ID)
    record_property(
        "expected_result",
        "Both APIs reject a nonexistent case ID without creating a request",
    )


def test_ADD_008_missing_case_id(addendum_request_api):
    case_ids = select_case_ids(addendum_request_api, use_configured=False)
    for backend, selected_case_id in case_ids.items():
        before = detail_body(addendum_request_api, backend, selected_case_id)
        assert not has_existing_addendum_request(before)
        result = submit_payload(
            addendum_request_api,
            backend,
            request_payload(selected_case_id, omitted=("case_id",)),
        )
        after = detail_body(addendum_request_api, backend, selected_case_id)
        assert_rejected(result, f"{backend.upper()} missing case_id")
        assert not has_existing_addendum_request(after), (
            f"{backend.upper()} missing case_id request changed case "
            f"{selected_case_id}"
        )


def test_ADD_009_missing_request_reason(addendum_request_api):
    case_ids = select_case_ids(addendum_request_api, use_configured=False)
    for backend, selected_case_id in case_ids.items():
        before = detail_body(addendum_request_api, backend, selected_case_id)
        assert not has_existing_addendum_request(before)
        result = submit_payload(
            addendum_request_api,
            backend,
            request_payload(selected_case_id, omitted=("request_reason",)),
        )
        after = detail_body(addendum_request_api, backend, selected_case_id)
        assert_rejected(result, f"{backend.upper()} missing request_reason")
        assert not has_existing_addendum_request(after), (
            f"{backend.upper()} missing request_reason changed case "
            f"{selected_case_id}"
        )


def test_ADD_010_invalid_radiologist_id(addendum_request_api):
    invalid_rad_id = get_setting(
        "ADDENDUM_REQUEST_INVALID_RAD_ID", "2147483647"
    ).strip()
    assert invalid_rad_id.isdigit() and int(invalid_rad_id) > 0, (
        "ADDENDUM_REQUEST_INVALID_RAD_ID must be a positive numeric ID"
    )
    case_ids = select_case_ids(addendum_request_api, use_configured=False)
    for backend, selected_case_id in case_ids.items():
        before = detail_body(addendum_request_api, backend, selected_case_id)
        assert not has_existing_addendum_request(before)
        result = submit_payload(
            addendum_request_api,
            backend,
            request_payload(
                selected_case_id,
                overrides={"addendum_request_rad": int(invalid_rad_id)},
            ),
        )
        after = detail_body(addendum_request_api, backend, selected_case_id)
        assert_rejected(
            result,
            f"{backend.upper()} invalid radiologist ID {invalid_rad_id}",
        )
        assert not has_existing_addendum_request(after), (
            f"{backend.upper()} invalid radiologist request changed case "
            f"{selected_case_id}"
        )


def test_ADD_011_unsupported_request_type(addendum_request_api):
    case_ids = select_case_ids(addendum_request_api, use_configured=False)
    unsupported_type = "__unsupported_addendum_request_type__"
    for backend, selected_case_id in case_ids.items():
        before = detail_body(addendum_request_api, backend, selected_case_id)
        assert not has_existing_addendum_request(before)
        result = submit_payload(
            addendum_request_api,
            backend,
            request_payload(
                selected_case_id,
                overrides={"addendum_request_type": unsupported_type},
            ),
        )
        after = detail_body(addendum_request_api, backend, selected_case_id)
        assert_rejected(
            result,
            f"{backend.upper()} unsupported request type",
        )
        assert not has_existing_addendum_request(after), (
            f"{backend.upper()} unsupported request type changed case "
            f"{selected_case_id}"
        )


def test_ADD_012_missing_authentication(
    addendum_request_api, unauthenticated_addendum_request_api,
):
    case_ids = select_case_ids(addendum_request_api, use_configured=False)
    for backend, selected_case_id in case_ids.items():
        before = detail_body(addendum_request_api, backend, selected_case_id)
        assert not has_existing_addendum_request(before)
        result = submit_request(
            unauthenticated_addendum_request_api,
            backend,
            selected_case_id,
        )
        after = detail_body(addendum_request_api, backend, selected_case_id)
        assert_unauthorized(
            result,
            f"{backend.upper()} unauthenticated addendum request",
        )
        assert not has_existing_addendum_request(after), (
            f"{backend.upper()} unauthenticated request changed case "
            f"{selected_case_id}"
        )


def test_ADD_013_completed_dashboard_refresh(
    addendum_request_api, record_property,
):
    case_ids = select_case_ids(addendum_request_api, use_configured=False)
    for backend, selected_case_id in case_ids.items():
        result = submit_request(addendum_request_api, backend, selected_case_id)
        assert_success(result, backend)
        detail = detail_body(addendum_request_api, backend, selected_case_id)
        assert_completed_case(detail, backend, selected_case_id)
        assert_saved_value(
            detail,
            backend,
            selected_case_id,
            {"addendumrequestreason", "requestreason", "addendumreason"},
            REQUEST_REASON,
            "complete reason text",
        )

        rows = completed_case_rows(addendum_request_api)
        matching_rows = [
            row for row in rows
            if int(row.get("case_id", row.get("caseId"))) == selected_case_id
        ]
        assert matching_rows, (
            f"{backend.upper()} case {selected_case_id} disappeared from the "
            "refreshed Completed dashboard"
        )
        row = matching_rows[0]
        assert_expected_response(str(row.get("case_status", row.get("status", ""))).strip().casefold(), "completed", label=lambda: (f"Completed dashboard showed case {selected_case_id} with unexpected "
            f"status {row.get('case_status', row.get('status'))!r}"))
        assert_expected_response(str(row.get("sub_status", "")).strip().casefold(), "requested", label=lambda: (f"Completed dashboard did not show the addendum-request action state "
            f"for case {selected_case_id}: {row.get('sub_status')!r}"))
        assert_expected_response(str(row.get("addendum_request_rad", "")), RAD_ID, label=lambda: (f"Completed dashboard did not show requested radiologist {RAD_ID} "
            f"for case {selected_case_id}"))
    record_property("case_ids", json.dumps(case_ids, sort_keys=True))
    record_property(
        "expected_result",
        "Refreshed Completed dashboard retains case status and addendum action state",
    )


def test_ADD_014_unrelated_cases_unchanged(addendum_request_api, record_property):
    case_ids = select_case_ids(addendum_request_api, use_configured=False)
    all_case_ids = set(case_ids.values())
    unrelated_ids = select_unrelated_case_ids(addendum_request_api, all_case_ids)

    for backend, selected_case_id in case_ids.items():
        result = submit_request(addendum_request_api, backend, selected_case_id)
        assert_success(result, backend)
        after = detail_body(addendum_request_api, backend, selected_case_id)
        assert has_existing_addendum_request(after), (
            f"{backend.upper()} request was not persisted for selected case "
            f"{selected_case_id}"
        )

    refreshed_rows = completed_case_rows(addendum_request_api)
    rows_by_id = {
        int(row.get("case_id", row.get("caseId"))): row
        for row in refreshed_rows
    }
    for backend, selected_case_id in unrelated_ids.items():
        row = rows_by_id.get(selected_case_id)
        assert row is not None, (
            f"{backend.upper()} unrelated case {selected_case_id} disappeared "
            "from the refreshed Completed dashboard"
        )
        assert not has_addendum_dashboard_tag(row), (
            f"{backend.upper()} unrelated case {selected_case_id} unexpectedly "
            "has an addendum tag in the refreshed Completed dashboard"
        )
    record_property(
        "selected_case_ids", json.dumps(case_ids, sort_keys=True)
    )
    record_property(
        "unrelated_case_ids", json.dumps(unrelated_ids, sort_keys=True)
    )
    record_property(
        "expected_result",
        "Completed cases without an addendum tag remained untagged after requests",
    )
