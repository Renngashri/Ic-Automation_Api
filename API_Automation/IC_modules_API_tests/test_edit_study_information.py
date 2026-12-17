"""STUDY_001–015: edit study information using the IC case PUT API.

Run from ic_ORM_Analytics_api:
    python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_edit_study_information.py -v

Configure only the case number in input_data.py (STUDY_INFORMATION_CONFIG) or
set STUDY_CASE_NUMBER in .env. GET APIs resolve the case ID and study ID.
Updates are retained, matching the existing instruction tests. STUDY_015 verifies
the updated values through the case GET API.
"""

import json
import uuid
from copy import deepcopy
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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

from input_data import BASE_URL, BEARER_TOKEN, MARKETPLACE_API_URL, WORKSPACE_API_URL
from input_data import STUDY_INFORMATION_CONFIG, load_case_instruction_config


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



def assert_browser_response(response):
    """Use browser network timing so UI loading time does not inflate API duration."""
    assert response.finished() is None, 'Exceptions or errors inside response: browser request failed'
    duration_ms = response.request.timing['responseEnd']
    assert_transport_response(response, duration_ms, response.request.method)
    return response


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




# Exact field names/types from the supplied case PUT example.
STUDY_VALUES = {
    "clinical_details": {
        "RequestedProcedure": "BRAIN",
        "ReasonForStudy": "test",
        "Insurance": [{"PlanName": "12", "PlanId": ""}],
        "Notes": "tested",
    },
    "workers_comp": "None",
    "state": "International",
    "ContrastDosage": "34",
    "RadiationDosage": "23",
    "Equipment": "67",
    "MriFileldStrength": "1.8",  # API spelling is intentional.
    "requested_procedure_code": "RPC2907",
    "patient_contactno": "9012345121",
}

# PUT field -> key inside the GET response's case-level custom_fields JSON.
CUSTOM_FIELD_KEYS = {
    "ContrastDosage": "CONTRAST_DOSAGE",
    "RadiationDosage": "RADIATION_DOSAGE",
    "Equipment": "EQUIPMENT_USED",
    "MriFileldStrength": "MRI_FIELD_STRENGTH",
}
CASE_LEVEL_FIELDS = {"state", *CUSTOM_FIELD_KEYS}

STUDY_SCENARIOS = [
    ("STUDY_001", "Update valid study information", deepcopy(STUDY_VALUES),
     "Study information updated successfully"),
    ("STUDY_002", "Update clinical details", {"clinical_details": {
        "RequestedProcedure": "BRAIN", "ReasonForStudy": "test", "Notes": "tested"}},
     "Clinical details saved successfully"),
    ("STUDY_003", "Update insurance details", {"clinical_details": {
        "Insurance": [{"PlanName": "12", "PlanId": ""}]}},
     "Insurance information saved successfully"),
    ("STUDY_004", "Update dosage and equipment", {
        "ContrastDosage": "34", "RadiationDosage": "23", "Equipment": "67"},
     "Values saved successfully"),
    ("STUDY_005", "Update patient contact", {"patient_contactno": "9012345121"},
     "Contact number updated successfully"),
    ("STUDY_006", "Update procedure code", {"requested_procedure_code": "RPC2907"},
     "Procedure code saved successfully"),
    ("STUDY_007", "Update workers compensation and state", {
        "workers_comp": "None", "state": "International"},
     "Values saved successfully"),
    ("STUDY_008", "Update MRI field strength", {"MriFileldStrength": "1.8"},
     "MRI field strength saved successfully"),
    ("STUDY_009", "Empty clinical details", {"clinical_details": {}},
     "API handles empty clinical details according to validation rules"),
    ("STUDY_010", "Invalid study ID", {"study_id": -1},
     "API returns appropriate validation error"),
    ("STUDY_011", "Invalid case ID", {}, "API returns appropriate error"),
    ("STUDY_012", "Invalid contact number", {
        "patient_contactno": STUDY_INFORMATION_CONFIG["invalid_contact"]},
     "API validates contact number according to configured rules"),
    ("STUDY_013", "Invalid dosage", deepcopy(STUDY_INFORMATION_CONFIG["invalid_dosage"]),
     "API handles invalid dosage according to validation rules"),
    ("STUDY_014", "Empty request body", {},
     "API handles empty request without unintended updates"),
    ("STUDY_015", "Verify updated details through API", {},
     "Updated information displayed correctly"),
]


def decode_clinical(value):
    """Decode the clinical_data object returned by the legacy case GET."""
    if isinstance(value, str):
        value = json.loads(value)
    if value is None:
        return {}
    assert isinstance(value, dict), "Expected clinical_details to be an object"
    return deepcopy(value)


