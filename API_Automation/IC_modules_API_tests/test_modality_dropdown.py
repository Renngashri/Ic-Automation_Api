"""MOD_001–MOD_013: verify PHP and C# modality APIs.

Run with:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_modality_dropdown.py -v -s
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




PHP_WORKLIST_MODALITIES_URL = MARKETPLACE_API_URL + "/case/modality_list"
PHP_DICOM_MODALITIES_URL = MARKETPLACE_API_URL + "/get_dicom_modality_list"
CSHARP_DICOM_MODALITIES_URL = WORKSPACE_API_URL + "/get_dicom_modality_list"

CODE_FIELDS = {
    "modality",
    "modalitycode",
    "dicommodality",
    "dicommodalitycode",
}
DESCRIPTION_FIELDS = {
    "description",
    "label",
    "modalitydescription",
    "modalitygroup",
    "modalityname",
    "name",
    "text",
}


@pytest.fixture(scope="module")
def modality_api(playwright):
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


def canonical_code(value):
    return re.sub(r"[^A-Z0-9]", "", str(value).upper())


def canonical_description(value):
    return " ".join(str(value).split()).casefold()


def json_response(response, label):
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
    assert_no_api_error(body, label)
    return body


def assert_no_api_error(value, label):
    assert_no_response_errors(value, label)


def request_modalities(api, endpoint, label, params=None):
    response = checked_api_call(api.get,endpoint, params=params, max_redirects=0)
    return json_response(response, label)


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


def request_optional_type_behavior(api, params, label):
    response = checked_api_call(api.get,
        PHP_DICOM_MODALITIES_URL, allow_business_errors=True,
        params=params,
        max_redirects=0,
    )
    assert response.status < 500, (
        f"{label} returned server error HTTP {response.status}"
    )
    assert "json" in response.headers.get("content-type", "").lower(), (
        f"{label} did not return JSON"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{label} returned invalid JSON", pytrace=False)
    assert isinstance(body, (dict, list)), f"{label} returned invalid JSON structure"
    if api_error(response, body):
        return response.status, "validation/error response", body
    modalities = modality_map(body, label)
    return response.status, "default/list response", modalities


def modality_records(value, path=()):
    records = []
    if isinstance(value, dict):
        normalized = {compact_key(key): child for key, child in value.items()}
        code = next(
            (
                normalized[field]
                for field in CODE_FIELDS
                if field in normalized
                and isinstance(normalized[field], (str, int, float))
                and not isinstance(normalized[field], bool)
                and str(normalized[field]).strip()
            ),
            None,
        )
        description = next(
            (
                normalized[field]
                for field in DESCRIPTION_FIELDS
                if field in normalized
                and isinstance(normalized[field], (str, int, float))
                and not isinstance(normalized[field], bool)
                and str(normalized[field]).strip()
            ),
            None,
        )
        if code is None and description is not None:
            for field in ("code", "value"):
                candidate = normalized.get(field)
                if (
                    isinstance(candidate, (str, int, float))
                    and not isinstance(candidate, bool)
                    and str(candidate).strip()
                ):
                    code = candidate
                    break
        if code is not None:
            normalized_code = canonical_code(code)
            if normalized_code:
                records.append({
                    "code": normalized_code,
                    "description": (
                        str(description).strip() if description is not None else ""
                    ),
                })
        for key, child in value.items():
            if isinstance(child, (dict, list)):
                records.extend(modality_records(child, path + (compact_key(key),)))
    elif isinstance(value, list):
        scalar_list_context = (
            not path
            or any(
                marker in part
                for part in path
                for marker in ("modality", "content", "data", "items", "list")
            )
        )
        if scalar_list_context:
            for item in value:
                if isinstance(item, (str, int, float)) and not isinstance(item, bool):
                    code = canonical_code(item)
                    if code:
                        records.append({"code": code, "description": ""})
        for item in value:
            if isinstance(item, (dict, list)):
                records.extend(modality_records(item, path))
    return records


def modality_map(body, label):
    records = modality_records(body)
    assert records, f"{label} did not contain any modality codes"
    result = {}
    for record in records:
        code = record["code"]
        description = record["description"]
        if code in result:
            assert result[code] == description or not (
                result[code] and description
            ), f"{label} returned duplicate code {code!r} with conflicting descriptions"
            continue
        result[code] = description
    return result


def get_php_worklist_modalities(api):
    body = request_modalities(
        api,
        PHP_WORKLIST_MODALITIES_URL,
        "PHP worklist modality list",
    )
    return modality_map(body, "PHP worklist modality list")


def worklist_group_codes(body):
    content = body.get("content") if isinstance(body, dict) else None
    assert isinstance(content, list), (
        "PHP worklist modality response content must be a list"
    )
    groups = {
        canonical_code(item)
        for item in content
        if isinstance(item, (str, int)) and str(item).strip()
    }
    assert groups, "PHP worklist modality list contained no groups"
    return groups


def dicom_group_codes(body):
    groups = set()
    for item in _walk_dicts(body):
        group = next(
            (
                value for key, value in item.items()
                if compact_key(key) == "modalitygroup"
            ),
            None,
        )
        if isinstance(group, (str, int)) and str(group).strip():
            groups.add(canonical_code(group))
    assert groups, "DICOM modality list contained no modality groups"
    return groups


def _walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def get_php_dicom_modalities(api):
    body = request_modalities(
        api,
        PHP_DICOM_MODALITIES_URL,
        "PHP DICOM modality list",
        params={"type": "all"},
    )
    return modality_map(body, "PHP DICOM modality list")


def get_csharp_dicom_modalities(api):
    body = request_modalities(
        api,
        CSHARP_DICOM_MODALITIES_URL,
        "C# DICOM modality list",
    )
    return modality_map(body, "C# DICOM modality list")


def compare_descriptions(php, csharp):
    common_codes = php.keys() & csharp.keys()
    return {
        code: (php[code], csharp[code])
        for code in common_codes
        if php[code] and csharp[code]
    }


def test_MOD_001_retrieve_php_worklist_modality_list(
    modality_api, record_property,
):
    modalities = get_php_worklist_modalities(modality_api)
    record_property("modality_count", len(modalities))
    record_property("expected_result", "PHP worklist modalities returned")


def test_MOD_002_retrieve_php_dicom_modality_list(
    modality_api, record_property,
):
    modalities = get_php_dicom_modalities(modality_api)
    record_property("modality_count", len(modalities))
    record_property("expected_result", "PHP DICOM modalities returned")


def test_MOD_003_retrieve_csharp_dicom_modality_list(
    modality_api, record_property,
):
    modalities = get_csharp_dicom_modalities(modality_api)
    record_property("modality_count", len(modalities))
    record_property("expected_result", "C# DICOM modalities returned")


def test_MOD_004_compare_php_and_csharp_modality_codes(
    modality_api, record_property,
):
    php = get_php_dicom_modalities(modality_api)
    csharp = get_csharp_dicom_modalities(modality_api)
    assert_expected_response(php.keys(), csharp.keys(), label=lambda: ("PHP and C# DICOM modality codes differ: "
        f"PHP-only={sorted(php.keys() - csharp.keys())}, "
        f"C#-only={sorted(csharp.keys() - php.keys())}"))
    record_property("modality_count", len(php))
    record_property("expected_result", "PHP and C# DICOM codes match")


def test_MOD_005_compare_modality_descriptions(modality_api, record_property):
    php = get_php_dicom_modalities(modality_api)
    csharp = get_csharp_dicom_modalities(modality_api)
    descriptions = compare_descriptions(php, csharp)
    assert descriptions, "No shared DICOM modality codes have descriptions to compare"
    mismatches = {
        code: values
        for code, values in descriptions.items()
        if canonical_description(values[0]) != canonical_description(values[1])
    }
    assert not mismatches, (
        f"PHP and C# modality descriptions differ: {mismatches}"
    )
    record_property("descriptions_compared", len(descriptions))
    record_property("expected_result", "Matching modality descriptions are equivalent")


def test_MOD_006_verify_nonempty_modality_lists(modality_api, record_property):
    php = get_php_dicom_modalities(modality_api)
    csharp = get_csharp_dicom_modalities(modality_api)
    assert php and csharp, "Both DICOM endpoints must return configured modalities"
    record_property("php_modality_count", len(php))
    record_property("csharp_modality_count", len(csharp))
    record_property("expected_result", "Both DICOM modality lists are nonempty")


def test_MOD_007_check_duplicate_modality_codes(modality_api, record_property):
    bodies = (
        (
            "PHP DICOM modality list",
            request_modalities(
                modality_api,
                PHP_DICOM_MODALITIES_URL,
                "PHP DICOM modality list",
                params={"type": "all"},
            ),
        ),
        (
            "C# DICOM modality list",
            request_modalities(
                modality_api,
                CSHARP_DICOM_MODALITIES_URL,
                "C# DICOM modality list",
            ),
        ),
    )
    counts = {}
    for label, body in bodies:
        records = modality_records(body)
        codes = [record["code"] for record in records]
        duplicates = sorted({code for code in codes if codes.count(code) > 1})
        assert not duplicates, f"{label} returned duplicate modality codes: {duplicates}"
        counts[label] = len(codes)
    record_property("modality_counts", str(counts))
    record_property("expected_result", "No duplicate DICOM modality codes")


def test_MOD_008_compare_worklist_and_assignment_modalities(
    modality_api, record_property,
):
    worklist_body = request_modalities(
        modality_api,
        PHP_WORKLIST_MODALITIES_URL,
        "PHP worklist modality list",
    )
    assignment_body = request_modalities(
        modality_api,
        PHP_DICOM_MODALITIES_URL,
        "PHP DICOM modality list",
        params={"type": "all"},
    )
    worklist_groups = worklist_group_codes(worklist_body)
    assignment_groups = dicom_group_codes(assignment_body)
    assert_expected_response(worklist_groups, assignment_groups, label=lambda: ("PHP worklist modality groups and DICOM assignment groups differ: "
        f"worklist-only={sorted(worklist_groups - assignment_groups)}, "
        f"assignment-only={sorted(assignment_groups - worklist_groups)}"))
    record_property("worklist_group_count", len(worklist_groups))
    record_property("assignment_group_count", len(assignment_groups))
    record_property(
        "expected_result",
        "Worklist options align with DICOM modality groups",
    )


def test_MOD_009_verify_repeated_refresh(modality_api, record_property):
    first_php = get_php_dicom_modalities(modality_api)
    first_csharp = get_csharp_dicom_modalities(modality_api)
    second_php = get_php_dicom_modalities(modality_api)
    second_csharp = get_csharp_dicom_modalities(modality_api)
    assert_expected_response(first_php, second_php, label=lambda: ("PHP DICOM modalities changed between refreshes"))
    assert_expected_response(first_csharp, second_csharp, label=lambda: ("C# DICOM modalities changed between refreshes"))
    record_property("modality_count", len(first_php))
    record_property("expected_result", "Repeated modality refreshes are consistent")


def test_MOD_010_missing_authentication(playwright, record_property):
    anonymous_api = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    endpoints = (
        ("PHP worklist modality list", PHP_WORKLIST_MODALITIES_URL, None),
        ("PHP DICOM modality list", PHP_DICOM_MODALITIES_URL, {"type": "all"}),
        ("C# DICOM modality list", CSHARP_DICOM_MODALITIES_URL, None),
    )
    observed = {}
    try:
        for label, endpoint, params in endpoints:
            response = checked_api_call(anonymous_api.get,
                endpoint, allow_business_errors=True,
                params=params,
                max_redirects=0,
            )
            body = None
            if "json" in response.headers.get("content-type", "").lower():
                try:
                    body = response.json()
                except ValueError:
                    body = None
            message = json.dumps(body, default=str) if body is not None else response.text()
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
    record_property("expected_result", "All modality endpoints deny unauthenticated requests")


def test_MOD_011_invalid_authentication_token(playwright, record_property):
    invalid_api = playwright.request.new_context(
        extra_http_headers={
            "Accept": "application/json",
            "Authorization": "Bearer invalid-modality-test-token",
        },
        timeout=TIMEOUT,
    )
    endpoints = (
        ("PHP worklist modality list", PHP_WORKLIST_MODALITIES_URL, None),
        ("PHP DICOM modality list", PHP_DICOM_MODALITIES_URL, {"type": "all"}),
        ("C# DICOM modality list", CSHARP_DICOM_MODALITIES_URL, None),
    )
    observed = {}
    try:
        for label, endpoint, params in endpoints:
            response = checked_api_call(invalid_api.get,
                endpoint, allow_business_errors=True,
                params=params,
                max_redirects=0,
            )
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
            rejected = api_error(response, body) or bool(re.search(
                r"unauthori[sz]ed|authentication required|access denied|"
                r"forbidden|invalid token|token required|not authenticated",
                message,
                re.IGNORECASE,
            ))
            assert rejected, (
                f"Invalid token was not rejected by {label} "
                f"(HTTP {response.status})"
            )
            observed[label] = response.status
    finally:
        invalid_api.dispose()
    record_property("invalid_token_statuses", str(observed))
    record_property("expected_result", "All modality endpoints reject invalid tokens")


def test_MOD_012_invalid_php_type_parameter(modality_api, record_property):
    status, behavior, result = request_optional_type_behavior(
        modality_api,
        {"type": "invalid"},
        "PHP DICOM list with invalid type",
    )
    if behavior == "default/list response":
        all_modalities = get_php_dicom_modalities(modality_api)
        assert_expected_response(result, all_modalities, label=lambda: ("Invalid PHP type parameter returned a modality list different "
            "from the documented all/default list"))
    record_property("actual_status_code", status)
    record_property("type_parameter_behavior", behavior)
    record_property("expected_result", "Invalid type uses default list or explicit validation")


def test_MOD_013_missing_php_type_parameter(modality_api, record_property):
    status, behavior, result = request_optional_type_behavior(
        modality_api,
        None,
        "PHP DICOM list without type",
    )
    if behavior == "default/list response":
        assert result, "PHP DICOM endpoint returned no modalities without type"
    record_property("actual_status_code", status)
    record_property("type_parameter_behavior", behavior)
    record_property("expected_result", "Missing type uses a modality default or explicit validation")
