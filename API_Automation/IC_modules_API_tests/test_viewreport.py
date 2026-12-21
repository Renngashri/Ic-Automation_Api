"""RPT_001–RPT_011: compare report data from PHP and C# APIs.

Run with:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_viewreport.py -v -s
"""

import json
import re
import unicodedata

import pytest

pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from input_data import (
    BEARER_TOKEN,
    CONFIG,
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
                              allow_scalar_json=False):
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
        assert isinstance(body, (dict, list)) or (
            allow_scalar_json and isinstance(body, str) and body.strip()
        ), (
            'Response pattern: expected a JSON object/array'
        )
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
                     allow_scalar_json=False, **kwargs):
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
                              allow_empty=allow_empty, allow_scalar_json=allow_scalar_json)
    return response




PHP_REPORT_URL = MARKETPLACE_API_URL + "/report/get_report_data/{case_number}"
CSHARP_REPORT_URL = WORKSPACE_API_URL + "/report/get_report_data/{case_number}"
CASE_NUMBER = get_setting(
    "REPORT_CASE_NUMBER", CONFIG.get("REPORT_CASE_NUMBER", "2044622")
).strip()
COMPLETED_CASE_NUMBER = get_setting(
    "REPORT_COMPLETED_CASE_NUMBER",
    CONFIG.get("REPORT_COMPLETED_CASE_NUMBER", "2044622"),
).strip()
NONEXISTENT_CASE_NUMBER = get_setting(
    "REPORT_NONEXISTENT_CASE_NUMBER", "2147483647"
).strip()

REPORT_ID_FIELDS = {
    "reportid",
    "reportidentifier",
    "reportkey",
    "reportuuid",
    "casenumber",
    "studyid",
}
REPORT_STATUS_FIELDS = {
    "reportstatus",
    "status",
    "statusname",
    "type",
}
REPORT_CONTENT_FIELDS = {
    "body",
    "bodytext",
    "conclusion",
    "content",
    "findings",
    "impression",
    "reportbody",
    "reportcontent",
    "reportdata",
    "reporttext",
    "text",
}
ENVELOPE_FIELDS = {
    "success",
    "error",
    "message",
    "msg",
    "sysmsg",
    "statuscode",
    "traceid",
    "correlationid",
}
VOLATILE_FIELDS = {
    "createdat",
    "createddate",
    "modifiedat",
    "modifieddate",
    "updatedat",
    "updateddate",
}


@pytest.fixture(scope="module")
def report_api(playwright):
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


def fetch_report(api, backend):
    return fetch_report_for_case(api, backend, CASE_NUMBER)


def fetch_report_for_case(api, backend, case_number):
    endpoint = PHP_REPORT_URL if backend == "php" else CSHARP_REPORT_URL
    response = checked_api_call(api.get,
        endpoint.format(case_number=case_number),
        max_redirects=0,
    )
    label = f"{backend.upper()} report for case {case_number}"
    assert response.status == 200, (
        f"{label} returned HTTP {response.status}"
    )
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


def response_json_or_none(response):
    if "json" not in response.headers.get("content-type", "").lower():
        return None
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


def response_has_api_error(body):
    if isinstance(body, list):
        return any(response_has_api_error(item) for item in body)
    if not isinstance(body, dict):
        return False
    for envelope in (body, body.get("response")):
        if not isinstance(envelope, dict):
            continue
        error = envelope.get("error")
        if error not in (None, False, 0, "0", ""):
            return True
        if envelope.get("success") in (False, 0, "0", "false"):
            return True
        if str(envelope.get("status", "")).casefold() in {
            "error", "failed", "failure",
        }:
            return True
    return False


def fetch_negative_case(api, backend, case_number, *, allow_scalar_json=False):
    endpoint = PHP_REPORT_URL if backend == "php" else CSHARP_REPORT_URL
    response = checked_api_call(api.get,
        endpoint.format(case_number=case_number), allow_empty=True, allow_business_errors=True,
        allow_scalar_json=allow_scalar_json,
        max_redirects=0,
    )
    return response, response_json_or_none(response)


def assert_not_found_or_empty(response, body, label):
    assert response.status < 500, (
        f"{label} returned server error HTTP {response.status}"
    )
    if response.status >= 400:
        return
    assert body is not None, (
        f"{label} returned HTTP {response.status} with a non-JSON response"
    )
    if response_has_api_error(body):
        return
    assert not report_records_if_present(body), (
        f"{label} returned report data instead of a not-found or empty response"
    )
    assert response_is_empty(body), (
        f"{label} returned a nonempty response without an explicit error"
    )


def report_records_if_present(body):
    return [
        record for record in walk_dicts(body)
        if any(compact_key(key) == "reportheader" for key in record)
        and any(compact_key(key) == "reportcontent" for key in record)
    ]