def normalize_study(raw):
    """Map the GET representation to PUT field names for persistence checks."""
    row = deepcopy(raw)
    if "clinical_data" not in raw:
        pytest.fail("Case GET is missing clinical_data", pytrace=False)
    row["clinical_details"] = decode_clinical(raw["clinical_data"])
    if "custom_fields" not in raw:
        pytest.fail("Case GET is missing custom_fields", pytrace=False)
    custom = raw["custom_fields"]
    if isinstance(custom, str):
        custom = json.loads(custom)
    if custom is None:
        custom = {}
    assert isinstance(custom, dict), "Expected custom_fields to be an object"
    for put_key, get_key in CUSTOM_FIELD_KEYS.items():
        if get_key in custom:
            row[put_key] = deepcopy(custom[get_key])
    return row


def assert_success(response, contract):
    assert response.status == contract["status_code"], (
        f"Expected HTTP {contract['status_code']}, received {response.status}"
    )
    body = response.json()
    value = body
    for key in contract["error_path"].split("."):
        assert isinstance(value, dict) and key in value, "Missing API success contract"
        value = value[key]
    assert type(value) is type(contract["error_value"]) and value == contract["error_value"], (
        "API reported a business error"
    )
    assert_success_body(body, "assert_success")
    return body


@pytest.fixture(scope="module")
def study_settings(study_api):
    settings = load_case_instruction_config()
    settings.update(deepcopy(STUDY_INFORMATION_CONFIG))
    case_number = str(settings.get("case_number", "")).strip()
    require_test_data(
        case_number.isdecimal() and int(case_number) > 0,
        "Set a positive STUDY_CASE_NUMBER in input_data.py or .env",
    )
    settings["case_number"] = case_number
    settings["case_id"] = resolve_study_case_id(study_api, case_number)
    settings["endpoint"] = MARKETPLACE_API_URL + "/case/" + str(settings["case_id"])
    studies = read_studies(study_api, settings, require_selected_study=False)
    require_test_data(
        studies,
        f"Case number {case_number} returned no studies",
    )
    settings["study_id"] = min(studies, key=int)
    return settings


@pytest.fixture(scope="module")
def study_api(playwright):
    if not BEARER_TOKEN:
        pytest.skip("Set BEARER_TOKEN in ic_modules/.env")
    token = BEARER_TOKEN.strip()
    headers = {
        "Accept": "application/json",
        "Authorization": token if token.lower().startswith("bearer ") else f"Bearer {token}",
    }
    context = playwright.request.new_context(extra_http_headers=headers, timeout=30000)
    try:
        yield context
    finally:
        context.dispose()


def walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def resolve_study_case_id(api, case_number):
    endpoint = WORKSPACE_API_URL + "/ost/case_details/" + str(case_number)
    response = checked_api_call(api.get, endpoint, allow_business_errors=True, max_redirects=0)
    require_case_lookup(response, case_number, 'OST study-case lookup')
    body = response.json()
    assert_success_body(body, f"OST case lookup for {case_number}")
    case_ids = set()
    for record in walk_dicts(body):
        fields = {
            _response_re.sub(r"[^a-z0-9]", "", str(key).lower()): value
            for key, value in record.items()
        }
        returned_number = fields.get("casenumber", fields.get("caseno"))
        case_id = fields.get("caseid")
        if (
            str(returned_number or "").strip() == str(case_number).strip()
            and str(case_id or "").strip().isdigit()
            and int(case_id) > 0
        ):
            case_ids.add(str(int(case_id)))
    require_test_data(case_ids, f"Configured study case {case_number} was not found by the OST case lookup")
    assert len(case_ids) == 1, (
        f"Case number {case_number} must resolve to exactly one case ID; "
        f"found {sorted(case_ids)}"
    )
    return case_ids.pop()


def read_studies(api, settings, require_selected_study=True):
    response = checked_api_call(api.get,settings["endpoint"], params=settings["detail_params"], max_redirects=0)
    body = assert_success(response, settings["success_contract"])
    rows = body.get("content")
    assert isinstance(rows, list), "Case GET study rows must be a JSON array"
    if not require_selected_study:
        require_test_data(rows, f"Configured case {settings['case_number']} has no studies to edit")
    assert rows, "Case GET returned no study rows"
    studies = {}
    for raw in rows:
        assert isinstance(raw, dict), "Expected study objects in content"
        assert_expected_response(str(raw.get("case_id")), str(settings["case_id"]), label=lambda: ("GET returned another case"))
        assert_expected_response(str(raw.get("img_center_id")), str(settings["img_center_id"]), label=lambda: ("Case belongs to another IC"))
        if not require_selected_study:
            require_test_data(raw.get("case_status") == settings["case_source"]["unassigned_status"], f"Configured case {settings['case_number']} is not in the Unassigned dashboard; current status: {raw.get('case_status')}")
        assert_expected_response(raw.get("case_status"), settings["case_source"]["unassigned_status"], label=lambda: ("Study tests require a valid Unassigned case"))
        sid = str(raw.get("study_id"))
        assert sid.isdecimal() and int(sid) > 0, "GET returned an invalid study ID"
        assert sid not in studies, "GET returned duplicate study IDs"
        studies[sid] = normalize_study(raw)
    if require_selected_study:
        assert str(settings["study_id"]) in studies, "Resolved study does not belong to this case"
    return studies


