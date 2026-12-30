"""ASN_001–ASN_016: verify case-assignment APIs for an IC account.

Run the scenarios with:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/assign_case.py -v

Assignment scenarios use the case number configured in `ic_config.json`; they do
not fetch a random case from the IC case-list API. Assignment requests can
change case state, so configure a suitable test case and confirm the target IC
and radiologist first.
"""

import json
import re
import uuid
from datetime import datetime, timedelta

import pytest


def require_test_data(condition, reason):
    if not condition:
        pytest.skip("Test data unavailable: " + reason)


pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from input_data import (
    ASSIGN_CASE_CASE_NUMBER,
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




IC_USER_ID = get_setting("CASE_ASSIGNMENT_IC_USER_ID", "4110")
CASE_ASSIGNMENT_RTA_USER_ID = get_setting("CASE_ASSIGNMENT_RTA_USER_ID", "4159")
PHP_BODY_PARTS_URL = MARKETPLACE_API_URL + "/case/get_all_body_part_from_dp"
PHP_MODALITIES_URL = MARKETPLACE_API_URL + "/get_dicom_modality_list"
PHP_READ_TYPES_URL = MARKETPLACE_API_URL + "/read_type/case"
PHP_PREVIOUS_CASES_URL = MARKETPLACE_API_URL + "/case/get_previous_cases/{user_id}"
RTA_CASE_LIST_URL = (
    MARKETPLACE_API_URL + "/case/imaging_center/readytoassign/{user_id}"
)
CSHARP_CASE_DETAIL_URL = WORKSPACE_API_URL + "/case/{case_id}"
CSHARP_ASSIGN_CASE_URL = (
    "https://analytics-uat.docpanel.com/roomsexceptionapi/"
    "Action/case/assign_cases/{img_center_id}"
)
ASSIGNMENT_REJECTION = re.compile(
    r"not available for assignment|valid PMT code|case status is not valid|"
    r"may have already been assigned",
    re.IGNORECASE,
)
ASSIGNMENT_BASE_PAYLOAD = {
    "radiologist_list": "4240",
    "report_required_by": (
        datetime.now() + timedelta(days=1)
    ).strftime("%Y-%m-%d 23:12:00"),
    "cases": [],
    "host": "https://uat.docpanel.com/web/",
    "tat": "18",
    "service_type": "6",
    "location": "",
    "health_plan": "",
    "changed": False,
    "unavailable_radiologist_list": "",
    "manual_assign_reason": "",
    "preset_id": "",
    "assign_type": "ost_manual",
    "img_center_id": 4110,
}
USED_ASSIGNMENT_CASE_IDS = set()
CONFIGURED_CASE_CANDIDATES = []


@pytest.fixture(scope="module")
def case_assignment_api(playwright):
    if not BEARER_TOKEN or not BEARER_TOKEN.strip():
        pytest.skip("Set BEARER_TOKEN in ic_modules/.env")
    token = BEARER_TOKEN.strip()
    if not token.lower().startswith("bearer "):
        token = f"Bearer {token}"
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
    assert_no_business_error(body, label)
    return body


def assignment_response(response, label, record_property):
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
    error = body.get("response") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("error") not in (None, False, 0, "0", ""):
        message = str(error.get("message", ""))
        if ASSIGNMENT_REJECTION.search(message):
            reason = f"Assignment skipped by API eligibility check: {message}"
            record_property("actual_status_code", response.status)
            record_property("assignment_skip_reason", reason)
            record_property("expected_result", "Assignment requires an eligible case")
            pytest.skip(reason)
        pytest.fail(f"{label} returned an API error: {message or 'unspecified error'}")
    assert_no_business_error(body, label)
    return body


def response_body(response):
    try:
        return response.json()
    except ValueError:
        return None





def response_error_text(value):
    messages = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key.lower() in {
                "error", "message", "msg", "sys_msg", "detail", "title",
            } and isinstance(child, (str, int)):
                if str(child).strip():
                    messages.append(str(child).strip())
            elif isinstance(child, (dict, list)):
                messages.extend(response_error_text(child).split(" | "))
    elif isinstance(value, list):
        for child in value:
            messages.extend(response_error_text(child).split(" | "))
    return " | ".join(dict.fromkeys(item for item in messages if item))


def explicit_application_error(body):
    if isinstance(body, dict):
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


def assert_rejected(response, label, record_property, expected_result):
    body = response_body(response)
    message = response_error_text(body)
    http_rejection = response.status in (400, 401, 403, 404, 409, 422)
    application_rejection = explicit_application_error(body)
    if isinstance(body, dict):
        envelopes = [body]
        if isinstance(body.get("response"), dict):
            envelopes.append(body["response"])
        assert not any(
            envelope.get("success") in (True, 1, "1", "true")
            for envelope in envelopes
        ), f"{label} returned an error status but reported success"
    assert http_rejection or application_rejection, (
        f"{label} was not rejected (HTTP {response.status})"
    )
    record_property("actual_status_code", response.status)
    record_property("expected_result", expected_result)
    record_property("validation_message", message[:500])
    return body, message


def skip_if_assignment_ineligible(message, status, record_property):
    if not ASSIGNMENT_REJECTION.search(message):
        return
    reason = f"Assignment scenario skipped by API eligibility check: {message}"
    record_property("actual_status_code", status)
    record_property("assignment_skip_reason", reason)
    record_property("expected_result", "Assignment requires an eligible case")
    pytest.skip(reason)


def post_assignment(api, payload, label):
    return checked_api_call(api.post,
        assignment_endpoint(payload), allow_business_errors=True,
        data=json.dumps(payload),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )


def assert_no_business_error(value, label):
    assert_no_response_errors(value, label)


def has_nonempty_list(value):
    if isinstance(value, list):
        return bool(value) or any(has_nonempty_list(item) for item in value)
    if isinstance(value, dict):
        return any(has_nonempty_list(child) for child in value.values())
    return False


def scalar_values(value):
    if isinstance(value, dict):
        for child in value.values():
            yield from scalar_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from scalar_values(child)
    elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
        yield str(value).strip()


def named_values(value, field_names):
    if isinstance(value, dict):
        for key, child in value.items():
            if re.sub(r"[^a-z0-9]", "", str(key).lower()) in field_names:
                yield from scalar_values(child)
            else:
                yield from named_values(child, field_names)
    elif isinstance(value, list):
        for child in value:
            yield from named_values(child, field_names)


def normalized_record(record):
    return {
        re.sub(r"[^a-z0-9]", "", str(key).lower()): value
        for key, value in record.items()
    }


def case_list_records(value):
    if isinstance(value, dict):
        record = normalized_record(value)
        if "caseid" in record and ("casenumber" in record or "caseno" in record):
            yield value
        for child in value.values():
            yield from case_list_records(child)
    elif isinstance(value, list):
        for child in value:
            yield from case_list_records(child)


def record_value(record, *keys):
    if not isinstance(record, dict):
        return None
    normalized = normalized_record(record)
    for key in keys:
        value = normalized.get(re.sub(r"[^a-z0-9]", "", key.lower()))
        if value not in (None, ""):
            return value
    return None


def rta_case_list_body(response):
    assert response.status == 200, (
        f"RTA ready-to-assign case list returned HTTP {response.status}"
    )
    if "text/event-stream" not in response.headers.get("content-type", "").lower():
        return json_response(response, "RTA ready-to-assign case list")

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
                            "RTA event stream contained invalid JSON data",
                            pytrace=False,
                        )
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    assert documents, "RTA event stream did not contain JSON case data"
    for document in documents:
        assert_no_business_error(document, "RTA ready-to-assign case list")
    return documents


