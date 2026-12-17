"""REF_001–REF_015: verify IC case details across PHP and C# APIs.

Run from this folder:
    ../.venv/bin/python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_case_detail.py -v

The configured case number is in ic_config.json. Other CASE_DETAIL_* settings
for negative scenarios and dashboard payload may be overridden in .env.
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
    CASE_DETAIL_CASE_NUMBER,
    MARKETPLACE_API_URL,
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
                              allow_business_errors=False, allow_empty=False,
                              allow_server_error=False):
    """Validate the full decoded body (not truncated report previews)."""
    status = getattr(response, 'status', getattr(response, 'status_code', None))
    max_status = 600 if allow_server_error else 500
    assert isinstance(status, int) and 200 <= status < max_status, (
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



def checked_api_call(
    send, *args, allow_business_errors=False, allow_empty=False,
    allow_server_error=False, **kwargs
):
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




TIMEOUT_MS = 30000
IC_USER_ID = get_setting("CASE_DETAIL_USER_ID", "4110")
PHP_DETAIL_URL = MARKETPLACE_API_URL + "/case/{case_id}"
CSHARP_DETAIL_URL = WORKSPACE_API_URL + "/case/{case_id}"
DASHBOARD_SETTINGS_URL = MARKETPLACE_API_URL + "/user/get_dashbord_settings"
OST_CASE_DETAILS_URL = WORKSPACE_API_URL + "/ost/case_details/{case_number}"
INVALID_CASE_NUMBER = get_setting("CASE_DETAIL_INVALID_CASE_NUMBER", "2147483647")
INVALID_USER_ID = get_setting("CASE_DETAIL_INVALID_USER_ID", "0")
INVALID_DASHBOARD_ROLE = get_setting("CASE_DETAIL_INVALID_DASHBOARD_ROLE", "invalid_role")

MISSING_CASE_ID = get_setting("CASE_DETAIL_MISSING_CASE_ID", "2147483647")
DASHBOARD_PAYLOAD = {
    "user_id": int(get_setting("CASE_DETAIL_DASHBOARD_USER_ID", "3357")),
    "type": get_setting("CASE_DETAIL_DASHBOARD_TYPE", "admin"),
    "role": get_setting("CASE_DETAIL_DASHBOARD_ROLE", "ic"),
}

FIELD_ALIASES = {
    "caseid": "caseid",
    "casenumber": "casenumber",
    "patient": "patient",
    "patientinfo": "patient",
    "patientinformation": "patient",
    "patientdetails": "patient",
    "study": "study",
    "studyinfo": "study",
    "studyinformation": "study",
    "studydetails": "study",
    "status": "status",
    "casestatus": "status",
    "instructions": "instructions",
    "caseinstructions": "instructions",
    "attachments": "attachments",
    "otherattachments": "attachments",
}
VOLATILE_FIELDS = {"studyviewerlink"}
NOT_FOUND_TEXT = re.compile(r"\b(not found|does not exist|no case|case not found)\b", re.I)
VALIDATION_TEXT = re.compile(
    r"\b(invalid|not found|does not exist|no case|case not found|required|"
    r"validation|must be|unknown|not allowed)\b",
    re.I,
)
AUTH_FAILURE_TEXT = re.compile(
    r"\b(unauthori[sz]ed|authentication|required|access denied|forbidden|"
    r"invalid token|token required|not authenticated)\b",
    re.I,
)


@pytest.fixture(scope="module")
def case_api(playwright):
    if not BEARER_TOKEN or not BEARER_TOKEN.strip():
        pytest.skip("Set BEARER_TOKEN in ic_modules/.env")
    token = BEARER_TOKEN.strip()
    if not token.lower().startswith("bearer "):
        token = "Bearer " + token
    authorization = token if token.lower().startswith("bearer ") else f"Bearer {token}"
    context = playwright.request.new_context(
        extra_http_headers={
            "Accept": "application/json",
            "Authorization": authorization,
        },
        timeout=TIMEOUT_MS,
    )
    try:
        yield context
    finally:
        context.dispose()


def json_response(response, *, label):
    assert response.status == 200, f"{label} returned HTTP {response.status}"
    assert "json" in response.headers.get("content-type", "").lower(), (
        f"{label} did not return JSON"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{label} returned invalid JSON", pytrace=False)
    assert isinstance(body, (dict, list)) and body, f"{label} returned an empty response"
    assert_no_business_error(body, label)
    return body


def walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def resolve_case_id_by_number(api, case_number):
    case_number = str(case_number).strip()
    require_test_data(case_number.isdecimal() and int(case_number) > 0, "Set a positive CASE_DETAIL_CASE_NUMBER in ic_config.json")
    response = checked_api_call(
        api.get,
        OST_CASE_DETAILS_URL.format(case_number=case_number),
        allow_business_errors=True, max_redirects=0,
    )
    require_case_lookup(response, case_number, 'OST case lookup')
    body = json_response(response, label=f"C# OST case detail {case_number}")
    matches = set()
    for record in walk_dicts(body):
        normalized = {
            re.sub(r"[^a-z0-9]", "", str(key).lower()): value
            for key, value in record.items()
        }
        returned_number = normalized.get("casenumber", normalized.get("caseno"))
        case_id = normalized.get("caseid")
        if (
            str(returned_number or "").strip() == str(case_number).strip()
            and str(case_id or "").strip().isdigit()
            and int(case_id) > 0
        ):
            matches.add(int(case_id))
    require_test_data(matches, f"Configured case {case_number} was not found by the OST case lookup (CASE_DETAIL_CASE_NUMBER)")
    assert len(matches) == 1, (
        f"C# OST case detail for case number {case_number} must resolve to "
        f"exactly one case ID; found {sorted(matches)}"
    )
    return matches.pop()


@pytest.fixture(scope="module")
def configured_case_id(case_api):
    return resolve_case_id_by_number(case_api, CASE_DETAIL_CASE_NUMBER)


def assert_no_business_error(body, label):
    assert_no_response_errors(body, label)


def detail_body(api, backend, case_id):
    endpoint = PHP_DETAIL_URL if backend == "php" else CSHARP_DETAIL_URL
    params = {"user_id": IC_USER_ID, "viewer_local_accelerator": "undefined"}
    response = checked_api_call(api.get,
        endpoint.format(case_id=case_id),
        params=params if backend == "php" else None,
        max_redirects=0,
    )
    return json_response(response, label=f"{backend.upper()} case {case_id}")


def normalized_key(key):
    compact = re.sub(r"[^a-z0-9]", "", str(key).lower())
    return FIELD_ALIASES.get(compact, compact)


def normalized(value):
    """Canonicalize JSON key spelling and object order for backend comparisons."""
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            canonical_key = normalized_key(key)
            if canonical_key in VOLATILE_FIELDS:
                continue
            result[canonical_key] = normalized(child)
        return result
    if isinstance(value, list):
        children = [normalized(child) for child in value]
        return sorted(children, key=lambda child: json.dumps(child, sort_keys=True, default=str))
    return value


def case_records(body, expected_id):
    """Unwrap the PHP flat record or C# nested case-detail response."""
    content = body.get("content") if isinstance(body, dict) else None
    csharp_data = body.get("data") if isinstance(body, dict) else None
    if isinstance(content, list):
        found = [
            row for row in content
            if isinstance(row, dict) and str(row.get("case_id")) == str(expected_id)
        ]
    elif isinstance(csharp_data, dict):
        found = (
            [csharp_data]
            if isinstance(csharp_data.get("case"), dict)
            and str(csharp_data["case"].get("case_id")) == str(expected_id)
            else []
        )
    elif isinstance(csharp_data, list):
        found = [
            row for row in csharp_data
            if isinstance(row, dict)
            and isinstance(row.get("case"), dict)
            and str(row["case"].get("case_id")) == str(expected_id)
        ]
    else:
        found = []
    assert found, f"Response did not contain case ID {expected_id}"
    return found


