"""BP_001–BP_014: verify PHP and C# body-part APIs.

Run with:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_bodypart.py -v -s
"""

import json
import re

import pytest

pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from input_data import (
    BEARER_TOKEN,
    MARKETPLACE_API_URL,
    WORKSPACE_API_URL,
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




PHP_BODY_PARTS_URL = MARKETPLACE_API_URL + "/case/get_all_body_part_from_dp"
CSHARP_BODY_PARTS_URL = WORKSPACE_API_URL + "/case/get_all_body_part_from_dp"

BODY_PART_NAME_FIELDS = {
    "bodypart",
    "bodypartdescription",
    "bodypartlabel",
    "bodypartname",
    "dpbodypart",
    "dpbodypartname",
}
BODY_PART_ID_FIELDS = {
    "bodypartid",
    "bodypartidentifier",
    "dpbodypartid",
    "id",
}
GENERIC_NAME_FIELDS = {"label", "name", "text", "value"}


@pytest.fixture(scope="module")
def bodypart_api(playwright):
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


def response_json(response, label, allow_empty=False):
    assert response.status == 200, f"{label} returned HTTP {response.status}"
    assert "json" in response.headers.get("content-type", "").lower(), (
        f"{label} did not return JSON"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{label} returned invalid JSON", pytrace=False)
    assert isinstance(body, (dict, list)), (
        f"{label} returned an invalid JSON structure"
    )
    assert_no_api_error(body, label)
    if not allow_empty:
        assert body, f"{label} returned an empty response"
    return body


def assert_no_api_error(value, label):
    assert_no_response_errors(value, label)


def bodypart_records(value):
    records = []

    def visit(item):
        if isinstance(item, dict):
            fields = {compact_key(key): child for key, child in item.items()}
            bodypart_id = next(
                (
                    scalar_text(fields[field])
                    for field in BODY_PART_ID_FIELDS
                    if field in fields and scalar_text(fields[field]) is not None
                ),
                None,
            )
            name_fields = BODY_PART_NAME_FIELDS
            name = next(
                (
                    scalar_text(fields[field])
                    for field in name_fields
                    if field in fields and scalar_text(fields[field]) is not None
                ),
                None,
            )
            if name is None and bodypart_id is not None:
                name = next(
                    (
                        scalar_text(fields[field])
                        for field in GENERIC_NAME_FIELDS
                        if field in fields
                        and scalar_text(fields[field]) is not None
                    ),
                    None,
                )
            if name is not None:
                records.append({"id": bodypart_id, "name": name})
            for child in item.values():
                visit(child)
        elif isinstance(item, list):
            for child in item:
                if isinstance(child, str) and child.strip():
                    records.append({"id": None, "name": child.strip()})
                else:
                    visit(child)

    visit(value)
    return records


def get_body_parts(api, backend):
    endpoint = PHP_BODY_PARTS_URL if backend == "php" else CSHARP_BODY_PARTS_URL
    label = f"{backend.upper()} body-part list"
    response = checked_api_call(api.get,endpoint, max_redirects=0)
    body = response_json(response, label)
    records = bodypart_records(body)
    assert records, f"{label} contained no body-part records"
    for index, record in enumerate(records):
        assert_required_fields(record, ("name",), f"{label}[{index}]")
    return records


def unique_mapping(records, field, label):
    mapping = {}
    for record in records:
        value = record[field]
        assert value, f"{label} body part {record['name']!r} has no {field}"
        key = normalized_text(value)
        assert key not in mapping, (
            f"{label} contains duplicate body-part {field} {value!r}"
        )
        mapping[key] = normalized_text(record["name"])
    return mapping


def test_BP_001_retrieve_body_parts_from_php(bodypart_api, record_property):
    records = get_body_parts(bodypart_api, "php")
    record_property("php_body_part_count", len(records))
    record_property("expected_result", "PHP returns its body-part list")


def test_BP_002_retrieve_body_parts_from_csharp(bodypart_api, record_property):
    records = get_body_parts(bodypart_api, "csharp")
    record_property("csharp_body_part_count", len(records))
    record_property("expected_result", "C# returns its body-part list")


def test_BP_003_compare_body_part_names(bodypart_api, record_property):
    php = get_body_parts(bodypart_api, "php")
    csharp = get_body_parts(bodypart_api, "csharp")
    php_names = {normalized_text(item["name"]) for item in php}
    csharp_names = {normalized_text(item["name"]) for item in csharp}
    assert_expected_response(php_names, csharp_names, label=lambda: ("PHP and C# body-part names differ: "
        f"PHP-only={sorted(php_names - csharp_names)}, "
        f"C#-only={sorted(csharp_names - php_names)}"))
    record_property("body_part_count", len(php_names))
    record_property("expected_result", "PHP and C# body-part names match")


def test_BP_004_compare_body_part_ids(bodypart_api, record_property):
    php = get_body_parts(bodypart_api, "php")
    csharp = get_body_parts(bodypart_api, "csharp")
    php_by_id = unique_mapping(php, "id", "PHP")
    csharp_by_id = unique_mapping(csharp, "id", "C#")
    assert_expected_response(php_by_id, csharp_by_id, label=lambda: ("PHP and C# body-part IDs or their corresponding names differ: "
        f"PHP-only={sorted(php_by_id.keys() - csharp_by_id.keys())}, "
        f"C#-only={sorted(csharp_by_id.keys() - php_by_id.keys())}"))
    record_property("body_part_id_count", len(php_by_id))
    record_property("expected_result", "Corresponding PHP and C# body-part IDs match")


def test_BP_005_compare_body_part_counts(bodypart_api, record_property):
    php = get_body_parts(bodypart_api, "php")
    csharp = get_body_parts(bodypart_api, "csharp")
    assert len(php) == len(csharp), (
        f"PHP returned {len(php)} body parts; C# returned {len(csharp)}"
    )
    record_property("php_body_part_count", len(php))
    record_property("csharp_body_part_count", len(csharp))
    record_property("expected_result", "Both APIs return the same body-part count")


def test_BP_006_verify_response_structure(bodypart_api, record_property):
    for backend in ("php", "csharp"):
        records = get_body_parts(bodypart_api, backend)
        missing_names = [item for item in records if not item["name"].strip()]
        assert not missing_names, (
            f"{backend.upper()} response contains body parts without names"
        )
        record_property(f"{backend}_body_part_count", len(records))
    record_property(
        "expected_result",
        "Both APIs return structured body-part records with names",
    )


def test_BP_007_verify_duplicate_body_parts(bodypart_api, record_property):
    for backend in ("php", "csharp"):
        records = get_body_parts(bodypart_api, backend)
        unique_mapping(records, "id", f"{backend.upper()} body-part list")
    record_property(
        "expected_result",
        "No duplicate body-part IDs; repeated names may represent combinations",
    )


def test_BP_008_verify_empty_body_part_list(bodypart_api, record_property):
    results = {}
    for backend, endpoint in (
        ("php", PHP_BODY_PARTS_URL),
        ("csharp", CSHARP_BODY_PARTS_URL),
    ):
        response = checked_api_call(bodypart_api.get,endpoint, allow_empty=True, max_redirects=0)
        label = f"{backend.upper()} body-part list"
        assert response.status < 500, (
            f"{label} returned server error HTTP {response.status}"
        )
        if response.status == 204:
            results[backend] = []
            continue
        body = response_json(response, label, allow_empty=True)
        results[backend] = bodypart_records(body)

    if bool(results["php"]) != bool(results["csharp"]):
        pytest.fail(
            "PHP and C# disagree about whether the body-part list is empty"
        )
    if results["php"]:
        pytest.skip(
            "The configured APIs return body parts; an empty-list configuration "
            "is required to exercise this scenario"
        )
    record_property("expected_result", "Both APIs handle an empty body-part list")


def test_BP_009_verify_repeated_api_requests(bodypart_api, record_property):
    for backend in ("php", "csharp"):
        first = get_body_parts(bodypart_api, backend)
        second = get_body_parts(bodypart_api, backend)
        assert_expected_response(first, second, label=lambda: (f"{backend.upper()} body-part data changed between repeated requests"))
        record_property(f"{backend}_body_part_count", len(first))
    record_property(
        "expected_result",
        "Repeated body-part responses remain consistent",
    )


def test_BP_010_verify_missing_authentication(playwright, record_property):
    anonymous_api = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    endpoints = (
        ("PHP body-part list", PHP_BODY_PARTS_URL),
        ("C# body-part list", CSHARP_BODY_PARTS_URL),
    )
    observed = {}
    try:
        for label, endpoint in endpoints:
            response = checked_api_call(anonymous_api.get,endpoint, allow_business_errors=True, max_redirects=0)
            body = None
            if "json" in response.headers.get("content-type", "").lower():
                try:
                    body = response.json()
                except ValueError:
                    body = None
            message = (
                json.dumps(body, default=str)
                if body is not None
                else response.text()
            )
            auth_error = bool(re.search(
                r"unauthori[sz]ed|authentication required|access denied|"
                r"forbidden|invalid token|token required|not authenticated",
                message,
                re.IGNORECASE,
            ))
            denied = response.status in (401, 403) or auth_error
            assert denied, (
                f"Unauthenticated {label} request was not denied "
                f"(HTTP {response.status})"
            )
            observed[label] = response.status
    finally:
        anonymous_api.dispose()
    record_property("unauthenticated_statuses", str(observed))
    record_property(
        "expected_result",
        "Both body-part APIs deny unauthenticated requests",
    )


def test_BP_011_verify_invalid_authentication_token(playwright, record_property):
    invalid_api = playwright.request.new_context(
        extra_http_headers={
            "Accept": "application/json",
            "Authorization": "Bearer invalid-bodypart-test-token",
        },
        timeout=TIMEOUT,
    )
    endpoints = (
        ("PHP body-part list", PHP_BODY_PARTS_URL),
        ("C# body-part list", CSHARP_BODY_PARTS_URL),
    )
    observed = {}
    try:
        for label, endpoint in endpoints:
            response = checked_api_call(invalid_api.get,endpoint, allow_business_errors=True, max_redirects=0)
            body = None
            if "json" in response.headers.get("content-type", "").lower():
                try:
                    body = response.json()
                except ValueError:
                    body = None
            message = (
                json.dumps(body, default=str)
                if body is not None
                else response.text()
            )
            auth_error = bool(re.search(
                r"unauthori[sz]ed|authentication required|access denied|"
                r"forbidden|invalid token|token required|not authenticated",
                message,
                re.IGNORECASE,
            ))
            assert response.status in (401, 403) or auth_error, (
                f"Invalid-token {label} request was not denied "
                f"(HTTP {response.status})"
            )
            observed[label] = response.status
    finally:
        invalid_api.dispose()
    record_property("invalid_token_statuses", str(observed))
    record_property(
        "expected_result",
        "Both body-part APIs reject an invalid authentication token",
    )


def test_BP_012_verify_unsupported_http_method(bodypart_api, record_property):
    endpoints = (
        ("PHP body-part list", PHP_BODY_PARTS_URL),
        ("C# body-part list", CSHARP_BODY_PARTS_URL),
    )
    observed = {}
    for label, endpoint in endpoints:
        response = checked_api_call(bodypart_api.post,endpoint, allow_business_errors=True, max_redirects=0)
        body = None
        if "json" in response.headers.get("content-type", "").lower():
            try:
                body = response.json()
            except ValueError:
                body = None
        rejected = response.status in (400, 404, 405, 415, 422)
        if isinstance(body, dict):
            rejected = rejected or any(
                envelope.get("success") in (False, 0, "0", "false")
                or envelope.get("error") not in (None, False, 0, "0", "")
                or str(envelope.get("status", "")).lower()
                in {"error", "failed", "failure"}
                for envelope in (body, body.get("response"))
                if isinstance(envelope, dict)
            )
        assert rejected, (
            f"{label} accepted POST instead of rejecting the unsupported method "
            f"(HTTP {response.status})"
        )
        observed[label] = response.status
    record_property("post_statuses", str(observed))
    record_property(
        "expected_result",
        "Both body-part APIs reject unsupported POST requests",
    )


def test_BP_013_compare_body_part_ordering(bodypart_api, record_property):
    php = get_body_parts(bodypart_api, "php")
    csharp = get_body_parts(bodypart_api, "csharp")
    php_order = [normalized_text(item["name"]) for item in php]
    csharp_order = [normalized_text(item["name"]) for item in csharp]
    assert_expected_response(php_order, csharp_order, label=lambda: ("PHP and C# body-part ordering differs: "
        f"PHP={php_order}, C#={csharp_order}"))
    record_property("ordered_body_part_count", len(php_order))
    record_property(
        "expected_result",
        "PHP and C# body-part order is consistent",
    )


def test_BP_014_verify_api_consistency_after_refresh(
    bodypart_api, record_property,
):
    before = {
        backend: get_body_parts(bodypart_api, backend)
        for backend in ("php", "csharp")
    }
    after = {
        backend: get_body_parts(bodypart_api, backend)
        for backend in ("php", "csharp")
    }
    for backend in ("php", "csharp"):
        assert_expected_response(before[backend], after[backend], label=lambda: (f"{backend.upper()} body-part data changed after refresh"))
    before_names = {
        backend: [normalized_text(item["name"]) for item in before[backend]]
        for backend in ("php", "csharp")
    }
    after_names = {
        backend: [normalized_text(item["name"]) for item in after[backend]]
        for backend in ("php", "csharp")
    }
    assert_expected_response(before_names["php"], before_names["csharp"], label=lambda: ("PHP and C# body-part options differed before refresh"))
    assert_expected_response(after_names["php"], after_names["csharp"], label=lambda: ("PHP and C# body-part options differed after refresh"))
    record_property("refreshed_body_part_count", len(after_names["php"]))
    record_property(
        "expected_result",
        "PHP and C# API body-part data remains consistent after refresh",
    )