def response_is_empty(body):
    if body is None:
        return True
    if isinstance(body, (dict, list)):
        if isinstance(body, dict):
            for key, value in body.items():
                if compact_key(key) in {"content", "data", "result", "results"}:
                    if value not in (None, "", [], {}):
                        return False
            return True
        return not body
    return not str(body).strip()


def case_numbers_in_reports(body):
    case_numbers = []
    for record in report_records_if_present(body):
        header = next(
            (
                value for key, value in record.items()
                if compact_key(key) == "reportheader" and isinstance(value, dict)
            ),
            {},
        )
        for key, value in header.items():
            if compact_key(key) == "casenumber" and value is not None:
                case_numbers.append(str(value).strip())
    return case_numbers


def auth_rejected(status, body):
    if status in (401, 403):
        return True
    if response_has_api_error(body):
        return True
    messages = " ".join(
        str(value)
        for record in walk_dicts(body)
        for key, value in record.items()
        if compact_key(key) in {"message", "msg", "error", "detail"}
    )
    return bool(re.search(
        r"\b(unauthori[sz]ed|authentication|required|access denied|"
        r"forbidden|invalid token|token required|not authenticated)\b",
        messages,
        re.IGNORECASE,
    ))


def request_missing_auth(playwright, backend, case_number):
    api = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    try:
        endpoint = PHP_REPORT_URL if backend == "php" else CSHARP_REPORT_URL
        response = checked_api_call(api.get,
            endpoint.format(case_number=case_number), allow_business_errors=True,
            max_redirects=0,
        )
        body = response_json_or_none(response)
        return response.status, body
    finally:
        api.dispose()


def request_report_without_case(api, backend):
    endpoint = PHP_REPORT_URL if backend == "php" else CSHARP_REPORT_URL
    response = checked_api_call(api.get,endpoint.format(case_number=""), allow_empty=True, allow_business_errors=True, max_redirects=5)
    return response, response_json_or_none(response)


def walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def scalar_text(value):
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        text = str(value).strip()
        return text or None
    return None


def report_records(body):
    records = [
        record for record in walk_dicts(body)
        if any(compact_key(key) == "reportheader" for key in record)
        and any(compact_key(key) == "reportcontent" for key in record)
    ]
    assert records, "Report response did not contain a report header and content"
    return records


def report_header(record):
    return next(
        value for key, value in record.items()
        if compact_key(key) == "reportheader" and isinstance(value, dict)
    )


def report_content_value(record):
    return next(
        value for key, value in record.items()
        if compact_key(key) == "reportcontent"
    )


def report_identifiers(body):
    identifiers = []
    for record in report_records(body):
        header = report_header(record)
        mapped = {
            compact_key(key): scalar_text(value)
            for key, value in header.items()
            if compact_key(key) in REPORT_ID_FIELDS and scalar_text(value) is not None
        }
        assert mapped, "Report header did not expose a report identifier"
        identifiers.append(mapped)
    return identifiers


def report_statuses(body):
    statuses = []
    for record in report_records(body):
        header = report_header(record)
        normalized = {compact_key(key): value for key, value in header.items()}
        status = next(
            (
                scalar_text(normalized[field])
                for field in ("reportstatus", "status", "statusname", "type")
                if field in normalized and scalar_text(normalized[field]) is not None
            ),
            None,
        )
        assert status is not None, (
            "Report header did not expose report status or its mapped type"
        )
        statuses.append(status)
    return statuses


def report_content(body):
    values = [report_content_value(record) for record in report_records(body)]
    assert all(value not in (None, "", [], {}) for value in values), (
        "Report response contained empty report content"
    )
    return canonicalize(values)


def differing_paths(left, right, path="report_content"):
    if type(left) is not type(right):
        return [path]
    if isinstance(left, dict):
        differences = []
        for key in left.keys() | right.keys():
            if key not in left or key not in right:
                differences.append(f"{path}.{key}")
            else:
                differences.extend(
                    differing_paths(left[key], right[key], f"{path}.{key}")
                )
        return differences
    if isinstance(left, list):
        if len(left) != len(right):
            return [f"{path}.length"]
        differences = []
        for index, (left_item, right_item) in enumerate(zip(left, right)):
            differences.extend(
                differing_paths(left_item, right_item, f"{path}[{index}]")
            )
        return differences
    return [] if left == right else [path]


def canonicalize(value):
    if isinstance(value, dict):
        normalized = {}
        for key, child in value.items():
            compact = compact_key(key)
            if compact in ENVELOPE_FIELDS or compact in VOLATILE_FIELDS:
                continue
            if compact in REPORT_ID_FIELDS or compact in REPORT_STATUS_FIELDS:
                continue
            normalized[compact] = canonicalize(child)
        return normalized
    if isinstance(value, list):
        return [canonicalize(item) for item in value]
    if isinstance(value, str):
        text = unicodedata.normalize("NFKC", value).replace("~", " ")
        return re.findall(r"\w+|[^\w\s]", text, flags=re.UNICODE)
    return value