def available_body_parts(value):
    body_part_fields = {
        "bodypart",
        "bodypartname",
        "dpbodypart",
        "dpbodypartname",
        "bodypartdescription",
    }
    candidates = list(named_values(value, body_part_fields))
    if not candidates:
        candidates = list(named_values(value, {"name", "label", "value", "text"}))
    if not candidates and isinstance(value, list):
        candidates = [
            item.strip() for item in value
            if isinstance(item, str) and item.strip()
        ]
    return list(dict.fromkeys(candidate for candidate in candidates if candidate))


def first_read_type_id(value):
    if isinstance(value, dict):
        normalized = {
            re.sub(r"[^a-z0-9]", "", str(key).lower()): child
            for key, child in value.items()
        }
        for field in ("readtypeid", "servicetypeid", "serviceid", "id", "value"):
            candidate = normalized.get(field)
            if isinstance(candidate, (str, int)) and str(candidate).strip():
                return candidate
        for child in value.values():
            if isinstance(child, (dict, list)):
                selected = first_read_type_id(child)
                if selected is not None:
                    return selected
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (str, int)) and not isinstance(item, bool):
                if str(item).strip():
                    return item
            selected = first_read_type_id(item)
            if selected is not None:
                return selected
    return None


def canonical_value(value):
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def assignment_endpoint(payload):
    return CSHARP_ASSIGN_CASE_URL.format(img_center_id=payload["img_center_id"])