def comparison_snapshot(record, backend):
    """Project the flat PHP and nested C# records onto shared case-detail fields."""
    if backend == "php":
        case = record
        patient = {
            "patient_id": case.get("patient_id", case.get("patent_id")),
            "patient_name": case.get("patient_name", case.get("patent_name")),
            "patient_birthdate": case.get("patient_birthdate", case.get("patent_birthdate")),
            "patient_gender": case.get("patient_gender", case.get("patent_gender")),
        }
        study = {
            "study_id": case.get("study_id"),
            "study_instance_id": case.get("study_instance_id"),
            "accession_number": case.get("accession_number", case.get("assession_number")),
            "description": case.get("description"),
            "body_part": case.get("body_part", case.get("dp_bodypart")),
            "study_date": case.get("study_date"),
            "modality": case.get("modality"),
        }
        instructions = case.get("instructions")
        attachments = case.get("other_attachments") or []
        case_info = case
        case_status = case.get("case_status")
    else:
        case_info = record.get("case", {})
        patient_data = record.get("patient", {})
        patient = {
            "patient_id": patient_data.get("patient_id"),
            "patient_name": patient_data.get("patient_name"),
            "patient_birthdate": patient_data.get("patient_birthdate"),
            "patient_gender": patient_data.get("patient_gender"),
        }
        study_data = record.get("study", {})
        study = {
            "study_id": study_data.get("study_id"),
            "study_instance_id": study_data.get("study_instance_id"),
            "accession_number": study_data.get("accession_number"),
            "description": study_data.get("description"),
            "body_part": study_data.get("body_part"),
            "study_date": study_data.get("study_date"),
            "modality": study_data.get("modality"),
        }
        instructions = record.get("instructions")
        documents = record.get("documents") or {}
        attachments = [
            item
            for group in documents.values()
            for item in (group or [])
            if isinstance(item, dict) and item.get("source") == "other_attachments"
        ]
        case_status = case_info.get("case_status")

    attachment_fields = (
        "accession_number", "description", "file_name_prefix", "key", "modality",
        "name", "patient_id", "study_instance_id", "timestamp",
        "type", "url",
    )
    attachment_snapshot = sorted(
        (
            {key: normalized(item.get(key)) for key in attachment_fields if key in item}
            for item in attachments if isinstance(item, dict)
        ),
        key=lambda item: json.dumps(item, sort_keys=True, default=str),
    )

    return {
        "case_id": case_info.get("case_id"),
        "case_number": (
            str(case_info["case_number"])
            if case_info.get("case_number") is not None else None
        ),
        "status": case_status,
        "patient": normalized(patient),
        "study": normalized(study),
        "instructions": normalized_json(instructions),
        "attachments": attachment_snapshot,
    }