def response_pair(report_api):
    if not CASE_NUMBER.isdecimal() or int(CASE_NUMBER) <= 0:
        pytest.skip("No eligible case with report data was configured")
    return {
        "php": fetch_report(report_api, "php"),
        "csharp": fetch_report(report_api, "csharp"),
    }


def test_RPT_001_retrieve_report_for_valid_case(report_api, record_property):
    responses = response_pair(report_api)
    for backend, body in responses.items():
        assert report_records(body), (
            f"{backend.upper()} report response has no report content"
        )
        assert report_content(body), f"{backend.upper()} report content is empty"
    record_property("case_number", CASE_NUMBER)
    record_property("expected_result", "Both APIs returned report data")


def test_RPT_002_compare_report_content(report_api, record_property):
    responses = response_pair(report_api)
    php_content = report_content(responses["php"])
    csharp_content = report_content(responses["csharp"])
    assert_response_pattern(csharp_content, php_content)
    differences = differing_paths(php_content, csharp_content)
    assert not differences, (
        "PHP and C# report content differs at fields: "
        + ", ".join(differences[:30])
    )
    record_property("case_number", CASE_NUMBER)
    record_property("expected_result", "Normalized report content matches")


def test_RPT_003_compare_report_identifiers(report_api, record_property):
    responses = response_pair(report_api)
    php_ids = report_identifiers(responses["php"])
    csharp_ids = report_identifiers(responses["csharp"])
    assert php_ids and csharp_ids, "Both APIs must return report identifiers"
    assert_expected_response(php_ids, csharp_ids, label=lambda: (f"Report identifiers differ: PHP={php_ids}, C#={csharp_ids}"))
    record_property("report_ids", json.dumps(php_ids, sort_keys=True))
    record_property("expected_result", "Mapped report identifiers match")


def test_RPT_004_compare_report_status(report_api, record_property):
    responses = response_pair(report_api)
    php_statuses = report_statuses(responses["php"])
    csharp_statuses = report_statuses(responses["csharp"])
    assert php_statuses and csharp_statuses, "Both APIs must return report status"
    php_normalized = sorted(status.casefold() for status in php_statuses)
    csharp_normalized = sorted(status.casefold() for status in csharp_statuses)
    assert_expected_response(php_normalized, csharp_normalized, label=lambda: (f"Report statuses differ: PHP={php_statuses}, C#={csharp_statuses}"))
    record_property("report_status", ",".join(php_statuses))
    record_property("expected_result", "Mapped report statuses match")


def test_RPT_005_compare_response_structure(report_api, record_property):
    responses = response_pair(report_api)
    structures = {}
    for backend, body in responses.items():
        records = report_records(body)
        structures[backend] = []
        for record in records:
            header = report_header(record)
            content = report_content_value(record)
            normalized_header = {
                compact_key(key): value for key, value in header.items()
            }
            identifiers = {
                field: normalized_header[field]
                for field in REPORT_ID_FIELDS
                if field in normalized_header
            }
            status = next(
                (
                    normalized_header[field]
                    for field in ("reportstatus", "status", "statusname", "type")
                    if field in normalized_header
                ),
                None,
            )
            assert identifiers, (
                f"{backend.upper()} report header has no identifier"
            )
            assert all(value is not None for value in identifiers.values()), (
                f"{backend.upper()} report header has a null identifier"
            )
            assert all(
                isinstance(value, (str, int, float)) and not isinstance(value, bool)
                for value in identifiers.values()
            ), f"{backend.upper()} report identifier has an unsupported type"
            assert status is not None, (
                f"{backend.upper()} report header has no status/type field"
            )
            assert isinstance(status, (str, int, float)) and not isinstance(
                status, bool
            ), f"{backend.upper()} report status has an unsupported type"
            assert content is not None, (
                f"{backend.upper()} report content is null"
            )
            assert isinstance(content, (str, list, dict)), (
                f"{backend.upper()} report content has unsupported type "
                f"{type(content).__name__}"
            )
            structures[backend].append({
                "identifiers": identifiers,
                "status": status,
                "content_type": type(content).__name__,
            })

    assert_expected_response(structures["php"], structures["csharp"], label=lambda: ("PHP and C# report field presence, types or null handling differ"))
    record_property("case_number", CASE_NUMBER)
    record_property(
        "expected_result",
        "Both APIs expose report IDs, statuses and content with supported types",
    )