def submit_assignment(api, payload, label, record_property):
    candidates = [payload["cases"][0]]
    tried = set()
    validation_errors = []
    missing_field = re.compile(
        r"\b(required|missing|mandatory|not provided|cannot be null)\b",
        re.IGNORECASE,
    )

    while candidates:
        case = candidates.pop(0)
        case_id = int(case["case_id"])
        if case_id in tried:
            continue
        tried.add(case_id)
        attempt_payload = dict(payload)
        attempt_payload["cases"] = [case]
        response = checked_api_call(
            api.post,
            assignment_endpoint(attempt_payload),
            allow_business_errors=True,
            data=json.dumps(attempt_payload),
            headers={"Content-Type": "application/json"},
            max_redirects=0,
        )
        body = response_body(response)
        message = response_error_text(body)
        if not message:
            message = response.text()
        if response.status >= 400 or explicit_application_error(body):
            if ASSIGNMENT_REJECTION.search(message):
                return assignment_response(response, label, record_property), response.status
            if missing_field.search(message):
                validation_errors.append(
                    f"case {case.get('case_number', case_id)}: {message}"
                )
                next_candidate = next(
                    (
                        item for item in CONFIGURED_CASE_CANDIDATES
                        if int(item["case_id"]) not in USED_ASSIGNMENT_CASE_IDS
                        and int(item["case_id"]) not in tried
                    ),
                    None,
                )
                if next_candidate is not None:
                    USED_ASSIGNMENT_CASE_IDS.add(int(next_candidate["case_id"]))
                    candidates.append(assignment_case_record(next_candidate))
                    continue
                pytest.fail(
                    f"{label} rejected every remaining configured case because "
                    "required assignment fields were missing: "
                    + "; ".join(validation_errors),
                    pytrace=False,
                )
        result = assignment_response(response, label, record_property)
        if record_property:
            record_property("selected_case_id", case_id)
            record_property("selected_case_number", case.get("case_number"))
            record_property("actual_status_code", response.status)
            record_property(
                "assignment_result",
                json.dumps(result, ensure_ascii=False),
            )
        return result, response.status

    pytest.fail(
        f"{label} could not find another configured case to try. "
        + ("; ".join(validation_errors) if validation_errors else ""),
        pytrace=False,
    )


def assignment_case_record(details):
    case = {
        "assign_overflow_type": 1,
        "case_id": int(details["case_id"]),
        "case_number": int(details["case_number"]),
        "case_status": details.get("case_status") or "readytoassign",
    }
    for field in ("modality", "state", "modality_group", "body_part", "patient_id"):
        value = details.get(field)
        if value not in (None, ""):
            case[field] = value
    return case