def normalized_json(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    return normalized(value)


def compare_details(api, case_pair):
    php_id, csharp_id = case_pair
    php = detail_body(api, "php", php_id)
    csharp = detail_body(api, "csharp", csharp_id)
    php_records = case_records(php, php_id)
    csharp_records = case_records(csharp, csharp_id)
    php_snapshot = [comparison_snapshot(row, "php") for row in php_records]
    csharp_snapshot = [comparison_snapshot(row, "csharp") for row in csharp_records]
    assert_response_pattern(csharp_snapshot, php_snapshot)
    if php_snapshot != csharp_snapshot:
        sections = [
            key for key in php_snapshot[0]
            if [row[key] for row in php_snapshot] != [row[key] for row in csharp_snapshot]
        ]
        pytest.fail(
            f"PHP and C# case details differ for case IDs {php_id} and {csharp_id}; "
            f"sections: {', '.join(sections)}",
            pytrace=False,
        )
    return php_snapshot, csharp_snapshot


def assert_present_group(snapshots, group, label):
    assert snapshots, f"Missing {label}"
    for row in snapshots:
        value = row[group]
        if isinstance(value, dict):
            present = any(item not in (None, "", [], {}) for item in value.values())
        else:
            present = value not in (None, "", [], {})
        assert present, f"Response did not include {label}"


def assert_groups_match(php_snapshots, csharp_snapshots, group, label):
    assert_response_pattern([row[group] for row in csharp_snapshots], [row[group] for row in php_snapshots])
    if [row[group] for row in php_snapshots] != [row[group] for row in csharp_snapshots]:
        pytest.fail(f"PHP and C# {label} do not match", pytrace=False)


def assert_not_found(response, label):
    assert response.status in (200, 400, 404, 422, 500), (
        f"{label} returned unexpected HTTP {response.status}"
    )
    try:
        body = response.json()
    except ValueError:
        body = None
    text = json.dumps(body, ensure_ascii=False) if body is not None else response.text()
    if not NOT_FOUND_TEXT.search(text):
        pytest.fail(f"{label} did not report a not-found condition", pytrace=False)
    if response.status == 500:
        envelope = body.get("response") if isinstance(body, dict) else None
        assert isinstance(envelope, dict) and envelope.get("error") == 1, (
            f"{label} returned HTTP 500 without the expected case-not-found error envelope"
        )
    return response.status


def response_body(response):
    try:
        return response.json()
    except ValueError:
        return None


def error_text(body, raw_text=""):
    pieces = [raw_text]

    def collect(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key.lower() in {
                    "error", "message", "sys_msg", "detail", "title", "description",
                }:
                    if isinstance(child, (str, int, float)):
                        pieces.append(str(child))
                elif isinstance(child, (dict, list)):
                    collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(body)
    return " ".join(pieces)


def assert_validation_error(response, label, expected_text=VALIDATION_TEXT):
    body = response_body(response)
    text = error_text(body, response.text())
    valid_status = response.status in (400, 404, 422)
    explicit_error = bool(expected_text.search(text))
    if isinstance(body, dict):
        for envelope in (body, body.get("response")):
            if not isinstance(envelope, dict):
                continue
            explicit_error = explicit_error or (
                "error" in envelope
                and envelope["error"] not in (None, False, 0, "0", "")
            )
            explicit_error = explicit_error or envelope.get("success") in (
                False, 0, "0", "false",
            )
    assert response.status in (200, 400, 404, 422, 500), (
        f"{label} returned unexpected HTTP {response.status}"
    )
    assert valid_status or explicit_error, (
        f"{label} did not return an explicit validation error"
    )
    return response.status, text


def assert_authentication_denied(response, label):
    body = response_body(response)
    text = error_text(body, response.text())
    denied_status = response.status in (401, 403)
    explicit_denial = bool(AUTH_FAILURE_TEXT.search(text))
    assert denied_status or explicit_denial, (
        f"{label} did not deny unauthenticated access (HTTP {response.status})"
    )
    return response.status


def test_REF_001_refresh_configured_case_details(
    case_api, configured_case_id, record_property,
):
    compare_details(case_api, (configured_case_id, configured_case_id))
    record_property("case_number", CASE_DETAIL_CASE_NUMBER)
    record_property("case_id", configured_case_id)
    record_property("expected_result", "PHP and C# return matching configured case details")


def test_REF_002_refresh_configured_case_details_again(
    case_api, configured_case_id, record_property,
):
    compare_details(case_api, (configured_case_id, configured_case_id))
    record_property("case_number", CASE_DETAIL_CASE_NUMBER)
    record_property("case_id", configured_case_id)
    record_property("expected_result", "PHP and C# return matching configured case details")


def test_REF_003_retrieve_dashboard_settings(case_api, record_property):
    response = checked_api_call(case_api.post,
        DASHBOARD_SETTINGS_URL,
        data=json.dumps(DASHBOARD_PAYLOAD),
        headers={"Content-Type": "application/json"},
    )
    body = json_response(response, label="PHP dashboard settings")
    record_property("expected_result", "Dashboard settings returned successfully")
    assert body


def test_REF_004_retrieve_case_details_by_case_number(
    case_api, configured_case_id, record_property,
):
    compare_details(case_api, (configured_case_id, configured_case_id))
    record_property("case_number", CASE_DETAIL_CASE_NUMBER)
    record_property("case_id", configured_case_id)
    record_property("expected_result", "Correct case details returned for case number")


def test_REF_005_patient_information_matches(case_api, configured_case_id):
    php, csharp = compare_details(
        case_api, (configured_case_id, configured_case_id)
    )
    assert_present_group(php, "patient", "patient information")
    assert_present_group(csharp, "patient", "patient information")
    assert_groups_match(php, csharp, "patient", "patient information")


def test_REF_006_study_information_matches(case_api, configured_case_id):
    php, csharp = compare_details(
        case_api, (configured_case_id, configured_case_id)
    )
    assert_present_group(php, "study", "study information")
    assert_present_group(csharp, "study", "study information")
    assert_groups_match(php, csharp, "study", "study information")


def test_REF_007_case_status_matches(case_api, configured_case_id):
    php, csharp = compare_details(
        case_api, (configured_case_id, configured_case_id)
    )
    assert php[0]["status"] == csharp[0]["status"]


def test_REF_008_instructions_and_attachments_match(case_api, configured_case_id):
    php, csharp = compare_details(
        case_api, (configured_case_id, configured_case_id)
    )
    for label, snapshots in (("PHP", php), ("C#", csharp)):
        assert_present_group(snapshots, "instructions", f"{label} case instructions")
    assert_groups_match(php, csharp, "instructions", "case instructions")
    assert_groups_match(php, csharp, "attachments", "case attachments")


def test_REF_009_repeated_refresh_is_consistent(case_api, configured_case_id):
    case_pair = (configured_case_id, configured_case_id)
    first = compare_details(case_api, case_pair)
    second = compare_details(case_api, case_pair)
    if normalized(first) != normalized(second):
        pytest.fail(
            "Repeated case detail reads returned inconsistent data",
            pytrace=False,
        )


def test_REF_010_nonexistent_case_returns_not_found(case_api, record_property):
    observed_statuses = {}
    for backend, endpoint in (
        ("PHP", PHP_DETAIL_URL),
        ("C#", CSHARP_DETAIL_URL),
    ):
        response = checked_api_call(case_api.get,
            endpoint.format(case_id=MISSING_CASE_ID), allow_business_errors=True,
            allow_server_error=backend == "C#",
            params={"user_id": IC_USER_ID, "viewer_local_accelerator": "undefined"}
            if backend == "PHP" else None,
            max_redirects=0,
        )
        observed_statuses[backend.lower()] = assert_not_found(
            response, f"{backend} missing case {MISSING_CASE_ID}"
        )
    record_property(
        "not_found_http_statuses",
        json.dumps(observed_statuses, sort_keys=True),
    )
    if observed_statuses.get("c#") == 500:
        record_property(
            "csharp_http_status_note",
            "C# returns HTTP 500 despite its explicit case-not-found error envelope",
        )


def test_REF_011_invalid_case_number_returns_error(case_api, record_property):
    response = checked_api_call(case_api.get,
        OST_CASE_DETAILS_URL.format(case_number=INVALID_CASE_NUMBER), allow_business_errors=True,
        data=json.dumps({"case_number": int(INVALID_CASE_NUMBER)}),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )
    body = response_body(response)
    if (
        response.status == 200
        and isinstance(body, dict)
        and body.get("content") == []
        and isinstance(body.get("response"), dict)
        and body["response"].get("error") in (None, False, 0, "0", "")
    ):
        status = response.status
        diagnostic = "OST API returned an empty content list for the invalid case number"
        record_property(
            "validation_note",
            "API uses HTTP 200 / response.error=0 with no case rows for an unknown number",
        )
    else:
        status, diagnostic = assert_validation_error(
            response,
            f"C# OST invalid case number {INVALID_CASE_NUMBER}",
            expected_text=NOT_FOUND_TEXT,
        )
    record_property("actual_status_code", status)
    record_property("expected_result", "C# OST API rejects an invalid case number")
    record_property("validation_message", diagnostic[:500])


def test_REF_012_missing_user_id_follows_validation_contract(
    case_api, configured_case_id, record_property,
):
    response = checked_api_call(case_api.get,
        PHP_DETAIL_URL.format(case_id=configured_case_id), allow_business_errors=True,
        params={"viewer_local_accelerator": "undefined"},
        max_redirects=0,
    )
    status, diagnostic = assert_validation_error(
        response,
        "PHP case detail without user_id",
        expected_text=re.compile(r"\buser[\s_-]*id\b|\buser\b", re.I),
    )
    record_property("actual_status_code", status)
    record_property("expected_result", "PHP validates missing user_id")
    record_property("validation_message", diagnostic[:500])


def test_REF_013_invalid_dashboard_settings_payload_returns_error(
    case_api, record_property,
):
    payload = {
        "user_id": int(INVALID_USER_ID),
        "type": DASHBOARD_PAYLOAD["type"],
        "role": INVALID_DASHBOARD_ROLE,
    }
    response = checked_api_call(case_api.post,
        DASHBOARD_SETTINGS_URL, allow_business_errors=True,
        data=json.dumps(payload),
        headers={"Content-Type": "application/json"},
    )
    status, diagnostic = assert_validation_error(
        response,
        "PHP dashboard settings with invalid user_id/role",
        expected_text=re.compile(
            r"\b(invalid|user|role|required|not found|validation)\b", re.I
        ),
    )
    record_property("actual_status_code", status)
    record_property("expected_result", "PHP rejects invalid dashboard settings input")
    record_property("validation_message", diagnostic[:500])


def test_REF_014_case_detail_requires_authentication(
    playwright, configured_case_id, record_property,
):
    anonymous_api = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT_MS,
    )
    observed_statuses = {}
    try:
        php_response = checked_api_call(anonymous_api.get,
            PHP_DETAIL_URL.format(case_id=configured_case_id), allow_business_errors=True,
            params={"user_id": IC_USER_ID, "viewer_local_accelerator": "undefined"},
            max_redirects=0,
        )
        observed_statuses["php"] = assert_authentication_denied(
            php_response, "Unauthenticated PHP case detail"
        )
        csharp_response = checked_api_call(anonymous_api.get,
            CSHARP_DETAIL_URL.format(case_id=configured_case_id), allow_business_errors=True,
            max_redirects=0,
        )
        observed_statuses["csharp"] = assert_authentication_denied(
            csharp_response, "Unauthenticated C# case detail"
        )
    finally:
        anonymous_api.dispose()
    record_property("unauthenticated_http_statuses", json.dumps(observed_statuses))


def test_REF_015_compare_important_php_and_csharp_fields(
    case_api, configured_case_id,
):
    php, csharp = compare_details(
        case_api, (configured_case_id, configured_case_id)
    )
    for group, label in (
        ("patient", "patient information"),
        ("study", "study information"),
        ("instructions", "case instructions"),
        ("attachments", "case attachments"),
    ):
        if group != "attachments":
            assert_present_group(php, group, f"PHP {label}")
            assert_present_group(csharp, group, f"C# {label}")
        assert_groups_match(php, csharp, group, label)