def test_RPT_006_retrieve_completed_case_report(report_api, record_property):
    if not COMPLETED_CASE_NUMBER.isdecimal() or int(COMPLETED_CASE_NUMBER) <= 0:
        pytest.skip("No eligible Completed case with report data was configured")
    for backend in ("php", "csharp"):
        body = fetch_report_for_case(
            report_api, backend, COMPLETED_CASE_NUMBER
        )
        records = report_records(body)
        assert report_content(body), (
            f"{backend.upper()} returned no report content for completed case "
            f"{COMPLETED_CASE_NUMBER}"
        )
        returned_case_numbers = case_numbers_in_reports(body)
        assert returned_case_numbers, (
            f"{backend.upper()} report header has no case number"
        )
        assert_expected_response(set(returned_case_numbers), {COMPLETED_CASE_NUMBER}, label=lambda: (f"{backend.upper()} returned report data for unexpected case(s): "
            f"{returned_case_numbers}"))
        assert report_statuses(body), (
            f"{backend.upper()} completed report has no status/type"
        )
    record_property("case_number", COMPLETED_CASE_NUMBER)
    record_property(
        "expected_result",
        "Both APIs returned a completed report for the requested case",
    )


def test_RPT_007_nonexistent_case_number(report_api, record_property):
    assert NONEXISTENT_CASE_NUMBER.isdigit(), (
        "REPORT_NONEXISTENT_CASE_NUMBER must be numeric"
    )
    results = {}
    for backend in ("php", "csharp"):
        response, body = fetch_negative_case(
            report_api, backend, NONEXISTENT_CASE_NUMBER
        )
        assert_not_found_or_empty(
            response,
            body,
            f"{backend.upper()} nonexistent-case report",
        )
        returned_case_numbers = case_numbers_in_reports(body)
        assert not returned_case_numbers, (
            f"{backend.upper()} returned unrelated report data for "
            f"case {NONEXISTENT_CASE_NUMBER}: {returned_case_numbers}"
        )
        results[backend] = response.status
    record_property("http_statuses", json.dumps(results, sort_keys=True))
    record_property(
        "expected_result",
        "Both APIs returned not-found or an empty result without unrelated data",
    )


def test_RPT_008_missing_case_number(report_api, record_property):
    backend = "csharp"
    response, body = request_report_without_case(report_api, backend)
    assert_not_found_or_empty(
        response,
        body,
        f"{backend.upper()} missing-case-number report",
    )
    assert not case_numbers_in_reports(body), (
        f"{backend.upper()} returned report data when case number was omitted"
    )
    results = {backend: response.status}
    record_property("http_statuses", json.dumps(results, sort_keys=True))
    record_property(
        "expected_result",
        "C# API rejected or returned an empty result for a missing case number",
    )


def test_RPT_009_non_numeric_case_number(report_api, record_property):
    backend = "csharp"
    response, body = fetch_negative_case(
        report_api, backend, "abc", allow_scalar_json=True
    )
    assert_not_found_or_empty(
        response,
        body,
        f"{backend.upper()} nonnumeric-case-number report",
    )
    assert not case_numbers_in_reports(body), (
        f"{backend.upper()} returned unrelated report data for nonnumeric input"
    )
    results = {backend: response.status}
    record_property("http_statuses", json.dumps(results, sort_keys=True))
    record_property(
        "expected_result",
        "C# API rejected or returned an empty result for nonnumeric case number",
    )


def test_RPT_010_missing_authentication(playwright, record_property):
    statuses = {}
    for backend in ("php", "csharp"):
        status, body = request_missing_auth(
            playwright, backend, CASE_NUMBER
        )
        assert auth_rejected(status, body), (
            f"Unauthenticated {backend.upper()} report request was not denied "
            f"(HTTP {status})"
        )
        statuses[backend] = status
    record_property("http_statuses", json.dumps(statuses, sort_keys=True))
    record_property(
        "expected_result",
        "Both report APIs denied unauthenticated access",
    )


def test_RPT_011_invalid_authentication_token(playwright, record_property):
    statuses = {}
    for backend in ("php", "csharp"):
        api = playwright.request.new_context(
            extra_http_headers={
                "Accept": "application/json",
                "Authorization": "Bearer invalid-test-token",
            },
            timeout=TIMEOUT,
        )
        try:
            endpoint = PHP_REPORT_URL if backend == "php" else CSHARP_REPORT_URL
            response = checked_api_call(api.get,
                endpoint.format(case_number=CASE_NUMBER), allow_business_errors=True,
                max_redirects=0,
            )
            status = response.status
            body = response_json_or_none(response)
        finally:
            api.dispose()
        assert auth_rejected(status, body), (
            f"Invalid-token {backend.upper()} report request was not denied "
            f"(HTTP {status})"
        )
        statuses[backend] = status
    record_property("http_statuses", json.dumps(statuses, sort_keys=True))
    record_property(
        "expected_result",
        "Both report APIs rejected the invalid authentication token",
    )
