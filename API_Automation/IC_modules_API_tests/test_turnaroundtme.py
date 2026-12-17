"""TAT settings comparison and API-only Posted case Add Time verification."""

import json
import re
import sys
from types import SimpleNamespace

import requests
from requests.sessions import Session
from time import perf_counter
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone

import pytest
import unittest
from unittest.mock import patch


def require_test_data(condition, reason):
    if not condition:
        pytest.skip("Test data unavailable: " + reason)


from input_data import (
    ANALYTICS_BASE_URL,
    BEARER_TOKEN,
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




PHP_CASE_TAT_HOURS_URL = MARKETPLACE_API_URL + "/settings/case_tat_hours"
CSHARP_CASE_TAT_HOURS_URL = WORKSPACE_API_URL + "/settings/case_tat_hours"
POSTED_CASE_LIST_URL = MARKETPLACE_API_URL + "/case/imaging_center/posted/{user_id}"
BACKENDS = ("php", "csharp")
POSTED_DASHBOARD_USER_ID = get_setting(
    "CASE_TAT_POSTED_USER_ID", "4159"
).strip()
ADD_TIME_URL = (
    ANALYTICS_BASE_URL
    + "/roomsexceptionapi/analytics/assignment/Addtime/{case_id}"
)
TAT_MIN_HOURS = get_setting("CASE_TAT_MIN_HOURS", "").strip()
TAT_MAX_HOURS = get_setting("CASE_TAT_MAX_HOURS", "").strip()
TAT_MAX_DECIMAL_PLACES = get_setting(
    "CASE_TAT_MAX_DECIMAL_PLACES", ""
).strip()
EMPTY_PHP_CASE_TAT_HOURS_URL = get_setting(
    "CASE_TAT_EMPTY_PHP_URL", ""
).strip()
EMPTY_CSHARP_CASE_TAT_HOURS_URL = get_setting(
    "CASE_TAT_EMPTY_CSHARP_URL", ""
).strip()
ADD_TIME_HOURS = get_setting("CASE_TAT_ADD_HOURS", "3").strip()
CASE_TAT_CASE_NUMBER = get_setting("CASE_TAT_CASE_NUMBER", "").strip()

# Response limits agreed for these scenarios (decoded response-body bytes).
MAX_RESPONSE_MS = 45_000
MAX_RESPONSE_BYTES = 10_485_760


def checked_request(api, method, url, *, status_codes=(200,), allow_empty=False, **kwargs):
    """Assert status, duration, size, body presence and unexpected server exceptions."""
    started = perf_counter()
    response = getattr(api, method)(url, **kwargs)
    raw = response.body()  # Include reading the complete body in the duration.
    duration_ms = (perf_counter() - started) * 1000
    assert response.status in status_codes, (
        f"Response code: {method.upper()} {url} returned HTTP {response.status}; "
        f"expected {status_codes}"
    )
    assert 0 <= duration_ms <= MAX_RESPONSE_MS, (
        f"Response duration assertion: {duration_ms:.1f} ms exceeds {MAX_RESPONSE_MS} ms"
    )
    minimum = 0 if allow_empty or response.status == 204 else 1
    assert minimum <= len(raw) <= MAX_RESPONSE_BYTES, (
        f"Response size assertion: {len(raw)} bytes outside {minimum}–{MAX_RESPONSE_BYTES}"
    )
    if minimum:
        assert raw.strip(), "Null or empty: response body contains only whitespace"
    text = raw.decode('utf-8', errors='replace')
    assert not re.search(
        r'(Traceback \(most recent call last\)|Fatal error:|Unhandled exception|'
        r'System\.[A-Za-z.]*Exception\s*:|SQLSTATE\[)', text, re.I
    ), "Exceptions or errors inside response: server exception/stack trace found"
    media = response.headers.get('content-type', '').lower()
    if raw and 'json' in media:
        try:
            body = response.json()
        except ValueError:
            raise AssertionError('Response pattern: invalid JSON response') from None
        assert_no_response_errors(body, allow_business_errors=True)
    return response


def assert_denial_body(response, backend, scenario):
    """Expected rejections have their own body contract rather than success rules."""
    if backend == "csharp":
        assert response.body() == b"", "Response contents assertion: expected an empty gateway denial"
        return
    expected = {
        "missing_auth": {"status": "Authorization Token not found"},
        "invalid_auth": {"status": "Token is Invalid"},
        "unsupported_method": {
            "message": "The POST method is not supported for this route. Supported methods: GET, HEAD."
        },
    }[scenario]
    actual = response.json()
    assert_nonempty_fields(actual, "$")
    assert_expected_pattern(actual, expected, "$")
    assert actual == expected, f"Response contents assertion: unexpected {scenario} denial body"


def assert_nonempty_fields(value, path="$.content"):
    """Settings are required; optional dashboard/diagnostic fields are checked separately."""
    assert value is not None and value not in ("", [], {}), f"Null or empty: {path}"
    if isinstance(value, str):
        assert value.strip(), f"Null or empty: {path} is whitespace"
    elif isinstance(value, dict):
        for key, child in value.items():
            assert_nonempty_fields(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            assert_nonempty_fields(child, f"{path}[{index}]")


def assert_expected_pattern(actual, expected, path="$.content"):
    """Every PHP element must exist with its exact JSON type, including nested arrays."""
    assert type(actual) is type(expected), f"Response pattern: {path} type differs from PHP"
    if isinstance(expected, dict):
        for key, value in expected.items():
            assert key in actual, f"Response pattern: missing {path}.{key}"
            assert_expected_pattern(actual[key], value, f"{path}.{key}")
    elif isinstance(expected, list):
        assert len(actual) == len(expected), f"Response pattern: {path} element count differs"
        for index, value in enumerate(expected):
            assert_expected_pattern(actual[index], value, f"{path}[{index}]")


@pytest.fixture(scope="module")
def case_tat_api(playwright):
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
def unauthenticated_case_tat_api(playwright):
    context = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    try:
        yield context
    finally:
        context.dispose()


@pytest.fixture(scope="module")
def invalid_auth_case_tat_api(playwright):
    context = playwright.request.new_context(
        extra_http_headers={
            "Accept": "application/json",
            "Authorization": "Bearer invalid-case-tat-token",
        },
        timeout=TIMEOUT,
    )
    try:
        yield context
    finally:
        context.dispose()


def normalize_key(value):
    return re.sub(r"[^a-z0-9]", "", str(value).casefold())


def assert_no_api_error(value, label):
    assert_no_response_errors(value, label)


def read_case_tat_settings(api, backend):
    url = (
        PHP_CASE_TAT_HOURS_URL
        if backend == "php"
        else CSHARP_CASE_TAT_HOURS_URL
    )
    response = checked_request(api, "get", url, max_redirects=0)
    label = f"{backend.upper()} case TAT settings"

    assert response.status == 200, (
        f"{label} returned HTTP {response.status}"
    )
    assert "json" in response.headers.get("content-type", "").casefold(), (
        f"{label} did not return JSON"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{label} returned invalid JSON", pytrace=False)

    assert isinstance(body, (dict, list)) and body, (
        f"{label} returned empty or invalid settings"
    )
    assert_no_api_error(body, label)

    settings = body.get("content", body) if isinstance(body, dict) else body
    assert isinstance(settings, (dict, list)) and settings, (
        f"{label} has no configured settings in its content"
    )
    assert_nonempty_fields(settings)
    if backend == "csharp":
        expected = read_case_tat_settings(api, "php")
        actual = canonicalize(settings, label)
        expected = canonicalize(expected, "PHP baseline")
        assert_expected_pattern(actual, expected)
        assert_expected_response(actual, expected, label=lambda: ("Response contents assertion: C# settings differ from PHP baseline"))
    return settings


def read_settings_at_url(api, url, backend):
    response = checked_request(api, "get", url, max_redirects=0)
    label = f"{backend.upper()} case TAT settings"
    assert response.status == 200, (
        f"{label} returned HTTP {response.status}"
    )
    assert "json" in response.headers.get("content-type", "").casefold(), (
        f"{label} did not return JSON"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{label} returned invalid JSON", pytrace=False)

    assert isinstance(body, (dict, list)) and body, (
        f"{label} returned empty or invalid settings"
    )
    assert_no_api_error(body, label)
    settings = body.get("content", body) if isinstance(body, dict) else body
    assert isinstance(settings, (dict, list)) and settings, (
        f"{label} has no configured settings in its content"
    )
    assert_nonempty_fields(settings)
    return settings


def canonicalize(value, label):
    if isinstance(value, dict):
        normalized = {}
        for key, child in value.items():
            canonical_key = normalize_key(key)
            assert canonical_key, f"{label} contains an empty normalized field name"
            assert canonical_key not in normalized, (
                f"{label} contains ambiguous duplicate field {canonical_key!r}"
            )
            normalized[canonical_key] = canonicalize(child, label)
        return normalized
    if isinstance(value, list):
        items = [canonicalize(item, label) for item in value]
        if all(isinstance(item, dict) for item in items):
            return sorted(
                items,
                key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")),
            )
        return items
    return value


def configuration_entry_count(settings):
    if isinstance(settings, list):
        return len(settings)
    if isinstance(settings, dict) and settings and all(
        isinstance(value, dict) for value in settings.values()
    ):
        return len(settings)
    return 1


def walk_fields(value, path=()):
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = path + (str(key),)
            yield child_path, child
            yield from walk_fields(child, child_path)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            child_path = path + (str(index),)
            yield child_path, child
            yield from walk_fields(child, child_path)


def tat_value_fields(settings):
    values = {}
    for path, value in walk_fields(settings):
        field_name = normalize_key(path[-1])
        if "tat" not in field_name and "hour" not in field_name:
            continue
        if value is None or isinstance(value, (dict, list, bool)):
            continue
        try:
            number = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            continue
        if number.is_finite():
            values[".".join(normalize_key(part) for part in path)] = number
    return values


def weekday_weekend_fields(settings):
    matches = {}
    for path, value in walk_fields(settings):
        normalized_path = tuple(normalize_key(part) for part in path)
        if any("weekday" in part or "weekend" in part for part in normalized_path):
            matches[".".join(normalized_path)] = canonicalize(
                value, "weekday/weekend TAT settings"
            )
    return matches


def retrieve_both(case_tat_api):
    return {
        backend: read_case_tat_settings(case_tat_api, backend)
        for backend in BACKENDS
    }


def is_auth_error(response):
    if response.status in (401, 403):
        return True
    try:
        body = response.json()
    except ValueError:
        return False
    for path, value in walk_fields(body):
        if normalize_key(path[-1]) in {"error", "message", "msg", "detail", "title"}:
            message = str(value).casefold()
            if any(
                word in message
                for word in ("unauthorized", "unauthenticated", "forbidden", "invalid token")
            ):
                return True
    return False


def response_reports_error(response):
    if response.status >= 400:
        return True
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, (dict, list)):
        return False
    try:
        assert_no_api_error(body, "Unsupported-method response")
    except AssertionError:
        return True
    return False


def posted_case_records(value):
    records = {}
    for record in walk_records(value):
        fields = {normalize_key(key): child for key, child in record.items()}
        case_id = fields.get("caseid", fields.get("id"))
        case_number = fields.get("casenumber", fields.get("caseno"))
        if (not str(case_id or "").isdigit() or int(case_id) <= 0
                or not str(case_number or "").isdigit() or int(case_number) <= 0):
            continue
        status = fields.get("casestatus", fields.get("status"))
        if status and normalize_key(status) != "posted":
            continue
        key = (str(case_id), str(case_number))
        case = {
            "case_id": str(case_id),
            "case_number": str(case_number),
        }
        case.update({
            field: fields[field]
            for field in (
                "casetat",
                "casetattime",
                "casetataccurate",
                "duedate",
                "duedate1",
                "radtat",
                "radtataccurate",
                "tat",
            )
            if field in fields
        })
        if key not in records or len(case) > len(records[key]):
            records[key] = case
    return list(records.values())


def walk_records(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_records(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_records(child)


def posted_dashboard_documents(response):
    content_type = response.headers.get("content-type", "").casefold()
    if "text/event-stream" not in content_type:
        try:
            return [response.json()]
        except ValueError as error:
            pytest.fail(f"Posted dashboard returned invalid JSON: {error}")

    documents = []
    data_lines = []
    for line in response.text().splitlines() + [""]:
        if not line:
            data = "\n".join(data_lines).strip()
            data_lines = []
            if data and data != "[DONE]":
                try:
                    documents.append(json.loads(data))
                except json.JSONDecodeError as error:
                    pytest.fail(f"Posted dashboard returned invalid event JSON: {error}")
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    assert documents, "Posted dashboard event stream contained no JSON documents"
    return documents


def get_posted_cases(api, include_response=False, allow_empty=True):
    assert POSTED_DASHBOARD_USER_ID.isdigit() and int(POSTED_DASHBOARD_USER_ID) > 0, (
        "CASE_TAT_POSTED_USER_ID must be positive and numeric"
    )
    token = BEARER_TOKEN.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    response = checked_request(api, "get",
        POSTED_CASE_LIST_URL.format(user_id=POSTED_DASHBOARD_USER_ID),
        params={
            "date_sort": "desc",
            "limit": 5000,
            "offset": 0,
            "tag_order": "",
            "fetch_sequence": "true",
            "token": token,
        },
        max_redirects=0,
    )
    assert response.status == 200, (
        f"Posted dashboard returned HTTP {response.status}"
    )
    documents = posted_dashboard_documents(response)
    for document in documents:
        assert_no_api_error(document, "Posted dashboard")
    if all(isinstance(document, dict) and document.get("content") == []
           for document in documents):
        if not allow_empty:
            pytest.fail("Posted dashboard returned no cases while verifying the submitted Add Time update")
        pytest.skip(
            f"Posted dashboard for user {POSTED_DASHBOARD_USER_ID} returned no cases. "
            "Set CASE_TAT_POSTED_USER_ID to the test account with eligible Posted cases."
        )
    cases = []
    seen = set()
    for document in documents:
        for case in posted_case_records(document):
            key = (case["case_id"], case["case_number"])
            if key not in seen:
                cases.append(case)
                seen.add(key)
    assert cases, "Posted dashboard returned no usable case ID/number records"
    return (cases, response) if include_response else cases


@pytest.mark.usefixtures("capture_swagger_http")
def test_TAT_001_retrieve_tat_settings_from_php(case_tat_api):
    """PHP endpoint returns nonempty configured case TAT settings."""
    settings = read_case_tat_settings(case_tat_api, "php")
    assert settings


@pytest.mark.usefixtures("capture_swagger_http")
def test_TAT_002_retrieve_tat_settings_from_csharp(case_tat_api):
    """C# endpoint returns nonempty configured case TAT settings."""
    settings = read_case_tat_settings(case_tat_api, "csharp")
    assert settings


@pytest.mark.usefixtures("capture_swagger_http")
def test_TAT_003_compare_tat_hour_values(case_tat_api):
    """Compare equivalent normalized settings and TAT-hour values."""
    settings = retrieve_both(case_tat_api)
    php = canonicalize(settings["php"], "PHP")
    csharp = canonicalize(settings["csharp"], "C#")
    assert_expected_response(php, csharp, label=lambda: ("PHP and C# case TAT settings differ: "
        f"PHP={php!r}, C#={csharp!r}"))


@pytest.mark.usefixtures("capture_swagger_http")
def test_TAT_004_compare_response_fields_and_types(case_tat_api):
    """Verify C# preserves PHP field names, value types, and nulls."""
    settings = retrieve_both(case_tat_api)
    php = canonicalize(settings["php"], "PHP")
    csharp = canonicalize(settings["csharp"], "C#")
    assert_expected_pattern(csharp, php)
    assert_expected_response(php, csharp, label=lambda: ("PHP and C# case TAT response schemas, types, or null handling differ"))


@pytest.mark.usefixtures("capture_swagger_http")
def test_TAT_005_compare_configuration_entry_counts(case_tat_api):
    """Verify both APIs return the same number of applicable settings entries."""
    settings = retrieve_both(case_tat_api)
    php_count = configuration_entry_count(settings["php"])
    csharp_count = configuration_entry_count(settings["csharp"])
    assert_expected_response(php_count, csharp_count, label=lambda: (f"Configuration entry counts differ: PHP={php_count}, C#={csharp_count}"))


@pytest.mark.usefixtures("capture_swagger_http")
def test_TAT_006_validate_configured_tat_values(case_tat_api):
    """Validate TAT-hour values using explicitly configured contract limits."""
    if not TAT_MIN_HOURS or not TAT_MAX_HOURS or not TAT_MAX_DECIMAL_PLACES:
        pytest.skip(
            "Set CASE_TAT_MIN_HOURS, CASE_TAT_MAX_HOURS, and "
            "CASE_TAT_MAX_DECIMAL_PLACES from the documented TAT contract"
        )
    try:
        minimum = Decimal(TAT_MIN_HOURS)
        maximum = Decimal(TAT_MAX_HOURS)
        max_decimal_places = int(TAT_MAX_DECIMAL_PLACES)
    except (InvalidOperation, ValueError):
        require_test_data(False, "Configured TAT range/precision settings are invalid")
    require_test_data(minimum.is_finite() and maximum.is_finite() and minimum <= maximum, "Configured TAT hour range must have finite bounds with min <= max")
    require_test_data(max_decimal_places >= 0, "CASE_TAT_MAX_DECIMAL_PLACES must be a non-negative integer")

    for backend, settings in retrieve_both(case_tat_api).items():
        values = tat_value_fields(settings)
        assert values, f"{backend.upper()} settings contain no numeric TAT/hour fields"
        for field, value in values.items():
            assert minimum <= value <= maximum, (
                f"{backend.upper()} {field}={value} is outside "
                f"[{minimum}, {maximum}] hours"
            )
            decimal_places = max(0, -value.as_tuple().exponent)
            assert decimal_places <= max_decimal_places, (
                f"{backend.upper()} {field}={value} has {decimal_places} "
                f"decimal places; maximum is {max_decimal_places}"
            )


@pytest.mark.usefixtures("capture_swagger_http")
def test_TAT_007_repeat_get_requests_are_consistent(case_tat_api):
    """Each API returns identical settings across three consecutive GETs."""
    for backend in BACKENDS:
        responses = [
            canonicalize(read_case_tat_settings(case_tat_api, backend), backend)
            for _ in range(3)
        ]
        assert responses[1] == responses[0] and responses[2] == responses[0], (
            f"{backend.upper()} case TAT settings changed between repeated GETs"
        )


@pytest.mark.usefixtures("capture_swagger_http")
def test_TAT_008_compare_weekday_weekend_values(case_tat_api):
    """Compare weekday/weekend configuration separately when either API provides it."""
    settings = retrieve_both(case_tat_api)
    php = weekday_weekend_fields(settings["php"])
    csharp = weekday_weekend_fields(settings["csharp"])
    if not php and not csharp:
        pytest.skip("Neither API response contains weekday/weekend TAT settings")
    assert php and csharp, (
        "Weekday/weekend TAT settings are present in only one API response"
    )
    assert_expected_response(php, csharp, label=lambda: (f"Weekday/weekend TAT settings differ: PHP={php!r}, C#={csharp!r}"))


@pytest.mark.usefixtures("capture_swagger_http")
@pytest.mark.parametrize(
    ("backend", "url"),
    (
        ("php", EMPTY_PHP_CASE_TAT_HOURS_URL),
        ("csharp", EMPTY_CSHARP_CASE_TAT_HOURS_URL),
    ),
)
def test_TAT_009_handle_missing_configuration(case_tat_api, backend, url):
    """An isolated no-settings environment returns a documented empty response."""
    if not EMPTY_PHP_CASE_TAT_HOURS_URL or not EMPTY_CSHARP_CASE_TAT_HOURS_URL:
        pytest.skip(
            "Set CASE_TAT_EMPTY_PHP_URL and CASE_TAT_EMPTY_CSHARP_URL to "
            "isolated endpoints with no case TAT configuration"
        )

    response = checked_request(case_tat_api, "get", url, status_codes=(200, 204, 404),
                               allow_empty=True, max_redirects=0)
    assert response.status in (200, 204, 404), (
        f"{backend.upper()} empty-configuration endpoint returned "
        f"unexpected HTTP {response.status}"
    )
    if response.status in (204, 404):
        return

    assert "json" in response.headers.get("content-type", "").casefold(), (
        f"{backend.upper()} empty-configuration response is not JSON"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(
            f"{backend.upper()} empty-configuration endpoint returned invalid JSON",
            pytrace=False,
        )
    assert_no_api_error(body, f"{backend.upper()} empty-configuration response")
    settings = body.get("content", body) if isinstance(body, dict) else body
    assert settings in (None, {}, []), (
        f"{backend.upper()} returned settings where none are configured: {body!r}"
    )


@pytest.mark.usefixtures("capture_swagger_http")
@pytest.mark.parametrize("backend", BACKENDS)
def test_TAT_010_missing_authentication_is_denied(
    unauthenticated_case_tat_api, backend
):
    """Requests without credentials are denied and do not return settings."""
    url = (
        PHP_CASE_TAT_HOURS_URL
        if backend == "php"
        else CSHARP_CASE_TAT_HOURS_URL
    )
    response = checked_request(unauthenticated_case_tat_api, "get", url,
                               status_codes=(401, 403), allow_empty=backend == "csharp", max_redirects=0)
    assert_denial_body(response, backend, "missing_auth")
    body = response.body()
    auth_error = False
    try:
        payload = response.json()
    except ValueError:
        payload = None
    for record in walk_fields(payload) if payload is not None else ():
        path, value = record
        field = normalize_key(path[-1])
        if field in {"error", "message", "msg", "detail", "title"}:
            text = str(value).casefold()
            if any(word in text for word in ("unauthorized", "unauthenticated", "forbidden")):
                auth_error = True
                break
    assert response.status in (401, 403) or auth_error, (
        f"{backend.upper()} unauthenticated request returned "
        f"HTTP {response.status}, body={body[:300]!r}"
    )


@pytest.mark.usefixtures("capture_swagger_http")
@pytest.mark.parametrize("backend", BACKENDS)
def test_TAT_011_invalid_authentication_is_rejected(
    invalid_auth_case_tat_api, backend
):
    """Requests with an invalid bearer token are denied by both APIs."""
    url = (
        PHP_CASE_TAT_HOURS_URL
        if backend == "php"
        else CSHARP_CASE_TAT_HOURS_URL
    )
    response = checked_request(invalid_auth_case_tat_api, "get", url,
                               status_codes=(401, 403), allow_empty=backend == "csharp", max_redirects=0)
    assert_denial_body(response, backend, "invalid_auth")
    assert is_auth_error(response), (
        f"{backend.upper()} invalid-token request was not rejected: "
        f"HTTP {response.status}, body={response.body()[:300]!r}"
    )


@pytest.mark.usefixtures("capture_swagger_http")
@pytest.mark.parametrize("backend", BACKENDS)
def test_TAT_012_unsupported_http_method_is_rejected(case_tat_api, backend):
    """POST is not supported by the read-only case TAT settings endpoints."""
    url = (
        PHP_CASE_TAT_HOURS_URL
        if backend == "php"
        else CSHARP_CASE_TAT_HOURS_URL
    )
    response = checked_request(case_tat_api, "post", url, status_codes=(405,),
                               allow_empty=backend == "csharp", data={}, max_redirects=0)
    assert_denial_body(response, backend, "unsupported_method")
    assert response.status >= 400, (
        f"{backend.upper()} accepted unsupported POST: HTTP {response.status}, "
        f"Content-Type={response.headers.get('content-type', '')!r}, "
        f"body={response.body()[:300]!r}"
    )


def posted_due_record(body, case_id, case_number, due_field=None):
    """Locate the same Posted case by identity, independent of row order/pagination."""
    matches = []

    def visit(value, path="$" ):
        if isinstance(value, dict):
            keys = {normalize_key(key): key for key in value}
            id_key = keys.get("caseid", keys.get("id"))
            number_key = keys.get("casenumber", keys.get("caseno"))
            if id_key and number_key:
                if str(value[id_key]) == str(case_id):
                    assert_expected_response(str(value[number_key]), str(case_number), label=lambda: (f"Posted case {case_id} returned number {value[number_key]}; expected {case_number}"))
                    matches.append((value, path, keys, id_key, number_key))
                return
            for key, child in value.items():
                visit(child, f"{path}.{key}")
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f"{path}[{index}]")

    visit(body)
    assert matches, f"Posted dashboard did not return selected case {case_id}/{case_number}"
    record, path, keys, id_key, number_key = matches[-1]
    status_key = keys.get("casestatus")
    if status_key:
        assert_expected_response(normalize_key(record[status_key]), "posted", label=lambda: (f"Selected case {case_id} is no longer Posted"))
    field = due_field or next((keys[name] for name in ("duedate1", "duedate")
                               if name in keys and record[keys[name]] not in (None, "")), "due_date1")
    paths = [f"{path}.{id_key}", f"{path}.{number_key}", f"{path}.{field}"]
    return record, field, paths


def posted_due_snapshot(body, case_id, case_number, due_field=None):
    record, field, paths = posted_due_record(body, case_id, case_number, due_field)
    value = record.get(field)
    assert isinstance(value, str) and value.strip(), (
        f"Posted case {case_id}/{case_number} has no nonempty Due In deadline in {field}"
    )
    try:
        deadline = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise AssertionError(f"Posted case {case_id} has an unsupported Due In timestamp in {field}: {value!r}")
    if deadline.tzinfo is not None:
        deadline = deadline.astimezone(timezone.utc)
    keys = {normalize_key(key): key for key in record}
    display_key = keys.get("casetataccurate")
    return {"field": field, "value": value, "deadline": deadline.isoformat(),
            "display": record.get(display_key) if display_key else None}, paths


def assert_posted_due_response(response, case_id, case_number, before=None, persisted=None):
    assert response.status == 200, f"Posted dashboard returned HTTP {response.status}"
    body = posted_dashboard_documents(response)
    for document in body:
        assert_no_api_error(document, "Posted dashboard")
    due_field = (before or persisted or {}).get("field")
    state, _ = posted_due_snapshot(body, case_id, case_number, due_field)
    if before is not None:
        assert state["deadline"] != before["deadline"], (
            f"Add Time did not change Due In for case {case_id}: "
            f"{state['field']} remains {state['value']}"
        )
    if persisted is not None:
        assert_expected_response(state["deadline"], persisted["deadline"], label=lambda: (f"Due In update did not persist for case {case_id}: "
            f"expected {persisted['value']}, got {state['value']}"))
    return state


def add_time_response_pattern(body):
    """A nonempty JSON object with an Add Time success/result envelope."""
    assert isinstance(body, dict) and body, "Add Time must return a nonempty JSON object"
    assert any(key in body for key in ("response", "success", "status", "message", "error")), (
        "Add Time response is missing a success/result envelope"
    )
    if "response" in body:
        assert isinstance(body["response"], dict), "Add Time response envelope must be an object"
    return True


def add_time_success_content(body):
    """Add Time must acknowledge success and contain no business error."""
    assert isinstance(body, dict) and body, "Add Time must return a nonempty success object"
    assert_no_api_error(body, "Add Time")
    for envelope in (body, body.get("response", {})):
        if not isinstance(envelope, dict):
            continue
        if "error" in envelope and envelope["error"] in (False, 0, "0"):
            return True
        if envelope.get("success") in (True, 1, "1", "true"):
            return True
        if str(envelope.get("status", "")).casefold() in {"success", "ok", "200", "201", "202"}:
            return True
        message = str(envelope.get("message", ""))
        if (re.search(r"\b(success|successful|successfully|updated|added|accepted)\b", message, re.I)
                and not re.search(r"\b(not|failed|unable|cannot|unsuccessful)\b", message, re.I)):
            return True
    raise AssertionError("Add Time response did not contain an explicit success acknowledgement")


@pytest.mark.usefixtures("capture_swagger_http")
def test_TAT_013_posted_case_add_time_updates_due_in(
    case_tat_api, record_property
):
    """Posted API -> one Add Time POST -> Due In deadline change and refresh persistence."""
    require_test_data(
        ADD_TIME_HOURS.isdigit() and int(ADD_TIME_HOURS) > 0,
        "CASE_TAT_ADD_HOURS must be a positive whole number",
    )
    require_test_data(
        CASE_TAT_CASE_NUMBER.isdigit() and int(CASE_TAT_CASE_NUMBER) > 0,
        "CASE_TAT_CASE_NUMBER must be a positive numeric Posted case number",
    )

    cases, initial_response = get_posted_cases(case_tat_api, include_response=True)
    matching = [
        case for case in cases
        if str(case.get("case_number", "")).strip() == CASE_TAT_CASE_NUMBER
    ]
    if not matching:
        pytest.fail(
            f"Configured CASE_TAT_CASE_NUMBER {CASE_TAT_CASE_NUMBER} was not found "
            f"in the Posted dashboard for user {POSTED_DASHBOARD_USER_ID}"
        )

    selected = matching[0]
    if not (selected.get("duedate1") or selected.get("duedate")):
        pytest.fail(
            f"Configured Posted case {CASE_TAT_CASE_NUMBER} has no Due In deadline"
        )

    case_id, case_number = selected["case_id"], selected["case_number"]
    payload = {"tat": int(ADD_TIME_HOURS)}
    record_property("case_id", case_id)
    record_property("case_number", case_number)
    record_property("add_time_payload", payload)
    record_property("verification_endpoint", POSTED_CASE_LIST_URL.format(user_id=POSTED_DASHBOARD_USER_ID))
    record_property("expected_result", "Selected Posted case Due In deadline changes after Add Time and persists on API refresh")

    before = assert_posted_due_response(initial_response, case_id, case_number)
    record_property("due_in_before", before)
    response = checked_request(case_tat_api, "post",
        ADD_TIME_URL.format(case_id=case_id), status_codes=(200, 201, 202), data=json.dumps(payload),
        headers={"Content-Type": "application/json"}, max_redirects=0,
    )
    assert response.status in (200, 201, 202), f"Add Time returned HTTP {response.status}"
    body = response.json()
    add_time_response_pattern(body)
    add_time_success_content(body)
    _, after_response = get_posted_cases(case_tat_api, include_response=True, allow_empty=False)
    after = assert_posted_due_response(after_response, case_id, case_number, before=before)
    record_property("due_in_after", after)
    _, refreshed_response = get_posted_cases(case_tat_api, include_response=True, allow_empty=False)
    persisted = assert_posted_due_response(
        refreshed_response, case_id, case_number, persisted=after)
    record_property("due_in_after_refresh", persisted)


class _MockSavedResponse:
    def __init__(self, status, body, media="application/json"):
        self.status = status
        self.raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = {"content-type": media}

    def body(self):
        return self.raw

    def text(self):
        return self.raw.decode()

    def json(self):
        return json.loads(self.raw)


class _MockPostedAddTimeAPI:
    def __init__(self, mode="updated"):
        self.mode = mode
        self.calls = []
        self.reads = 0
        self.posts = 0
        self.get = self.read
        self.post = self.write

    def read(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        assert url == POSTED_CASE_LIST_URL.format(user_id=POSTED_DASHBOARD_USER_ID)
        self.reads += 1
        changed = self.reads > 1 and self.mode != "countdown_only"
        if self.mode == "lost_update" and self.reads == 3:
            changed = False
        row = {
            "case_id": 123,
            "case_number": 2072264,
            "case_status": "Posted",
            "due_date1": "2026-11-22 04:16:00" if changed else "2026-11-22 01:16:00",
            "due_date": "2026-11-22 04:16" if changed else "2026-11-22 01:16",
            "case_tat_time": 241766 - self.reads,
            "case_tat_accurate": f"67 h {12 - self.reads} m",
            "optional_notes": None,
            "attachments": [],
            "rad_tat": "",
        }
        if self.mode in ("missing_due", "missing_due_after") and (
            self.mode == "missing_due" or self.reads > 1
        ):
            row.pop("due_date1", None)
            row.pop("due_date", None)
        if self.mode == "invalid_due":
            row["due_date1"] = "invalid-deadline"
        if self.mode == "wrong_case" and self.reads > 1:
            row["case_id"] = 999
            row["case_number"] = 888
        records = [row]
        if self.reads > 1:
            other = dict(row, case_id=321, case_number=654)
            records = [other, row] if self.reads == 2 else [row, other]
        if self.mode == "empty_after" and self.reads > 1:
            records = []
        body = {
            "content": records,
            "response": {"error": 0, "sys_msg": "", "message": "Success"},
        }
        return _MockSavedResponse(
            200,
            ("data:" + json.dumps(body) + "\n\n").encode(),
            "text/event-stream",
        )

    def write(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        self.posts += 1
        assert url == ADD_TIME_URL.format(case_id="123")
        assert json.loads(kwargs["data"]) == {"tat": 3}
        error = 1 if self.mode == "rejected" else 0
        return _MockSavedResponse(200, {
            "content": None,
            "response": {
                "error": error,
                "sys_msg": "",
                "message": "Rejected" if error else "Success",
            },
        })


class PostedAddTimeOfflineTests(unittest.TestCase):
    def setUp(self):
        self.config_patches = patch.multiple(
            sys.modules[__name__],
            ADD_TIME_HOURS="3",
            CASE_TAT_CASE_NUMBER="2072264",
        )
        self.config_patches.start()

    def tearDown(self):
        self.config_patches.stop()

    def execute(self, mode="updated"):
        api = _MockPostedAddTimeAPI(mode)
        evidence = {}
        test_TAT_013_posted_case_add_time_updates_due_in(api, evidence.__setitem__)
        return api, evidence

    def test_due_in_update_and_persistence(self):
        api, evidence = self.execute()
        self.assertEqual([method for method, _, _ in api.calls], ["GET", "POST", "GET", "GET"])
        self.assertEqual(api.posts, 1)
        self.assertEqual(evidence["case_id"], "123")

    def test_countdown_drift_is_rejected(self):
        api = _MockPostedAddTimeAPI("countdown_only")
        evidence = {}
        with self.assertRaisesRegex(AssertionError, "did not change Due In"):
            test_TAT_013_posted_case_add_time_updates_due_in(api, evidence.__setitem__)
        self.assertEqual(api.posts, 1)

    def test_update_must_persist(self):
        api = _MockPostedAddTimeAPI("lost_update")
        evidence = {}
        with self.assertRaisesRegex(AssertionError, "did not persist"):
            test_TAT_013_posted_case_add_time_updates_due_in(api, evidence.__setitem__)
        self.assertEqual(api.reads, 3)

    def test_missing_due_in_rejects_write(self):
        api = _MockPostedAddTimeAPI("missing_due")
        evidence = {}
        with self.assertRaisesRegex(pytest.fail.Exception, "has no Due In deadline"):
            test_TAT_013_posted_case_add_time_updates_due_in(api, evidence.__setitem__)
        self.assertEqual(api.posts, 0)

    def test_empty_readback_is_rejected(self):
        api = _MockPostedAddTimeAPI("empty_after")
        evidence = {}
        with self.assertRaisesRegex(pytest.fail.Exception, "verifying the submitted Add Time update"):
            test_TAT_013_posted_case_add_time_updates_due_in(api, evidence.__setitem__)
        self.assertEqual(api.posts, 1)

    def test_business_rejection_stops_before_readback(self):
        api = _MockPostedAddTimeAPI("rejected")
        evidence = {}
        with self.assertRaises(AssertionError):
            test_TAT_013_posted_case_add_time_updates_due_in(api, evidence.__setitem__)
        self.assertEqual(api.posts, 1)
        self.assertEqual(api.reads, 1)


# Offline HTTP capture checks; these tests do not opt into automatic capture.
_ORIGINAL_REQUEST = Session.request


def test_offline_tests_do_not_patch_clients(request):
    assert "capture_swagger_http" not in request.fixturenames
    assert Session.request is _ORIGINAL_REQUEST
    assert not hasattr(request.node, "_swagger_calls")


def test_explicit_ic_capture_patches_clients_and_records_requests(request, monkeypatch):
    from playwright.sync_api import APIRequestContext

    original_get = APIRequestContext.get
    response = SimpleNamespace(status_code=200, headers={"content-type": "application/json"},
                               text='{"success": true}')
    monkeypatch.setattr(Session, "request", lambda *args, **kwargs: response)
    request.getfixturevalue("capture_swagger_http")
    assert APIRequestContext.get is not original_get
    assert requests.get("https://example.invalid/cases") is response
    calls = request.node._swagger_calls
    assert len(calls) == 1
    assert calls[0]["method"] == "GET"
    assert calls[0]["status"] == 200
    assert calls[0]["response"] == {"success": True}
