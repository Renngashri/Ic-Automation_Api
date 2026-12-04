"""RT_001–RT_015: compare read-type data from the PHP/C# APIs and IC UI."""

import re

import pytest

pytestmark = pytest.mark.usefixtures("capture_swagger_http")
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from ..ic_config import (
    BEARER_TOKEN,
    MARKETPLACE_API_URL,
    TIMEOUT,
    WORKSPACE_API_URL,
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




PHP_READ_TYPES_URL = MARKETPLACE_API_URL + "/read_type/case"
CSHARP_READ_TYPES_URL = WORKSPACE_API_URL + "/read_type/case"
PHP_USER_ID = get_setting("READ_TYPE_PHP_USER_ID", "4110").strip()
CSHARP_USER_ID = int(get_setting("READ_TYPE_CSHARP_USER_ID", "2566"))
PHP_USER_ROLE = get_setting("READ_TYPE_PHP_USER_ROLE", "rad_tech").strip()
CSHARP_USER_ROLE = int(get_setting("READ_TYPE_CSHARP_USER_ROLE", "3"))
INVALID_USER_ID = get_setting("READ_TYPE_INVALID_USER_ID", "2147483647").strip()
INVALID_PHP_USER_ROLE = get_setting(
    "READ_TYPE_INVALID_PHP_USER_ROLE", "unsupported_role"
).strip()
INVALID_CSHARP_USER_ROLE = int(get_setting("READ_TYPE_INVALID_CSHARP_USER_ROLE", "999"))

# The current C# endpoint includes Peer Review for role 3; PHP's rad_tech
# response does not. Keep this explicit so other cross-backend differences fail.
CSHARP_ROLE_SPECIFIC_READ_TYPES = {"peer review": "17"}

ID_FIELDS = {
    "id",
    "readtypeid",
    "readtypeidentifier",
    "readtypekey",
    "readtypecode",
    "typeid",
}
NAME_FIELDS = {
    "label",
    "name",
    "readtype",
    "readtypedescription",
    "readtypename",
    "type",
    "typename",
}


@pytest.fixture(scope="module")
def read_type_api(playwright):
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


def compact_key(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def scalar_text(value):
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        text = str(value).strip()
        return text or None
    return None


def response_json(response, label):
    assert response.status == 200, f"{label} returned HTTP {response.status}"
    assert "json" in response.headers.get("content-type", "").lower(), (
        f"{label} did not return JSON"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{label} returned invalid JSON", pytrace=False)
    assert isinstance(body, (dict, list)) and body, (
        f"{label} returned an empty or invalid response"
    )
    assert_no_api_error(body, label)
    return body


def assert_no_api_error(value, label):
    assert_no_response_errors(value, label)


def read_type_records(value):
    records = []

    def visit(item):
        if isinstance(item, dict):
            fields = {compact_key(key): child for key, child in item.items()}
            read_type_id = next(
                (
                    scalar_text(fields[key])
                    for key in ID_FIELDS
                    if key in fields and scalar_text(fields[key]) is not None
                ),
                None,
            )
            name = next(
                (
                    scalar_text(fields[key])
                    for key in NAME_FIELDS
                    if key in fields and scalar_text(fields[key]) is not None
                ),
                None,
            )
            if read_type_id is not None or name is not None:
                records.append({"id": read_type_id, "name": name})
            for child in item.values():
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)

    visit(value)
    return records


def retrieve_read_types(api, backend):
    if backend == "php":
        response = checked_api_call(api.get,
            PHP_READ_TYPES_URL,
            params={"user_role": PHP_USER_ROLE, "user_id": PHP_USER_ID},
            max_redirects=0,
        )
    else:
        response = checked_api_call(api.fetch,
            CSHARP_READ_TYPES_URL,
            method="GET",
            data={"user_id": CSHARP_USER_ID, "user_role": CSHARP_USER_ROLE},
            max_redirects=0,
        )
    label = f"{backend.upper()} read-type list"
    body = response_json(response, label)
    records = read_type_records(body)
    assert records, f"{label} contained no read-type records"
    for index, record in enumerate(records):
        assert_required_fields(record, ("id", "name"), f"{label}[{index}]")
    return records


def normalized_name(value):
    return " ".join(value.split()).casefold()


def unique_mapping(records, key, label):
    mapping = {}
    for record in records:
        value = record[key]
        assert value, f"{label} read type is missing its {key}"
        normalized = normalized_name(value)
        assert normalized not in mapping, (
            f"{label} contains duplicate read-type {key} {value!r}"
        )
        mapping[normalized] = record["name" if key == "id" else "id"]
    return mapping


def read_type_map(records, backend):
    return unique_mapping(records, "name", backend)


def comparable_read_type_maps(read_type_api):
    php = read_type_map(retrieve_read_types(read_type_api, "php"), "PHP")
    csharp = read_type_map(retrieve_read_types(read_type_api, "csharp"), "C#")
    php_only = php.keys() - csharp.keys()
    csharp_only = csharp.keys() - php.keys()
    assert not php_only, f"PHP-only read types: {sorted(php_only)}"
    assert_expected_response(csharp_only, CSHARP_ROLE_SPECIFIC_READ_TYPES.keys(), label=lambda: ("Unexpected C#-only read types: "
        f"{sorted(csharp_only)}; expected "
        f"{sorted(CSHARP_ROLE_SPECIFIC_READ_TYPES)}"))
    assert_expected_response({
        name: csharp[name] for name in csharp_only
    }, CSHARP_ROLE_SPECIFIC_READ_TYPES, label=lambda: ("C# role-specific read-type IDs changed"))
    return php, csharp


def request_invalid_identity(api, backend, *, missing_user_id):
    if backend == "php":
        params = {"user_role": PHP_USER_ROLE}
        if not missing_user_id:
            params["user_id"] = INVALID_USER_ID
        return checked_api_call(api.get,PHP_READ_TYPES_URL, allow_business_errors=True, params=params, max_redirects=0)

    payload = {"user_role": CSHARP_USER_ROLE}
    if not missing_user_id:
        payload["user_id"] = int(INVALID_USER_ID)
    return checked_api_call(api.fetch,
        CSHARP_READ_TYPES_URL, allow_business_errors=True,
        method="GET",
        data=payload,
        max_redirects=0,
    )


def request_invalid_role(api, backend, *, missing_user_role):
    if backend == "php":
        params = {"user_id": PHP_USER_ID}
        if not missing_user_role:
            params["user_role"] = INVALID_PHP_USER_ROLE
        return checked_api_call(api.get,PHP_READ_TYPES_URL, allow_business_errors=True, params=params, max_redirects=0)

    payload = {"user_id": CSHARP_USER_ID}
    if not missing_user_role:
        payload["user_role"] = INVALID_CSHARP_USER_ROLE
    return checked_api_call(api.fetch,
        CSHARP_READ_TYPES_URL, allow_business_errors=True,
        method="GET",
        data=payload,
        max_redirects=0,
    )


def assert_default_read_types(response, backend, scenario, expected_records):
    label = f"{backend.upper()} {scenario}"
    body = response_json(response, label)
    records = read_type_records(body)
    assert records, f"{label} returned neither an error nor read types"
    expected = sorted(
        (record["id"], normalized_name(record["name"] or ""))
        for record in expected_records
    )
    actual = sorted(
        (record["id"], normalized_name(record["name"] or ""))
        for record in records
    )
    assert_expected_response(actual, expected, label=lambda: (f"{label} did not return the backend's default read-type list"))


def request_read_types_without_auth(api, backend):
    if backend == "php":
        return checked_api_call(api.get,
            PHP_READ_TYPES_URL, allow_business_errors=True,
            params={"user_role": PHP_USER_ROLE, "user_id": PHP_USER_ID},
            max_redirects=0,
        )
    return checked_api_call(api.fetch,
        CSHARP_READ_TYPES_URL, allow_business_errors=True,
        method="GET",
        data={"user_id": CSHARP_USER_ID, "user_role": CSHARP_USER_ROLE},
        max_redirects=0,
    )


def open_assignment_page(page):
    login_imaging_center(page)
    rta_tab = page.locator("a.tab-padding-left").filter(has_text="Ready to Assign")
    rta_heading = "Ready to Assign\nClick a study to view the details"
    for _ in range(4):
        if rta_heading in page.locator("body").inner_text():
            break
        rta_tab.click()
        for _ in range(20):
            if rta_heading in page.locator("body").inner_text():
                break
            page.wait_for_timeout(250)
    assert rta_heading in page.locator("body").inner_text(), (
        "Could not open the Ready To Assign worklist"
    )

    row_checkboxes = page.locator(
        'input[aria-label*="toggle row selection"]'
    )
    row_checkboxes.first.wait_for(state="visible")
    row_checkboxes.first.locator("xpath=..").click(force=True)
    assert row_checkboxes.first.is_checked(), "Could not select an RTA case"

    assign_button = page.locator("#assignCaseButton")
    assign_button.wait_for(state="visible")
    assign_button.click()
    confirmation = page.locator(
        'button[ng-click="confirmedAssignCases()"]:visible'
    )
    try:
        confirmation.wait_for(state="visible", timeout=5000)
    except PlaywrightTimeoutError:
        pass
    if confirmation.is_visible():
        # This confirmation only navigates to the assignment form.
        confirmation.click()
    page.wait_for_function(
        "() => window.location.hash.includes('/assignCasesPage')",
        timeout=30000,
    )


def assignment_ui_read_type_names(page, expected):
    assignment_frame = page.frame_locator("#assignCasesIframe")
    read_type_select = assignment_frame.locator("mat-select.read-type-select")
    read_type_select.wait_for(state="visible", timeout=TIMEOUT)
    if read_type_select.get_attribute("aria-expanded") == "true":
        read_type_select.press("Escape")

    expanded_select = assignment_frame.locator(
        'mat-select.read-type-select[aria-expanded="true"]'
    )
    for attempt in range(2):
        read_type_select.click()
        try:
            expanded_select.wait_for(state="visible", timeout=5000)
            break
        except PlaywrightTimeoutError:
            if attempt == 1:
                raise
            page.wait_for_timeout(1000)

    options = assignment_frame.locator("mat-option")
    options.first.wait_for(state="visible", timeout=TIMEOUT)
    actual_names = [normalized_name(option.inner_text()) for option in options.all()]
    read_type_select.press("Escape")

    expected_names = set(expected)
    actual_name_set = set(actual_names)
    assert len(actual_names) == len(actual_name_set), (
        "Assignment UI contains duplicate read-type options: "
        f"{actual_names}"
    )
    assert_expected_response(actual_name_set, expected_names, label=lambda: ("Assignment UI read-type options differ from the PHP API: "
        f"UI-only={sorted(actual_name_set - expected_names)}, "
        f"API-only={sorted(expected_names - actual_name_set)}"))
    return actual_name_set


def test_RT_001_retrieve_read_types_from_php(read_type_api, record_property):
    records = retrieve_read_types(read_type_api, "php")
    record_property("php_read_type_count", len(records))
    record_property("expected_result", "PHP returns read types for the configured user")


def test_RT_002_retrieve_read_types_from_csharp(read_type_api, record_property):
    records = retrieve_read_types(read_type_api, "csharp")
    record_property("csharp_read_type_count", len(records))
    record_property("expected_result", "C# returns read types for the configured user")


def test_RT_003_compare_read_type_values(read_type_api, record_property):
    php, csharp = comparable_read_type_maps(read_type_api)
    record_property("shared_read_type_count", len(php))
    record_property("csharp_role_specific_read_types", str(CSHARP_ROLE_SPECIFIC_READ_TYPES))
    record_property(
        "expected_result",
        "Shared read-type values match; configured C# role-specific values are identified",
    )


def test_RT_004_compare_read_type_ids(read_type_api, record_property):
    php, csharp = comparable_read_type_maps(read_type_api)
    assert_expected_response({name: csharp[name] for name in php}, php, label=lambda: ("IDs for shared PHP and C# read types differ"))
    record_property("shared_read_type_count", len(php))
    record_property("expected_result", "IDs for corresponding shared read types match")


def test_RT_005_compare_read_type_counts(read_type_api, record_property):
    php, csharp = comparable_read_type_maps(read_type_api)
    csharp_eligible_count = len(csharp) - len(CSHARP_ROLE_SPECIFIC_READ_TYPES)
    assert len(php) == csharp_eligible_count, (
        f"PHP returned {len(php)} shared read types; "
        f"C# returned {csharp_eligible_count}"
    )
    record_property("php_raw_read_type_count", len(php))
    record_property("csharp_raw_read_type_count", len(csharp))
    record_property("eligible_read_type_count", len(php))
    record_property("expected_result", "Shared eligible read-type counts match")


def test_RT_006_verify_read_type_response_structure(read_type_api, record_property):
    for backend in ("php", "csharp"):
        records = retrieve_read_types(read_type_api, backend)
        missing_fields = [
            record for record in records if not record["id"] or not record["name"]
        ]
        assert not missing_fields, (
            f"{backend.upper()} response contains read types missing an ID or name: "
            f"{missing_fields}"
        )
    record_property("expected_result", "Both APIs return read-type IDs and names")


def test_RT_007_check_duplicate_read_type_ids(read_type_api, record_property):
    for backend in ("php", "csharp"):
        records = retrieve_read_types(read_type_api, backend)
        unique_mapping(records, "id", backend.upper())
    record_property("expected_result", "Neither API returns duplicate read-type IDs")


def test_RT_008_repeat_read_type_retrieval(read_type_api, record_property):
    for backend in ("php", "csharp"):
        first = retrieve_read_types(read_type_api, backend)
        second = retrieve_read_types(read_type_api, backend)
        first_values = sorted(
            (record["id"], normalized_name(record["name"] or "")) for record in first
        )
        second_values = sorted(
            (record["id"], normalized_name(record["name"] or "")) for record in second
        )
        assert_expected_response(first_values, second_values, label=lambda: (f"{backend.upper()} responses changed between repeated requests"))
    record_property("expected_result", "Repeated read-type responses are consistent")


@pytest.mark.parametrize("backend", ("php", "csharp"))
def test_RT_009_invalid_user_id(read_type_api, backend, record_property):
    expected = retrieve_read_types(read_type_api, backend)
    response = request_invalid_identity(
        read_type_api, backend, missing_user_id=False
    )
    assert_default_read_types(response, backend, "invalid user ID", expected)
    record_property(f"{backend}_invalid_user_status", response.status)
    record_property(
        "expected_result",
        "Invalid user ID returns the same default read-type list as a valid request",
    )


@pytest.mark.parametrize("backend", ("php", "csharp"))
def test_RT_010_missing_user_id(read_type_api, backend, record_property):
    expected = retrieve_read_types(read_type_api, backend)
    response = request_invalid_identity(
        read_type_api, backend, missing_user_id=True
    )
    assert_default_read_types(response, backend, "missing user ID", expected)
    record_property(f"{backend}_missing_user_status", response.status)
    record_property(
        "expected_result",
        "Missing user ID returns the same default read-type list as a valid request",
    )


@pytest.mark.parametrize("backend", ("php", "csharp"))
def test_RT_011_invalid_user_role(read_type_api, backend, record_property):
    expected = retrieve_read_types(read_type_api, backend)
    response = request_invalid_role(
        read_type_api, backend, missing_user_role=False
    )
    assert_default_read_types(response, backend, "invalid user role", expected)
    record_property(f"{backend}_invalid_role_status", response.status)
    record_property(
        "expected_result",
        "Unsupported role returns the backend's default read-type list",
    )


@pytest.mark.parametrize("backend", ("php", "csharp"))
def test_RT_012_missing_user_role(read_type_api, backend, record_property):
    expected = retrieve_read_types(read_type_api, backend)
    response = request_invalid_role(
        read_type_api, backend, missing_user_role=True
    )
    assert_default_read_types(response, backend, "missing user role", expected)
    record_property(f"{backend}_missing_role_status", response.status)
    record_property(
        "expected_result",
        "Missing role returns the backend's default read-type list",
    )


def test_RT_013_missing_authentication(playwright, record_property):
    anonymous_api = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    statuses = {}
    try:
        for backend in ("php", "csharp"):
            response = request_read_types_without_auth(anonymous_api, backend)
            assert response.status in (401, 403), (
                f"Unauthenticated {backend} read-type request was not denied "
                f"(HTTP {response.status})"
            )
            statuses[backend.lower()] = response.status
    finally:
        anonymous_api.dispose()
    record_property("unauthenticated_statuses", str(statuses))
    record_property(
        "expected_result",
        "Both read-type endpoints deny requests without authentication",
    )


def test_RT_014_assignment_ui_read_types(
    page, read_type_api, record_property,
):
    expected = read_type_map(retrieve_read_types(read_type_api, "php"), "PHP")
    open_assignment_page(page)
    actual = assignment_ui_read_type_names(page, expected)
    assert_expected_response(actual, expected.keys())
    record_property("assignment_ui_read_type_count", len(actual))
    record_property(
        "expected_result",
        "Assignment UI read-type names match the PHP API",
    )


def test_RT_015_assignment_read_types_after_refresh(
    page, read_type_api, record_property,
):
    expected = read_type_map(retrieve_read_types(read_type_api, "php"), "PHP")
    open_assignment_page(page)
    before = assignment_ui_read_type_names(page, expected)
    page.reload(wait_until="domcontentloaded")
    page.wait_for_function(
        "() => window.location.hash.includes('/assignCasesPage')",
        timeout=30000,
    )
    after = assignment_ui_read_type_names(page, expected)
    assert_expected_response(before, after, label=lambda: ("Assignment UI read types changed after refreshing the page"))
    assert_expected_response(after, expected.keys(), label=lambda: ("Assignment UI read-type options after refresh differ from the PHP API"))
    record_property("assignment_ui_read_type_count", len(after))
    record_property(
        "expected_result",
        "Assignment UI read-type names remain consistent after refresh",
    )