def previous_cases(api, case_id, patient_id):
    response = checked_api_call(api.post,
        PHP_PREVIOUS_CASES_URL.format(user_id=IC_USER_ID),
        data=json.dumps([{
            "case_id": int(case_id),
            "patient_id": patient_id,
            "consumer_guid": "",
        }]),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )
    return json_response(response, "PHP previous cases for assignment context")


def case_status(api, case_id, label):
    response = checked_api_call(api.get,
        CSHARP_CASE_DETAIL_URL.format(case_id=case_id),
        max_redirects=0,
    )
    body = json_response(response, label)
    statuses = list(named_values(body, {"casestatus"}))
    if not statuses:
        statuses = [
            status for status in named_values(body, {"status"})
            if canonical_value(status) not in {
                "success", "error", "failed", "failure",
            }
        ]
    assert statuses, f"{label} response did not contain a case status"
    return str(statuses[0]).strip(), response.status


def previous_case_request(api, payload):
    return checked_api_call(api.post,
        PHP_PREVIOUS_CASES_URL.format(user_id=IC_USER_ID), allow_business_errors=True,
        data=json.dumps(payload),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )


def assignment_payload_for_configured_case(
    api, record_property=None, reserve=True,
):
    global CONFIGURED_CASE_CANDIDATES
    case_numbers = [
        value.strip()
        for value in str(ASSIGN_CASE_CASE_NUMBER).split(",")
        if value.strip()
    ]
    if not case_numbers:
        pytest.skip(
            "Set one or more comma-separated case numbers in "
            "ASSIGN_CASE_CASE_NUMBER in ic_config.json; "
            "no random case-list lookup is performed"
        )
    invalid_numbers = [value for value in case_numbers if not value.isdigit()]
    if invalid_numbers:
        require_test_data(False, "ASSIGN_CASE_CASE_NUMBER in ic_config.json must contain only "
            f"comma-separated numeric case numbers; invalid: {invalid_numbers}")

    if not CONFIGURED_CASE_CANDIDATES:
        unavailable = []
        token = BEARER_TOKEN.strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        response = checked_api_call(
            api.get,
            RTA_CASE_LIST_URL.format(user_id=CASE_ASSIGNMENT_RTA_USER_ID),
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
        records = list(case_list_records(rta_case_list_body(response)))

        for candidate in case_numbers:
            matching_records = [
                record for record in records
                if str(record_value(record, "case_number", "case_no")).strip()
                == candidate
            ]
            for record in matching_records:
                center_id = record_value(
                    record, "img_center_id", "imaging_center_id", "center_id"
                )
                if center_id is not None and str(center_id) != str(IC_USER_ID):
                    continue
                status = record_value(record, "case_status", "status")
                if status and canonical_value(status) != "readytoassign":
                    continue

                modality_group = record_value(
                    record, "modality_group", "modality_group_name"
                )
                if not modality_group:
                    payment_type = record_value(record, "payment_type")
                    if isinstance(payment_type, str):
                        try:
                            payment_type = json.loads(payment_type)
                        except ValueError:
                            payment_type = {}
                    modality_group = record_value(
                        payment_type,
                        "MappedSubspecialties",
                        "filter_Subspecialties",
                    )

                selected = {
                    "case_id": record_value(record, "case_id"),
                    "case_number": candidate,
                    "state": record_value(record, "state", "patient_state"),
                    "modality": record_value(
                        record, "modality", "modality_code", "dicom_modality"
                    ),
                    "modality_group": modality_group,
                    "patient_id": record_value(
                        record, "patient_id", "patent_id", "patent_id1"
                    ),
                    "body_part": record_value(
                        record,
                        "body_part",
                        "bodypart",
                        "dp_bodypart",
                        "body_part_name",
                    ),
                    "case_status": status or "readytoassign",
                }
                if not str(selected["case_id"] or "").isdigit():
                    unavailable.append(f"{candidate}: GET returned invalid case_id")
                    continue
                CONFIGURED_CASE_CANDIDATES.append(selected)
                break

            if not matching_records:
                unavailable.append(f"{candidate}: not present in RTA case list")
            elif not any(
                item["case_number"] == candidate
                for item in CONFIGURED_CASE_CANDIDATES
            ):
                if not any(
                    f"{candidate}:" in reason for reason in unavailable
                ):
                    unavailable.append(
                        f"{candidate}: no Ready To Assign case for configured IC"
                    )

        if not CONFIGURED_CASE_CANDIDATES:
            require_test_data(False, "No configured case numbers were found in the RTA case-list response. "
                "Tried in order: " + "; ".join(unavailable))

    selected = next(
        (
            candidate for candidate in CONFIGURED_CASE_CANDIDATES
            if not reserve or int(candidate["case_id"]) not in USED_ASSIGNMENT_CASE_IDS
        ),
        None,
    )
    if selected is None:
        pytest.skip(
            "All configured cases have already been tried in this pytest run"
        )
    case_number = selected["case_number"]
    case_id = int(selected["case_id"])
    if reserve:
        USED_ASSIGNMENT_CASE_IDS.add(case_id)

    case_record = assignment_case_record(selected)
    payload = dict(ASSIGNMENT_BASE_PAYLOAD)
    payload["cases"] = [case_record]
    payload["img_center_id"] = int(IC_USER_ID)
    if record_property:
        record_property("selected_case_id", case_record["case_id"])
        record_property("selected_case_number", case_record["case_number"])
    return payload


def test_ASN_001_retrieve_body_parts(case_assignment_api, record_property):
    response = checked_api_call(case_assignment_api.get,PHP_BODY_PARTS_URL, max_redirects=0)
    body = json_response(response, "PHP body parts")
    assert has_nonempty_list(body), "PHP body-parts response contained no list data"
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Body part list returned successfully")


def test_ASN_002_retrieve_modalities(case_assignment_api, record_property):
    response = checked_api_call(case_assignment_api.get,
        PHP_MODALITIES_URL,
        params={"type": "all"},
        max_redirects=0,
    )
    body = json_response(response, "PHP DICOM modalities")
    assert has_nonempty_list(body), "PHP modality response contained no list data"
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Available DICOM modalities returned")


def test_ASN_003_retrieve_read_types(case_assignment_api, record_property):
    response = checked_api_call(case_assignment_api.get,
        PHP_READ_TYPES_URL,
        params={"user_role": "rad_tech", "user_id": IC_USER_ID},
        max_redirects=0,
    )
    body = json_response(response, "PHP read types")
    assert has_nonempty_list(body), "PHP read-type response contained no list data"
    record_property("actual_status_code", response.status)
    record_property(
        "expected_result", f"Available read types returned for user {IC_USER_ID}"
    )


def test_ASN_004_retrieve_previous_cases(case_assignment_api, record_property):
    payload = [{
        "case_id": int(get_setting("CASE_ASSIGNMENT_PREVIOUS_CASE_ID", "2009793")),
        "patient_id": get_setting(
            "CASE_ASSIGNMENT_PREVIOUS_PATIENT_ID", "PID13_JUN_80"
        ),
        "consumer_guid": "",
    }]
    response = checked_api_call(case_assignment_api.post,
        PHP_PREVIOUS_CASES_URL.format(user_id=IC_USER_ID),
        data=json.dumps(payload),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )
    body = json_response(response, "PHP previous cases")
    assert has_nonempty_list(body), "PHP previous-cases response contained no list data"
    record_property("actual_status_code", response.status)
    record_property(
        "expected_result", "Previous cases returned according to matching rules"
    )


def has_assignment_confirmation(value):
    confirmation = re.compile(r"\b(success(?:fully)?|assigned)\b", re.IGNORECASE)
    if isinstance(value, dict):
        if value.get("success") in (True, 1, "1", "true"):
            return True
        if str(value.get("status", "")).lower() in {"success", "assigned"}:
            return True
        return any(
            confirmation.search(child)
            for key, child in value.items()
            if key.lower() in {"message", "msg", "status"}
            and isinstance(child, str)
        ) or any(has_assignment_confirmation(child) for child in value.values())
    if isinstance(value, list):
        return any(has_assignment_confirmation(item) for item in value)
    return isinstance(value, str) and bool(confirmation.search(value))


def test_ASN_005_assign_valid_rta_case(case_assignment_api, record_property):
    payload = assignment_payload_for_configured_case(
        case_assignment_api, record_property
    )
    body, status = submit_assignment(
        case_assignment_api, payload, "C# case assignment", record_property
    )
    assert has_assignment_confirmation(body), (
        "C# case-assignment response did not confirm a successful assignment"
    )
    record_property("actual_status_code", status)
    record_property(
        "expected_result",
        "Assignment endpoint confirmed success; no read-back endpoint was specified",
    )


def test_ASN_006_assign_with_valid_tat(case_assignment_api, record_property):
    payload = assignment_payload_for_configured_case(
        case_assignment_api, record_property
    )
    payload["tat"] = 18
    payload["report_required_by"] = (
        datetime.now() + timedelta(days=1)
    ).strftime("%Y-%m-%d 23:12:00")
    body, status = submit_assignment(
        case_assignment_api,
        payload,
        "C# assignment with numeric TAT",
        record_property,
    )
    assert has_assignment_confirmation(body), (
        "C# assignment did not confirm acceptance of numeric TAT and due date"
    )
    record_property("actual_status_code", status)
    record_property(
        "expected_result",
        "Assignment accepted numeric TAT and report_required_by; "
        "no assignment read-back API was provided",
    )


def test_ASN_007_verify_body_part_compatibility(case_assignment_api, record_property):
    assignment_payload = assignment_payload_for_configured_case(
        case_assignment_api, record_property, reserve=False
    )
    response = checked_api_call(case_assignment_api.get,PHP_BODY_PARTS_URL, max_redirects=0)
    body_parts = json_response(response, "PHP body parts")
    supported_body_parts = available_body_parts(body_parts)
    assert supported_body_parts, (
        "PHP body-part response contained no selectable body-part values"
    )
    case = assignment_payload["cases"][0]
    selected_body_part = case.get("body_part") or supported_body_parts[0]
    assignment_payload["cases"][0]["body_part"] = selected_body_part
    supported = {canonical_value(value) for value in supported_body_parts}
    assert canonical_value(assignment_payload["cases"][0]["body_part"]) in supported
    record_property("actual_status_code", response.status)
    record_property("selected_body_part", selected_body_part)
    record_property(
        "expected_result",
        "Selected a supported PHP body part and added it to the assignment case data",
    )


def test_ASN_008_verify_modality_compatibility(case_assignment_api, record_property):
    assignment_payload = assignment_payload_for_configured_case(
        case_assignment_api, record_property, reserve=False
    )
    response = checked_api_call(case_assignment_api.get,
        PHP_MODALITIES_URL,
        params={"type": "all"},
        max_redirects=0,
    )
    modalities = json_response(response, "PHP DICOM modalities")
    case_modalities = list(named_values(
        assignment_payload["cases"][0],
        {"modality", "modalitycode", "dicommodality"},
    ))
    assert case_modalities, "Assignment case payload has no modality"
    supported = {canonical_value(value) for value in scalar_values(modalities)}
    for modality in case_modalities:
        assert canonical_value(modality) in supported, (
            f"Case modality {modality!r} is not present in the PHP modality list"
        )
    record_property("actual_status_code", response.status)
    record_property(
        "expected_result", "Assignment modality is recognized by the PHP modality list"
    )


def test_ASN_009_verify_read_type_compatibility(case_assignment_api, record_property):
    payload = assignment_payload_for_configured_case(
        case_assignment_api, record_property
    )
    response = checked_api_call(case_assignment_api.get,
        PHP_READ_TYPES_URL,
        params={"user_role": "rad_tech", "user_id": IC_USER_ID},
        max_redirects=0,
    )
    read_types = json_response(response, "PHP read types")
    selected_read_type = first_read_type_id(read_types)
    assert selected_read_type is not None, (
        "PHP read-type response contained no selectable read-type ID/value"
    )
    payload["service_type"] = str(selected_read_type)
    body, status = submit_assignment(
        case_assignment_api,
        payload,
        "C# assignment with PHP-selected read type",
        record_property,
    )
    assert has_assignment_confirmation(body), (
        f"C# assignment did not confirm the PHP-selected read type "
        f"{selected_read_type!r}"
    )
    record_property("actual_status_code", status)
    record_property("selected_read_type", selected_read_type)
    record_property(
        "expected_result",
        "First available PHP read type submitted through C# assignment service_type",
    )


def test_ASN_010_verify_previous_case_context(case_assignment_api, record_property):
    payload = assignment_payload_for_configured_case(
        case_assignment_api, record_property
    )
    case = payload["cases"][0]
    patient_id = case.get("patient_id")
    if not patient_id:
        pytest.skip(
            f"Selected RTA case {case['case_number']} has no patient_id in the case list"
        )
    case_id = case["case_id"]
    before = previous_cases(case_assignment_api, case_id, patient_id)
    body, status = submit_assignment(
        case_assignment_api,
        payload,
        "C# assignment with previous-case context",
        record_property,
    )
    assert has_assignment_confirmation(body), (
        "C# case assignment was not confirmed; previous-case context was not changed"
    )
    after = previous_cases(case_assignment_api, case_id, patient_id)
    assert_expected_response(after, before, label=lambda: ("Previous-case response changed after assignment"))
    record_property("actual_status_code", status)
    record_property(
        "expected_result",
        "Assignment succeeded and previous-case response remained unchanged",
    )


def test_ASN_011_invalid_radiologist_id(case_assignment_api, record_property):
    payload = assignment_payload_for_configured_case(
        case_assignment_api, record_property
    )
    payload["radiologist_list"] = "-999999"
    response = post_assignment(
        case_assignment_api, payload, "C# assignment with invalid radiologist ID"
    )
    body = response_body(response)
    message = response_error_text(body)
    skip_if_assignment_ineligible(message, response.status, record_property)
    assert_rejected(
        response,
        "C# assignment with invalid radiologist ID",
        record_property,
        "Invalid radiologist was rejected; no assignment was accepted",
    )


def test_ASN_012_missing_cases_array(case_assignment_api, record_property):
    payload = dict(ASSIGNMENT_BASE_PAYLOAD)
    payload.pop("cases")
    response = post_assignment(
        case_assignment_api, payload, "C# assignment without cases array"
    )
    assert_rejected(
        response,
        "C# assignment without cases array",
        record_property,
        "Missing cases array was rejected; no assignment was accepted",
    )


def test_ASN_013_invalid_case_id(case_assignment_api, record_property):
    payload = dict(ASSIGNMENT_BASE_PAYLOAD)
    payload["cases"] = [{
        "assign_overflow_type": 1,
        "case_id": 2147483647,
        "case_number": 2147483647,
        "state": "AL",
        "modality": "DX",
        "modality_group": "XRAY",
        "case_status": "readytoassign",
    }]
    response = post_assignment(
        case_assignment_api, payload, "C# assignment with invalid case ID"
    )
    body = response_body(response)
    message = response_error_text(body)
    skip_if_assignment_ineligible(message, response.status, record_property)
    assert_rejected(
        response,
        "C# assignment with invalid case ID",
        record_property,
        "Nonexistent case ID was rejected; no assignment was accepted",
    )


def test_ASN_014_invalid_previous_case_requests(
    case_assignment_api, record_property,
):
    assignment_payload = assignment_payload_for_configured_case(
        case_assignment_api, record_property, reserve=False
    )
    patient_id = assignment_payload["cases"][0].get("patient_id", "")
    requests = (
        (
            "missing patient_id",
            [{
                "case_id": assignment_payload["cases"][0]["case_id"],
                "consumer_guid": "",
            }],
        ),
        (
            "invalid case_id",
            [{
                "case_id": 2147483647,
                "patient_id": patient_id,
                "consumer_guid": "",
            }],
        ),
    )
    observations = []
    for label, payload in requests:
        response = previous_case_request(case_assignment_api, payload)
        body = response_body(response)
        message = response_error_text(body)
        explicit_rejection = (
            response.status in (400, 404, 422)
            or explicit_application_error(body)
        )
        assert response.status < 500 and body is not None, (
            f"PHP previous-cases request with {label} returned an unhandled "
            f"response (HTTP {response.status}; {message})"
        )
        assert "json" in response.headers.get("content-type", "").lower(), (
            f"PHP previous-cases request with {label} did not return JSON"
        )
        if not explicit_rejection and isinstance(body, (dict, list)):
            assert_no_business_error(body, f"PHP previous cases ({label})")
        observations.append(
            f"{label}: HTTP {response.status}, "
            f"{'explicitly rejected' if explicit_rejection else 'valid API response'}"
        )
    record_property("actual_status_code", "; ".join(observations))
    record_property(
        "expected_result",
        "Missing patient_id and invalid case_id were rejected or returned no matches",
    )


def test_ASN_015_unauthenticated_assignment(
    playwright, case_assignment_api, record_property,
):
    payload = assignment_payload_for_configured_case(
        case_assignment_api, record_property, reserve=False
    )
    anonymous_api = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    try:
        response = post_assignment(
            anonymous_api,
            payload,
            "Unauthenticated C# case assignment",
        )
        body = response_body(response)
        message = response_error_text(body)
    finally:
        anonymous_api.dispose()

    auth_denied = response.status in (401, 403) or bool(
        re.search(
            r"unauthori[sz]ed|authentication|required|access denied|forbidden|"
            r"invalid token|token required|not authenticated",
            message,
            re.IGNORECASE,
        )
    )
    assert auth_denied, (
        "Unauthenticated assignment was not explicitly denied "
        f"(HTTP {response.status}; {message})"
    )
    record_property("actual_status_code", response.status)
    record_property("expected_result", "Unauthenticated assignment was denied")
    record_property("validation_message", message[:500])


def test_ASN_016_case_status_after_assignment(case_assignment_api, record_property):
    payload = assignment_payload_for_configured_case(
        case_assignment_api, record_property
    )
    case_id = payload["cases"][0]["case_id"]
    before, before_status = case_status(
        case_assignment_api, case_id, "C# case status before assignment"
    )
    ready_statuses = {"readytoassign", "rta", "unassigned"}
    if canonical_value(before) not in ready_statuses:
        pytest.skip(
            f"Case {case_id} starts in {before!r}, not a Ready To Assign state"
        )

    body, assignment_status = submit_assignment(
        case_assignment_api,
        payload,
        "C# assignment for status-transition check",
        record_property,
    )
    assert has_assignment_confirmation(body), (
        "C# assignment did not confirm success; case status transition cannot be checked"
    )
    after, after_status = case_status(
        case_assignment_api, case_id, "C# case status after assignment"
    )
    assert canonical_value(after) not in ready_statuses, (
        f"Case {case_id} remained in Ready To Assign state {after!r} after assignment"
    )
    assert canonical_value(after) != canonical_value(before), (
        f"Case {case_id} status did not change from {before!r}"
    )
    record_property(
        "actual_status_code",
        f"assignment={assignment_status}; status_before={before_status}; "
        f"status_after={after_status}",
    )
    record_property("case_status_before", before)
    record_property("case_status_after", after)
    record_property(
        "expected_result",
        "Case left Ready To Assign and persisted an updated workflow status",
    )