def editable_state(row):
    # Keep missing fields distinct from fields explicitly serialized as null.
    return {key: deepcopy(row[key]) for key in STUDY_VALUES if key in row}


def assert_subset(actual, expected, path="study"):
    assert isinstance(actual, dict), f"Expected object at {path}"
    for key, value in expected.items():
        location = f"{path}.{key}"
        assert key in actual, f"GET is missing {location}"
        if isinstance(value, dict):
            assert_subset(actual[key], value, location)
        else:
            assert_expected_response(actual[key], value, label=lambda: (f"Persisted {location} differs from submitted value"))


def assert_validation_error(response, contract):
    """Allow legacy HTTP 200 business errors, but reject auth/server failures."""
    body = response.json()
    assert isinstance(body, dict) and body, "Expected JSON validation error"
    if response.status == contract["status_code"]:
        error = body
        for key in contract["error_path"].split("."):
            assert isinstance(error, dict) and key in error, "Missing validation error contract"
            error = error[key]
        assert type(error) is int and error != contract["error_value"], (
            "Invalid input was accepted as business success"
        )
    else:
        assert response.status in (400, 404, 422), (
            f"HTTP {response.status} does not establish input validation"
        )


def is_success(response, contract):
    body = response.json()
    error = body
    for key in contract["error_path"].split("."):
        error = error.get(key) if isinstance(error, dict) else None
    return (response.status == contract["status_code"]
            and type(error) is type(contract["error_value"])
            and error == contract["error_value"])


def stable_studies(studies):
    """Compare all returned fields while ignoring the viewer's generated arg."""
    rows = deepcopy(studies)
    for row in rows.values():
        # JSON text may be reserialized with different whitespace/key order.
        for key in ("custom_fields", "clinical_data"):
            if isinstance(row.get(key), str):
                row[key] = json.loads(row[key])
        link = row.get("study_viewer_link")
        if isinstance(link, str):
            parts = urlsplit(link)
            query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                     if key != "arg"]
            row["study_viewer_link"] = urlunsplit(parts._replace(query=urlencode(query)))
    return rows


