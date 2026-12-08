"""STATE_001–STATE_014: verify PHP and C# country-state APIs.

Run with:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_statedropdown.py -v -s

Override STATE_OTHER_COUNTRY in the environment or .env if a different
supported country is required.
"""

import json
import re

import pytest

pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from input_data import (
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




PHP_STATE_URL = MARKETPLACE_API_URL + "/get_state/{country}"
CSHARP_STATE_URL = WORKSPACE_API_URL + "/get_state/{country}"
OTHER_COUNTRY = get_setting("STATE_OTHER_COUNTRY", "CAN").strip().upper()
INVALID_COUNTRY = "INVALID_COUNTRY_FOR_TEST"

STATE_NAME_FIELDS = {
    "name",
    "state",
    "state_name",
    "statename",
    "state_label",
    "statelabel",
    "state_title",
    "statetitle",
}
STATE_CODE_FIELDS = {
    "code",
    "state_code",
    "statecode",
    "state_abbreviation",
    "stateabbreviation",
    "abbreviation",
    "abbr",
}
STATE_ID_FIELDS = {
    "state_id",
    "stateid",
    "id",
}


@pytest.fixture(scope="module")
def state_api(playwright):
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


def normalized_text(value):
    return " ".join(str(value).split()).casefold()


def scalar_text(value):
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        text = str(value).strip()
        return text or None
    return None


def find_field(record, aliases):
    for key, value in record.items():
        if compact_key(key) in aliases:
            text = scalar_text(value)
            if text is not None:
                return text
    return None


def walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def state_records(value):
    records = []
    seen_objects = set()
    for item in walk_dicts(value):
        name = find_field(item, {compact_key(field) for field in STATE_NAME_FIELDS})
        if name is None:
            continue
        identity = id(item)
        if identity in seen_objects:
            continue
        seen_objects.add(identity)
        code = find_field(item, {compact_key(field) for field in STATE_CODE_FIELDS})
        state_id = find_field(item, {compact_key(field) for field in STATE_ID_FIELDS})
        records.append({
            "name": name,
            "code": code,
            "id": state_id,
        })
    return records


def response_json_or_none(response):
    if "json" not in response.headers.get("content-type", "").lower():
        return None
    try:
        return response.json()
    except ValueError:
        return None


def api_error(response, body):
    if response.status in (400, 401, 403, 404, 409, 422):
        return True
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


def state_list(api, backend, country):
    endpoint = PHP_STATE_URL if backend == "php" else CSHARP_STATE_URL
    response = checked_api_call(api.get,
        endpoint.format(country=country),
        max_redirects=0,
    )
    label = f"{backend.upper()} state list for {country}"
    assert response.status == 200, f"{label} returned HTTP {response.status}"
    assert "json" in response.headers.get("content-type", "").lower(), (
        f"{label} did not return JSON"
    )
    body = response_json_or_none(response)
    assert body is not None, f"{label} returned invalid JSON"
    assert isinstance(body, (dict, list)), f"{label} returned an invalid JSON shape"
    assert not api_error(response, body), (
        f"{label} returned an API error: {error_message(body)}"
    )
    records = state_records(body)
    assert records, f"{label} did not contain any state records"
    assert_success_body(body, "state_list")
    return records


def error_message(value):
    messages = []
    if isinstance(value, dict):
        for key, child in value.items():
            if compact_key(key) in {
                "error", "message", "msg", "detail", "sysmsg", "title",
            }:
                text = scalar_text(child)
                if text:
                    messages.append(text)
            elif isinstance(child, (dict, list)):
                nested = error_message(child)
                if nested:
                    messages.append(nested)
    elif isinstance(value, list):
        for child in value:
            nested = error_message(child)
            if nested:
                messages.append(nested)
    return " | ".join(dict.fromkeys(messages))


def state_map(records, field, label):
    result = {}
    for record in records:
        value = record[field]
        assert value, f"{label} state {record['name']!r} is missing {field}"
        key = normalized_text(value)
        assert key not in result, (
            f"{label} contains duplicate {field} {value!r} "
            f"for {result.get(key)!r} and {record['name']!r}"
        )
        result[key] = record["name"]
    return result


def validate_rejection_or_empty(response, body, label):
    assert response.status < 500, (
        f"{label} returned server error HTTP {response.status}"
    )
    if api_error(response, body):
        return "explicit validation/routing response"
    records = state_records(body) if body is not None else []
    assert not records, (
        f"{label} returned state data instead of rejecting the invalid request"
    )
    if response.status in (200, 204):
        content = body.get("content") if isinstance(body, dict) else body
        assert content in (None, []), (
            f"{label} returned nonempty content for an invalid request"
        )
    return "empty response"


def classify_country_response(api, backend, country, usa_records):
    endpoint = PHP_STATE_URL if backend == "php" else CSHARP_STATE_URL
    response = checked_api_call(api.get,
        endpoint.format(country=country), allow_empty=True, allow_business_errors=True,
        max_redirects=0,
    )
    label = f"{backend.upper()} state request for country {country!r}"
    assert response.status < 500, (
        f"{label} returned server error HTTP {response.status}"
    )
    body = response_json_or_none(response)
    if api_error(response, body):
        return response.status, "explicit validation/routing response"

    records = state_records(body) if body is not None else []
    if records:
        usa_by_name = {
            normalized_text(item["name"]): normalized_text(item["code"] or "")
            for item in usa_records
        }
        returned_by_name = {
            normalized_text(item["name"]): normalized_text(item["code"] or "")
            for item in records
        }
        assert_expected_response(returned_by_name, usa_by_name, label=lambda: (f"{label} returned states that are neither rejected nor the USA "
            "fallback dataset"))
        return response.status, "defaults to USA state list"

    if response.status >= 300:
        return response.status, "routing/validation response"
    assert body is not None, f"{label} returned a non-JSON success response"
    content = body.get("content") if isinstance(body, dict) else body
    assert content in (None, []), (
        f"{label} returned unrecognized successful response content"
    )
    return response.status, "empty response"


def test_STATE_001_retrieve_states_for_usa(state_api, record_property):
    php = state_list(state_api, "php", "USA")
    csharp = state_list(state_api, "csharp", "USA")
    record_property("php_state_count", len(php))
    record_property("csharp_state_count", len(csharp))
    record_property("expected_result", "Both APIs return USA state data")


def test_STATE_002_compare_state_names(state_api, record_property):
    php = state_list(state_api, "php", "USA")
    csharp = state_list(state_api, "csharp", "USA")
    php_names = {normalized_text(item["name"]) for item in php}
    csharp_names = {normalized_text(item["name"]) for item in csharp}
    assert_expected_response(php_names, csharp_names, label=lambda: ("PHP and C# USA state names differ: "
        f"PHP-only={sorted(php_names - csharp_names)}, "
        f"C#-only={sorted(csharp_names - php_names)}"))
    record_property("state_count", len(php_names))
    record_property("expected_result", "PHP and C# state names match")


def test_STATE_003_compare_state_codes(state_api, record_property):
    php = state_list(state_api, "php", "USA")
    csharp = state_list(state_api, "csharp", "USA")
    php_by_name = {
        normalized_text(item["name"]): item["code"]
        for item in php
    }
    csharp_by_name = {
        normalized_text(item["name"]): item["code"]
        for item in csharp
    }
    missing_php_codes = sorted(name for name, code in php_by_name.items() if not code)
    missing_csharp_codes = sorted(
        name for name, code in csharp_by_name.items() if not code
    )
    assert not missing_php_codes and not missing_csharp_codes, (
        "State-code comparison requires codes for every state; "
        f"PHP missing={missing_php_codes}, C# missing={missing_csharp_codes}"
    )
    php_codes = {
        name: normalized_text(code) for name, code in php_by_name.items()
    }
    csharp_codes = {
        name: normalized_text(code) for name, code in csharp_by_name.items()
    }
    assert_expected_response(php_codes.keys(), csharp_codes.keys(), label=lambda: ("Cannot compare state codes because state names differ"))
    mismatches = {
        name: (php_codes[name], csharp_codes[name])
        for name in php_codes
        if php_codes[name] != csharp_codes[name]
    }
    assert not mismatches, f"PHP and C# state codes differ: {mismatches}"
    record_property("state_code_count", len(php_codes))
    record_property("expected_result", "Corresponding state codes match")


def test_STATE_004_compare_state_counts(state_api, record_property):
    php = state_list(state_api, "php", "USA")
    csharp = state_list(state_api, "csharp", "USA")
    assert len(php) == len(csharp), (
        f"PHP returned {len(php)} states; C# returned {len(csharp)}"
    )
    record_property("php_state_count", len(php))
    record_property("csharp_state_count", len(csharp))
    record_property("expected_result", "Both APIs return the same number of states")


def test_STATE_005_verify_response_structure(state_api, record_property):
    for backend in ("php", "csharp"):
        records = state_list(state_api, backend, "USA")
        incomplete = [
            item["name"] for item in records
            if not item["name"].strip()
        ]
        assert not incomplete, (
            f"{backend.upper()} response contains states without names: {incomplete}"
        )
        record_property(f"{backend}_state_count", len(records))
    record_property(
        "expected_result",
        "Both responses contain state names and structured state records",
    )


def test_STATE_006_verify_duplicate_state_entries(state_api, record_property):
    for backend in ("php", "csharp"):
        records = state_list(state_api, backend, "USA")
        state_map(records, "name", f"{backend.upper()} state list")
        for field in ("code", "id"):
            identifiers = [
                normalized_text(item[field]) for item in records if item[field]
            ]
            duplicates = sorted({
                identifier
                for identifier in identifiers
                if identifiers.count(identifier) > 1
            })
            assert not duplicates, (
                f"{backend.upper()} returned duplicate state {field}s: {duplicates}"
            )
    record_property("expected_result", "No duplicate state names or identifiers")


def test_STATE_007_retrieve_states_repeatedly(state_api, record_property):
    for backend in ("php", "csharp"):
        first = state_list(state_api, backend, "USA")
        second = state_list(state_api, backend, "USA")
        first_map = {
            normalized_text(item["name"]): normalized_text(item["code"] or "")
            for item in first
        }
        second_map = {
            normalized_text(item["name"]): normalized_text(item["code"] or "")
            for item in second
        }
        assert_expected_response(first_map, second_map, label=lambda: (f"{backend.upper()} state data changed between consecutive requests"))
        record_property(f"{backend}_state_count", len(first_map))
    record_property("expected_result", "Repeated state-list responses are consistent")


def test_STATE_008_retrieve_states_for_another_country(
    state_api, record_property,
):
    if not OTHER_COUNTRY or normalized_text(OTHER_COUNTRY) == "usa":
        pytest.skip(
            "Set STATE_OTHER_COUNTRY to a supported country code other than USA"
        )
    php = state_list(state_api, "php", OTHER_COUNTRY)
    csharp = state_list(state_api, "csharp", OTHER_COUNTRY)
    php_names = {normalized_text(item["name"]) for item in php}
    csharp_names = {normalized_text(item["name"]) for item in csharp}
    assert_expected_response(php_names, csharp_names, label=lambda: (f"PHP and C# {OTHER_COUNTRY} state names differ: "
        f"PHP-only={sorted(php_names - csharp_names)}, "
        f"C#-only={sorted(csharp_names - php_names)}"))
    record_property("country", OTHER_COUNTRY)
    record_property("state_count", len(php_names))
    record_property("expected_result", "Both APIs return matching country-specific states")


def test_STATE_009_invalid_country_value(state_api, record_property):
    observed = {}
    for backend in ("php", "csharp"):
        usa_records = state_list(state_api, backend, "USA")
        status, outcome = classify_country_response(
            state_api, backend, INVALID_COUNTRY, usa_records
        )
        observed[backend] = f"HTTP {status}: {outcome}"
    record_property("invalid_country_outcomes", json.dumps(observed, sort_keys=True))
    record_property(
        "expected_result",
        "Unsupported country is rejected, empty, or follows the observed USA fallback",
    )


def test_STATE_010_missing_country_parameter(state_api, record_property):
    observed = {}
    for backend, endpoint in (
        ("php", MARKETPLACE_API_URL + "/get_state/"),
        ("csharp", WORKSPACE_API_URL + "/get_state/"),
    ):
        response = checked_api_call(state_api.get,endpoint, allow_empty=True, allow_business_errors=True, max_redirects=0)
        body = response_json_or_none(response)
        outcome = validate_rejection_or_empty(
            response,
            body,
            f"{backend.upper()} state request without country",
        )
        observed[backend] = f"HTTP {response.status}: {outcome}"
    record_property("missing_country_outcomes", json.dumps(observed, sort_keys=True))
    record_property(
        "expected_result",
        "Missing country follows documented route or validation behavior",
    )


def test_STATE_011_empty_country_value(state_api, record_property):
    observed = {}
    for backend in ("php", "csharp"):
        usa_records = state_list(state_api, backend, "USA")
        status, outcome = classify_country_response(
            state_api, backend, "", usa_records
        )
        observed[backend] = f"HTTP {status}: {outcome}"
    record_property("empty_country_outcomes", json.dumps(observed, sort_keys=True))
    record_property(
        "expected_result",
        "Empty country is rejected, empty, or follows the observed USA fallback",
    )


def test_STATE_012_numeric_country_value(state_api, record_property):
    observed = {}
    for backend in ("php", "csharp"):
        usa_records = state_list(state_api, backend, "USA")
        status, outcome = classify_country_response(
            state_api, backend, "12345", usa_records
        )
        observed[backend] = f"HTTP {status}: {outcome}"
    record_property("numeric_country_outcomes", json.dumps(observed, sort_keys=True))
    record_property(
        "expected_result",
        "Numeric country is rejected, empty, or follows the observed USA fallback",
    )


def test_STATE_013_missing_authentication(playwright, record_property):
    anonymous_api = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    observed = {}
    try:
        for backend, endpoint in (
            ("php", PHP_STATE_URL),
            ("csharp", CSHARP_STATE_URL),
        ):
            response = checked_api_call(anonymous_api.get,
                endpoint.format(country="USA"), allow_business_errors=True,
                max_redirects=0,
            )
            body = response_json_or_none(response)
            message = (
                json.dumps(body, default=str)
                if body is not None
                else response.text()
            )
            records = state_records(body) if body is not None else []
            auth_message = bool(re.search(
                r"unauthori[sz]ed|authentication required|access denied|"
                r"forbidden|invalid token|token required|not authenticated",
                message,
                re.IGNORECASE,
            ))
            denied = (
                response.status in (401, 403)
                or api_error(response, body)
                or auth_message
            )
            assert denied, (
                f"Unauthenticated {backend.upper()} state request was not denied "
                f"(HTTP {response.status})"
            )
            assert not records, (
                f"Unauthenticated {backend.upper()} response exposed state data"
            )
            observed[backend] = response.status
    finally:
        anonymous_api.dispose()
    record_property("unauthenticated_statuses", json.dumps(observed, sort_keys=True))
    record_property("expected_result", "Both state APIs deny unauthenticated requests")


def test_STATE_014_compare_state_ordering(state_api, record_property):
    php = state_list(state_api, "php", "USA")
    csharp = state_list(state_api, "csharp", "USA")
    php_order = [normalized_text(item["name"]) for item in php]
    csharp_order = [normalized_text(item["name"]) for item in csharp]
    if set(php_order) != set(csharp_order):
        pytest.fail(
            "Cannot compare state ordering because PHP and C# state sets differ"
        )
    assert_expected_response(php_order, csharp_order, label=lambda: ("PHP and C# state ordering differs: "
        f"PHP={php_order}, C#={csharp_order}"))
    record_property("ordered_state_count", len(php_order))
    record_property("expected_result", "PHP and C# return states in the same order")