@pytest.mark.parametrize(
    "scenario_id,label,changes,expected_result",
    [pytest.param(*scenario, id=f"{scenario[0]}_{scenario[1].replace(' ', '_')}")
     for scenario in STUDY_SCENARIOS],
)
def test_edit_study_information(scenario_id, label, changes, expected_result,
                                study_api, study_settings, record_property):
    settings = study_settings
    record_property("scenario", label)
    record_property("expected_result", expected_result)
    record_property("case_number", settings["case_number"])
    record_property("case_id", settings["case_id"])
    record_property("study_id", settings["study_id"])
    before = read_studies(study_api, settings)
    sid = str(settings["study_id"])
    original = editable_state(before[sid])
    changes = deepcopy(changes)
    if scenario_id == "STUDY_015":
        marker = uuid.uuid4().hex[:10]
        changes = {"clinical_details": {
            "ReasonForStudy": "Study UI reason " + marker,
            "Notes": "Study UI notes " + marker,
        }}
    if scenario_id in ("STUDY_012", "STUDY_013"):
        policy = settings["validation_policy"][scenario_id]
        require_test_data(policy in ("observe", "reject", "accept"), "Invalid configured validation policy")
    # Preserve existing editable fields, including unrelated clinical details.
    payload = deepcopy(original)
    payload.update(study_id=int(sid), host=BASE_URL + "/web/")
    for key, value in changes.items():
        if key == "clinical_details" and value:
            payload[key] = dict(payload.get(key, {}), **deepcopy(value))
        else:
            payload[key] = deepcopy(value)
    endpoint = settings["endpoint"]
    if scenario_id == "STUDY_011":
        missing_id = str(settings["nonexistent_case_id"])
        require_test_data(missing_id.isdecimal() and int(missing_id) > 0, "Configure a positive nonexistent_case_id")
        require_test_data(missing_id != str(settings["case_id"]), "Nonexistent case ID equals the valid case ID")
        endpoint = MARKETPLACE_API_URL + "/case/" + missing_id
        probe = checked_api_call(study_api.get,endpoint, allow_business_errors=True, params=settings["detail_params"], max_redirects=0)
        assert_validation_error(probe, settings["success_contract"])
        if probe.status == 200:
            assert not probe.json().get("content"), "Nonexistent case GET unexpectedly returned records"
        record_property("nonexistent_case_id", missing_id)
    if scenario_id == "STUDY_014":
        payload = {}  # Truly empty: no host, study_id or baseline fields.
    response = checked_api_call(study_api.put,endpoint, allow_business_errors=True, data=payload, max_redirects=0)
    record_property("actual_status_code", response.status)
    after = read_studies(study_api, settings)
    assert_expected_response(set(after), set(before), label=lambda: ("Study update changed case study membership"))
    for other_sid in before:
        if other_sid != sid:
            # State/custom_fields belong to the case and appear on every row.
            previous = {key: value for key, value in editable_state(before[other_sid]).items()
                        if key not in CASE_LEVEL_FIELDS}
            current = {key: value for key, value in editable_state(after[other_sid]).items()
                       if key not in CASE_LEVEL_FIELDS}
            assert_expected_response(current, previous, label=lambda: ("Study update changed another study's editable information"))
            for key in CASE_LEVEL_FIELDS:
                assert_expected_response(after[other_sid].get(key), after[sid].get(key), label=lambda: (f"Study rows disagree about case-level field {key}"))
    actual = editable_state(after[sid])
    if scenario_id in ("STUDY_011", "STUDY_014"):
        record_property("expected_status", "200 business envelope or 400/404/422")
        if scenario_id == "STUDY_011" or not is_success(response, settings["success_contract"]):
            if scenario_id == "STUDY_014":
                assert response.status != 404, "Empty request returned resource/route not found"
            assert_validation_error(response, settings["success_contract"])
        else:
            assert_success(response, settings["success_contract"])
        assert_expected_response(stable_studies(after), stable_studies(before), label=lambda: ("Request caused unintended case/study updates"))
    elif scenario_id in ("STUDY_012", "STUDY_013"):
        record_property("expected_status", "Configured validation policy: " + policy)
        accepted = is_success(response, settings["success_contract"])
        record_property("validation_outcome", "accepted" if accepted else "rejected")
        try:
            if accepted:
                assert_success(response, settings["success_contract"])
                assert_subset(actual, {key: value for key, value in payload.items() if key in STUDY_VALUES})
            else:
                assert response.status != 404, "Invalid field returned resource/route not found"
                assert_validation_error(response, settings["success_contract"])
                assert_expected_response(stable_studies(after), stable_studies(before), label=lambda: ("Rejected input changed persisted data"))
            assert policy == "observe" or accepted == (policy == "accept"), (
                f"API validation outcome differs from configured {policy} policy"
            )
        finally:
            # Accepted bad inputs must not contaminate subsequent scenarios.
            if actual != original:
                restore = dict(deepcopy(original), study_id=int(sid), host=BASE_URL + "/web/")
                assert_success(checked_api_call(study_api.put,settings["endpoint"], data=restore, max_redirects=0),
                               settings["success_contract"])
                restored = read_studies(study_api, settings)
                assert_expected_response({key: editable_state(row) for key, row in restored.items()}, {
                    key: editable_state(row) for key, row in before.items()
                }, label=lambda: ("Could not restore information after invalid-input scenario"))
    elif scenario_id == "STUDY_010":
        record_property("expected_status", "400/404/422 or HTTP 200 business error")
        assert_validation_error(response, settings["success_contract"])
        assert_expected_response(actual, original, label=lambda: ("Invalid study ID changed persisted information"))
    elif scenario_id == "STUDY_009":
        record_property("expected_status", "200 or input validation error")
        # No acceptance/rejection policy was specified: verify the observed result
        # and its persistence. A successful empty update may clear or be a no-op.
        body = response.json()
        envelope = body.get("response", {}) if isinstance(body, dict) else {}
        error = envelope.get("error") if isinstance(envelope, dict) else None
        accepted = (response.status == settings["success_contract"]["status_code"]
                    and type(error) is int and error == 0)
        if accepted:
            assert_success(response, settings["success_contract"])
            assert actual.get("clinical_details") in ({}, original["clinical_details"]), (
                "Empty clinical details produced unexpected persisted values"
            )
            preserved = {key: value for key, value in original.items() if key != "clinical_details"}
            assert_subset(actual, preserved)
        else:
            # A missing-resource response is not valid empty-object validation.
            assert response.status != 404, "Empty details request returned resource/route not found"
            assert_validation_error(response, settings["success_contract"])
            assert_expected_response(actual, original, label=lambda: ("Rejected empty details changed persisted information"))
        record_property("validation_outcome", "accepted" if accepted else "rejected")
    else:
        record_property("expected_status", settings["success_contract"]["status_code"])
        assert_success(response, settings["success_contract"])
        expected = {key: value for key, value in payload.items() if key in STUDY_VALUES}
        assert_subset(actual, expected)
    record_property("actual_result", "API response and persisted study information verified")
