"""CLR_001–CLR_014: update and read back IC dashboard preferences.

Run from ic_modules:
    ../.venv/bin/python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_clear.py -v

Uses BASE_URL and BEARER_TOKEN from the existing IC configuration.
Scenario inputs are configured in CLEAR_CONFIG below (user 4159, type user, role ic).
Each test restores the complete settings snapshot captured before its update.
CLEAR_CONFIG["sorting"] controls the non-empty sorting setup. The supplied curl only
demonstrates empty sorting, so CLR_002 verifies the setup before clearing it.
CLR_006 updates column widths and verifies persistence through a separate API read.
CLR_010 checks the observed unsupported-role no-op, including unchanged settings.
CLR_012 covers both negative and nonnumeric widths and expects rejection.
All scenario inputs stay in this file.
"""

import json
import re
from contextlib import contextmanager
from copy import deepcopy

import pytest

pytestmark = pytest.mark.usefixtures("capture_swagger_http")

from input_data import BEARER_TOKEN, MARKETPLACE_API_URL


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




UPDATE_URL = MARKETPLACE_API_URL + "/user/update_dashbord_settings"
READ_URL = MARKETPLACE_API_URL + "/user/get_dashbord_settings"
UNASSIGNED = "Unassigned Cases"
CLEAR_CONFIG = {
    "user_id": 4159,
    "type": "user",
    "role": "ic",
    "sorting": [{"id": "case_number", "desc": True}],
    "invalid_user_id": 2147483647,
    "invalid_role": "invalid_role",
    "invalid_role_outcome": "ignored",
}


SUPPLIED_SETTINGS = {'Unassigned Cases': {'columnWidthResize': [{'columnId': 'state', 'columnWidth': 60},
                                            {'columnId': 'case_number', 'columnWidth': 78},
                                            {'columnId': 'instruction_lastcontent',
                                             'columnWidth': 182},
                                            {'columnId': 'prior_count', 'columnWidth': 70},
                                            {'columnId': 'created_at', 'columnWidth': 125},
                                            {'columnId': 'patent_id', 'columnWidth': 171},
                                            {'columnId': 'modality', 'columnWidth': 88},
                                            {'columnId': 'status', 'columnWidth': 140},
                                            {'columnId': 'study_date', 'columnWidth': 119},
                                            {'columnId': 'assession_number', 'columnWidth': 152},
                                            {'columnId': 'description', 'columnWidth': 284},
                                            {'columnId': 'patent_name', 'columnWidth': 121},
                                            {'columnId': 'location', 'columnWidth': 105},
                                            {'columnId': 'body_part', 'columnWidth': 155},
                                            {'columnId': 'filter_sub_specialties',
                                             'columnWidth': 248},
                                            {'columnId': 'radiologists_lists', 'columnWidth': 285},
                                            {'columnId': 'read_type', 'columnWidth': 107},
                                            {'columnId': '0', 'columnWidth': 38},
                                            {'columnId': 'filter_payment_type', 'columnWidth': 148},
                                            {'columnId': 'completed_date', 'columnWidth': 183},
                                            {'columnId': 'rad_display_name', 'columnWidth': 302},
                                            {'columnId': 'Urgency', 'columnWidth': 100},
                                            {'columnId': 'physician_name', 'columnWidth': 161},
                                            {'columnId': 'last_name', 'columnWidth': 155},
                                            {'columnId': 'first_name', 'columnWidth': 104}],
                      'sorting': [],
                      'column': {'status': 'Status',
                                 'created_at': 'Uploaded Time',
                                 'prior_count': 'Priors',
                                 'filter_sub_specialties': 'Speciality',
                                 'state': 'State',
                                 'case_number': 'Case #',
                                 'patent_id': 'MRN',
                                 'assession_number': 'Acc',
                                 'last_name': 'Pt Last Name',
                                 'first_name': 'Pt First Name',
                                 'patent_birthdate': 'DOB',
                                 'patent_agestring': 'Age',
                                 'patent_gender': 'Sex',
                                 'study_date': 'Study Date',
                                 'modality': 'Modality',
                                 'description': 'Study Description',
                                 'location': 'Location',
                                 'instruction_lastcontent': 'Instructions',
                                 'attachments': 'Docs'}},
 'Ready to Assign': {'columnWidthResize': [{'columnId': 'Urgency', 'columnWidth': 100},
                                           {'columnId': 'patent_id', 'columnWidth': 171},
                                           {'columnId': 'assession_number', 'columnWidth': 152},
                                           {'columnId': 'study_date', 'columnWidth': 119},
                                           {'columnId': 'instruction_lastcontent',
                                            'columnWidth': 182},
                                           {'columnId': 'description', 'columnWidth': 284},
                                           {'columnId': 'case_number', 'columnWidth': 78},
                                           {'columnId': 'prior_count', 'columnWidth': 70},
                                           {'columnId': 'patent_name', 'columnWidth': 121},
                                           {'columnId': 'patent_gender', 'columnWidth': 60},
                                           {'columnId': 'status', 'columnWidth': 140},
                                           {'columnId': 'attachments', 'columnWidth': 58},
                                           {'columnId': 'patent_agestring', 'columnWidth': 60},
                                           {'columnId': 'modality', 'columnWidth': 88},
                                           {'columnId': 'location', 'columnWidth': 105},
                                           {'columnId': 'case_tat', 'columnWidth': 88},
                                           {'columnId': 'state', 'columnWidth': 60},
                                           {'columnId': 'read_type', 'columnWidth': 85},
                                           {'columnId': 'body_part', 'columnWidth': 147},
                                           {'columnId': 'filter_sub_specialties',
                                            'columnWidth': 248},
                                           {'columnId': '0', 'columnWidth': 38},
                                           {'columnId': 'created_at', 'columnWidth': 125},
                                           {'columnId': 'radiologists_lists', 'columnWidth': 285},
                                           {'columnId': 'filter_payment_type', 'columnWidth': 148},
                                           {'columnId': 'physician_name', 'columnWidth': 161},
                                           {'columnId': 'last_name', 'columnWidth': 155},
                                           {'columnId': 'first_name', 'columnWidth': 104}],
                     'sorting': [],
                     'column': {'modality': 'Modality',
                                'description': 'Study Description',
                                'prior_count': 'Priors',
                                'status': 'Status',
                                'filter_sub_specialties': 'Speciality',
                                'series_count': 'Series',
                                'study_image_count': 'Images',
                                'created_at': 'Uploaded Time',
                                'assession_number': 'Acc',
                                'case_number': 'Case #',
                                'patent_id': 'MRN',
                                'body_part': 'Body part',
                                'last_name': 'Pt Last Name',
                                'filter_payment_type': 'Payment Type',
                                'first_name': 'Pt First Name',
                                'attachments': 'Docs',
                                'study_date': 'Study Date',
                                'patent_birthdate': 'DOB',
                                'patent_agestring': 'Age',
                                'instruction_lastcontent': 'Instructions',
                                'state': 'State',
                                'patent_gender': 'Sex',
                                'physician_name': 'Referring Physician',
                                'clinical_data': 'Clinical Details',
                                'location': 'Location',
                                'case_tat': 'Case TAT',
                                'insurance_details': 'Insurance Details'}},
 'Posted Cases': {'sorting': [],
                  'column': {'status': 'Status',
                             'body_part': 'Body part',
                             'prior_count': 'Priors',
                             'description': 'Study Description',
                             'case_number': 'Case #',
                             'due_date1': 'Due Date',
                             'due_date': 'Due in',
                             'created_at': 'Uploaded Time',
                             'posted_on': 'Assigned Date',
                             'study_date': 'Study Date',
                             'patent_birthdate': 'DOB',
                             'patent_id': 'MRN',
                             'last_name': 'Pt Last Name',
                             'first_name': 'Pt First Name',
                             'read_type': 'Read Type',
                             'clinical_data': 'Clinical Details',
                             'radiologists_lists': 'No. of Radiologists',
                             'filter_payment_type': 'Payment Type',
                             'attachments': 'Docs',
                             'overflow': 'Overflow',
                             'state': 'State',
                             'instruction_lastcontent': 'Instructions',
                             'patent_agestring': 'Age',
                             'assession_number': 'Acc',
                             'patent_gender': 'Sex',
                             'location': 'Location',
                             'case_tat': 'Case TAT',
                             'rad_tat': 'Rad TAT',
                             'series_count': 'Series',
                             'study_image_count': 'Images',
                             'physician_name': 'Referring Physician',
                             'speciality': 'Case Speciality',
                             'filter_sub_specialties': 'Speciality',
                             'insurance_details': 'Insurance Details',
                             'modality': 'Modality'},
                  'columnWidthResize': [{'columnId': 'prior_count', 'columnWidth': 70},
                                        {'columnId': 'Urgency', 'columnWidth': 100},
                                        {'columnId': 'patent_id', 'columnWidth': 231},
                                        {'columnId': 'assession_number', 'columnWidth': 152},
                                        {'columnId': 'study_date', 'columnWidth': 119},
                                        {'columnId': 'instruction_lastcontent', 'columnWidth': 165},
                                        {'columnId': 'description', 'columnWidth': 284},
                                        {'columnId': 'patent_name', 'columnWidth': 121},
                                        {'columnId': 'location', 'columnWidth': 105},
                                        {'columnId': 'radiologists_lists', 'columnWidth': 285},
                                        {'columnId': 'body_part', 'columnWidth': 147},
                                        {'columnId': 'filter_sub_specialties', 'columnWidth': 180},
                                        {'columnId': 'created_at', 'columnWidth': 125},
                                        {'columnId': 'status', 'columnWidth': 140},
                                        {'columnId': 'read_type', 'columnWidth': 107},
                                        {'columnId': '0', 'columnWidth': 38},
                                        {'columnId': 'filter_payment_type', 'columnWidth': 148},
                                        {'columnId': 'case_number', 'columnWidth': 78},
                                        {'columnId': 'patent_agestring', 'columnWidth': 60},
                                        {'columnId': 'physician_name', 'columnWidth': 161}]},
 'In-Progress Cases': {'sorting': [],
                       'column': {'read_type': 'Read Type',
                                  'status': 'Status',
                                  'case_number': 'Case #',
                                  'due_date': 'Due in',
                                  'study_date': 'Study Date',
                                  'created_at': 'Uploaded Time',
                                  'patent_id': 'MRN',
                                  'prior_count': 'Priors',
                                  'instruction_lastcontent': 'Instructions',
                                  'rad_display_name': 'Radiologist Name',
                                  'posted_on': 'Assigned Date',
                                  'due_date1': 'Due Date',
                                  'filter_payment_type': 'Payment Type',
                                  'patent_gender': 'Sex',
                                  'patent_agestring': 'Age',
                                  'description': 'Study Description',
                                  'series_count': 'Series',
                                  'study_image_count': 'Images',
                                  'assession_number': 'Acc',
                                  'modality': 'Modality',
                                  'location': 'Location',
                                  'case_tat': 'Case TAT',
                                  'rad_tat': 'Rad TAT',
                                  'physician_name': 'Referring Physician',
                                  'clinical_data': 'Clinical Details',
                                  'speciality': 'Case Speciality',
                                  'attachments': 'Docs',
                                  'filter_sub_specialties': 'Speciality',
                                  'body_part': 'Body part',
                                  'state': 'State',
                                  'insurance_details': 'Insurance Details',
                                  'last_name': 'Pt Last Name',
                                  'first_name': 'Pt First Name',
                                  'patent_birthdate': 'DOB'},
                       'columnWidthResize': [{'columnId': 'location', 'columnWidth': 105},
                                             {'columnId': 'description', 'columnWidth': 284},
                                             {'columnId': 'read_type', 'columnWidth': 107},
                                             {'columnId': 'assession_number', 'columnWidth': 152},
                                             {'columnId': 'patent_id', 'columnWidth': 171},
                                             {'columnId': 'patent_name', 'columnWidth': 121},
                                             {'columnId': 'study_date', 'columnWidth': 119},
                                             {'columnId': 'instruction_lastcontent',
                                              'columnWidth': 182},
                                             {'columnId': 'status', 'columnWidth': 140},
                                             {'columnId': 'body_part', 'columnWidth': 63},
                                             {'columnId': 'filter_sub_specialties',
                                              'columnWidth': 684},
                                             {'columnId': 'radiologists_lists', 'columnWidth': 285},
                                             {'columnId': 'created_at', 'columnWidth': 125},
                                             {'columnId': 'Urgency', 'columnWidth': 100},
                                             {'columnId': '0', 'columnWidth': 38},
                                             {'columnId': 'filter_payment_type',
                                              'columnWidth': 148},
                                             {'columnId': 'rad_display_name', 'columnWidth': 302},
                                             {'columnId': 'physician_name', 'columnWidth': 161}]},
 'Completed Cases': {'sorting': [],
                     'column': {'filter_payment_type': 'Payment Type',
                                'read_type': 'Read Type',
                                'status': 'Status',
                                'instruction_lastcontent': 'Instructions',
                                'case_number': 'Case #',
                                'state': 'State',
                                'completed_date': 'Reported Date',
                                'patent_birthdate': 'DOB',
                                'attachments': 'Docs',
                                'rad_display_name': 'Radiologist Name',
                                'patent_id': 'MRN',
                                'description': 'Study Description',
                                'modality': 'Modality',
                                'assession_number': 'Acc',
                                'study_date': 'Study Date',
                                'case_tat': 'Case TAT',
                                'rad_tat': 'Rad TAT',
                                'patent_gender': 'Sex',
                                'patent_agestring': 'Age',
                                'location': 'Location',
                                'series_count': 'Series',
                                'study_image_count': 'Images',
                                'clinical_data': 'Clinical Details',
                                'speciality': 'Case Speciality',
                                'created_at': 'Uploaded Time',
                                'filter_sub_specialties': 'Speciality',
                                'body_part': 'Body part',
                                'insurance_details': 'Insurance Details',
                                'last_name': 'Pt Last Name',
                                'first_name': 'Pt First Name'},
                     'columnWidthResize': [{'columnId': 'patent_name', 'columnWidth': 121},
                                           {'columnId': 'case_tat', 'columnWidth': 80},
                                           {'columnId': 'completed_date', 'columnWidth': 183},
                                           {'columnId': 'rad_display_name', 'columnWidth': 303},
                                           {'columnId': 'instruction_lastcontent',
                                            'columnWidth': 182},
                                           {'columnId': 'description', 'columnWidth': 284},
                                           {'columnId': 'location', 'columnWidth': 229},
                                           {'columnId': 'created_at', 'columnWidth': 125},
                                           {'columnId': 'patent_id', 'columnWidth': 231},
                                           {'columnId': 'assession_number', 'columnWidth': 152},
                                           {'columnId': 'study_date', 'columnWidth': 119},
                                           {'columnId': 'body_part', 'columnWidth': 63},
                                           {'columnId': 'filter_sub_specialties',
                                            'columnWidth': 180},
                                           {'columnId': '0', 'columnWidth': 38},
                                           {'columnId': 'filter_payment_type', 'columnWidth': 148},
                                           {'columnId': 'read_type', 'columnWidth': 107},
                                           {'columnId': 'status', 'columnWidth': 125},
                                           {'columnId': 'Urgency', 'columnWidth': 100},
                                           {'columnId': 'physician_name', 'columnWidth': 161}]}}


def success_body(response, label):
    assert response.status == 200, f"{label}: expected HTTP 200, got {response.status}"
    assert "json" in response.headers.get("content-type", "").lower(), (
        f"{label}: expected a JSON response"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{label}: invalid JSON response", pytrace=False)
    assert isinstance(body, dict), f"{label}: expected an object"
    envelope = body.get("response")
    assert isinstance(envelope, dict) and "error" in envelope, (
        f"{label}: missing response.error success contract"
    )
    for item in (body, envelope):
        assert item.get("error") in (None, False, 0, "0", ""), (
            f"{label}: API reported an application error"
        )
        assert item.get("success") not in (False, 0, "0", "false"), (
            f"{label}: API reported success=false"
        )
        assert str(item.get("status", "")).lower() not in ("error", "failed", "failure"), (
            f"{label}: API reported a failure status"
        )
    assert_success_body(body, "success_body")
    return body


def decode_settings(body):
    """Accept a settings object, JSON-encoded settings, or a single user row.

    Fail on an unknown/ambiguous response instead of treating an empty object
    as the original preferences and overwriting the account's settings.
    """
    value = body.get("content")
    for _ in range(8):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pytest.fail("Dashboard settings contain invalid JSON", pytrace=False)
        elif isinstance(value, list) and len(value) == 1:
            value = value[0]
        elif isinstance(value, dict):
            if UNASSIGNED in value:
                assert isinstance(value[UNASSIGNED], dict), (
                    "Unassigned dashboard settings must be an object"
                )
                return deepcopy(value)
            keys = [key for key in ("dashboard_settings", "dashbord_settings") if key in value]
            assert len(keys) == 1, "Dashboard response has no unambiguous settings object"
            value = value[keys[0]]
        else:
            pytest.fail("Dashboard response has no existing Unassigned settings", pytrace=False)
    pytest.fail("Dashboard response nesting is unsupported", pytrace=False)


@pytest.fixture(scope="module")
def clear_api(playwright):
    if not BEARER_TOKEN.strip():
        pytest.skip("Set BEARER_TOKEN in ic_modules/.env")
    token = BEARER_TOKEN.strip()
    if not token.lower().startswith("bearer "):
        token = "Bearer " + token
    context = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json", "Authorization": token},
        timeout=30000,
    )
    try:
        yield context
    finally:
        context.dispose()


@contextmanager
def dashboard_snapshot(clear_api, identity):
    identity = deepcopy(identity)
    user_id = str(identity["user_id"]).strip()
    assert user_id.isdecimal() and int(user_id) > 0, "Dashboard user_id must be a positive ID"
    identity["user_id"] = int(user_id)

    def read():
        response = checked_api_call(clear_api.post,READ_URL, data=identity, max_redirects=0)
        return decode_settings(success_body(response, "Read dashboard settings"))

    def write(settings):
        payload = dict(identity, dashboard_settings=deepcopy(settings))
        response = checked_api_call(clear_api.post,UPDATE_URL, data=payload, max_redirects=0)
        success_body(response, "Update dashboard settings")
        return response.status

    original = read()
    state = {"original": original, "read": read, "write": write,
             "identity": identity, "dirty": False}
    try:
        yield state
    finally:
        if state["dirty"]:
            write(original)
            assert_expected_response(read(), original, label=lambda: ("Dashboard settings were not fully restored"))


@pytest.fixture
def clear_settings(clear_api):
    identity = {key: CLEAR_CONFIG[key] for key in ("user_id", "type", "role")}
    with dashboard_snapshot(clear_api, identity) as state:
        yield state


def save_and_verify(state, changes, record_property, expected_result):
    record_property("expected_status", 200)
    record_property("expected_result", expected_result)
    settings = deepcopy(state["original"])
    for tab, fields in changes.items():
        if not isinstance(settings.get(tab), dict):
            settings[tab] = {}
        settings[tab].update(deepcopy(fields))
    # Register restoration before a request that could succeed server-side but
    # fail locally, e.g. while decoding its response.
    state["dirty"] = True
    status = state["write"](settings)
    record_property("actual_status_code", status)
    actual = state["read"]()
    for tab, fields in changes.items():
        assert tab in actual, f"Saved settings are missing tab {tab}"
        for field, expected in fields.items():
            assert field in actual[tab], f"{tab}: saved settings are missing {field}"
            assert_expected_response(actual[tab][field], expected, label=lambda: (f"{tab}.{field}: expected {expected!r}, got {actual[tab][field]!r}"))


@pytest.fixture
def supplied_settings():
    return deepcopy(SUPPLIED_SETTINGS)


def test_CLR_001_update_dashboard_settings_with_valid_data(
    clear_settings, supplied_settings, record_property,
):
    save_and_verify(clear_settings, {UNASSIGNED: supplied_settings[UNASSIGNED]},
                    record_property, "Settings saved successfully")


def test_CLR_002_clear_unassigned_column_sorting(clear_settings, record_property):
    sorting = deepcopy(CLEAR_CONFIG["sorting"])
    assert isinstance(sorting, list) and sorting, "CLEAR_CONFIG sorting must be a non-empty list"
    save_and_verify(clear_settings, {UNASSIGNED: {"sorting": sorting}},
                    record_property, "Sorting applied before clearing")
    save_and_verify(clear_settings, {UNASSIGNED: {"sorting": []}},
                    record_property, "Sorting preferences cleared")


def test_CLR_003_update_unassigned_column_widths(
    clear_settings, supplied_settings, record_property,
):
    widths = deepcopy(supplied_settings[UNASSIGNED]["columnWidthResize"])
    current = clear_settings["original"][UNASSIGNED].get("columnWidthResize")
    # Ensure this exercises a change even if the sample widths are already saved.
    if current == widths:
        widths[0]["columnWidth"] += 10
    save_and_verify(clear_settings, {UNASSIGNED: {"columnWidthResize": widths}},
                    record_property, "Updated widths saved correctly")


def test_CLR_004_update_unassigned_column_configuration(
    clear_settings, supplied_settings, record_property,
):
    columns = deepcopy(supplied_settings[UNASSIGNED]["column"])
    if clear_settings["original"][UNASSIGNED].get("column") == columns:
        columns.pop("attachments")
    save_and_verify(clear_settings, {UNASSIGNED: {"column": columns}},
                    record_property, "Column preferences saved correctly")


def test_CLR_005_update_multiple_worklist_settings(
    clear_settings, supplied_settings, record_property,
):
    save_and_verify(clear_settings, supplied_settings, record_property,
                    "Settings saved for all five supplied worklist tabs")


def changed_widths(state, supplied_settings):
    widths = deepcopy(state["original"][UNASSIGNED].get("columnWidthResize"))
    if not widths:
        widths = deepcopy(supplied_settings[UNASSIGNED]["columnWidthResize"])
    assert isinstance(widths, list) and isinstance(widths[0], dict), (
        "Expected columnWidthResize to contain column width objects"
    )
    widths[0]["columnWidth"] += 10
    return widths


def test_CLR_006_settings_persist_after_api_readback(
    clear_settings, supplied_settings, record_property,
):
    widths = changed_widths(clear_settings, supplied_settings)
    save_and_verify(clear_settings, {UNASSIGNED: {"columnWidthResize": widths}},
                    record_property, "Saved settings persist after a separate API read")
    persisted_settings = clear_settings["read"]()
    assert_expected_response(
        persisted_settings[UNASSIGNED]["columnWidthResize"],
        widths,
        label=lambda: ("Dashboard settings API did not return the saved column widths"),
    )


def test_CLR_007_clear_already_cleared_settings(clear_settings, record_property):
    save_and_verify(clear_settings, {UNASSIGNED: {"sorting": []}},
                    record_property, "Sorting initially cleared")
    before = clear_settings["read"]()
    status = clear_settings["write"](before)
    record_property("actual_status_code", status)
    record_property("expected_result", "Repeated clear leaves all dashboard settings unchanged")
    assert_expected_response(clear_settings["read"](), before, label=lambda: ("Submitting already cleared settings unexpectedly changed dashboard preferences"))


def assert_validation_response(response, field_pattern):
    """Require validation, excluding authentication failures and server crashes."""
    assert response.status in (200, 400, 404, 422), (
        f"Expected validation HTTP 400/404/422 or a legacy HTTP 200 error; got {response.status}"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail("Expected a JSON validation response", pytrace=False)
    assert isinstance(body, dict) and body, "Expected a non-empty validation error object"
    explicit_error = False
    messages = []

    def collect(value):
        nonlocal explicit_error
        if isinstance(value, dict):
            explicit_error = explicit_error or (
                "error" in value and value["error"] not in (None, False, 0, "0", "")
            ) or value.get("success") in (False, 0, "0", "false")
            for key, child in value.items():
                if key.lower() in ("message", "sys_msg", "detail", "title", "error", "errors"):
                    messages.append(json.dumps(child, ensure_ascii=False))
                if isinstance(child, (dict, list)):
                    collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(body)
    diagnostic = " ".join(messages)
    assert response.status != 200 or explicit_error, (
        "Invalid input returned HTTP 200 without an explicit application error"
    )
    assert re.search(field_pattern, diagnostic, re.I), (
        "Validation response did not identify the invalid or missing input"
    )


def submit_invalid_settings(api, state, supplied_settings, overrides, record_property):
    settings = deepcopy(state["original"])
    settings[UNASSIGNED]["columnWidthResize"] = changed_widths(state, supplied_settings)
    payload = dict(state["identity"], dashboard_settings=settings)
    payload.update(overrides)
    if payload.get("user_id") is None:
        payload.pop("user_id", None)
    # Restore the valid account if the endpoint incorrectly defaults to it.
    state["dirty"] = True
    response = checked_api_call(api.post,UPDATE_URL, allow_business_errors=True, data=payload, max_redirects=0)
    record_property("actual_status_code", response.status)
    assert_expected_response(state["read"](), state["original"], label=lambda: ("Invalid dashboard update changed the valid IC account's settings"))
    return response


def test_CLR_008_missing_user_id_returns_validation(
    clear_api, clear_settings, supplied_settings, record_property,
):
    record_property("expected_status", "400/404/422 or 200 with validation error")
    record_property("expected_result", "Missing user_id is rejected without changing settings")
    response = submit_invalid_settings(clear_api, clear_settings, supplied_settings,
                                       {"user_id": None}, record_property)
    assert_validation_response(response, r"user[\s_-]*id|\buser\b")


def test_CLR_009_nonexistent_user_id_returns_validation(
    clear_api, clear_settings, supplied_settings, record_property,
):
    invalid_id = str(CLEAR_CONFIG["invalid_user_id"]).strip()
    assert invalid_id.isdecimal() and int(invalid_id) > 0, (
        "CLEAR_CONFIG invalid_user_id must be a confirmed nonexistent positive ID"
    )
    assert int(invalid_id) != clear_settings["identity"]["user_id"], (
        "CLEAR_CONFIG invalid_user_id must differ from the valid account"
    )
    record_property("expected_status", "400/404/422 or 200 with validation error")
    record_property("expected_result", "Nonexistent user is rejected without changing valid settings")
    response = submit_invalid_settings(clear_api, clear_settings, supplied_settings,
                                       {"user_id": int(invalid_id)}, record_property)
    assert_validation_response(response, r"\buser\b|user_id|not[\s_-]*found|does not exist")


def test_CLR_010_invalid_role_follows_validation_contract(
    clear_api, clear_settings, record_property,
):
    role = CLEAR_CONFIG["invalid_role"].strip()
    assert role and role.lower() not in ("ic", "admin", "rad", "radiologist"), (
        "Configure an unsupported CLEAR_CONFIG invalid_role"
    )
    outcome = CLEAR_CONFIG["invalid_role_outcome"].strip().lower()
    assert outcome in ("rejected", "ignored"), (
        "CLEAR_CONFIG invalid_role_outcome must be rejected or ignored"
    )
    record_property("expected_status", "200" if outcome == "ignored" else
                    "400/404/422 or 200 with validation error")
    record_property("expected_result", f"Unsupported role is {outcome}; IC settings stay unchanged")
    payload = dict(
        clear_settings["identity"],
        dashboard_settings=deepcopy(clear_settings["original"]),
        role=role,
    )
    response = submit_unchanged_update(clear_api, clear_settings, payload, record_property)
    if outcome == "ignored":
        success_body(response, "Unsupported role no-op")
    else:
        assert_validation_response(response, r"\brole\b")


def submit_unchanged_update(api, state, payload, record_property):
    """Register cleanup before sending even a request expected to be rejected."""
    state["dirty"] = True
    response = checked_api_call(api.post,UPDATE_URL, allow_business_errors=True, data=payload, max_redirects=0)
    record_property("actual_status_code", response.status)
    actual = state["read"]()
    if actual != state["original"]:
        changed_tabs = sorted(
            tab for tab in set(actual) | set(state["original"])
            if actual.get(tab) != state["original"].get(tab)
        )
        pytest.fail(
            "Request unexpectedly changed dashboard settings for tabs: "
            + ", ".join(changed_tabs), pytrace=False,
        )
    return response


def test_CLR_011_missing_dashboard_settings_returns_validation(
    clear_api, clear_settings, record_property,
):
    record_property("expected_status", "400/404/422 or 200 with validation error")
    record_property("expected_result", "Missing dashboard_settings is rejected; preferences unchanged")
    # The field is absent, rather than supplied as null or an empty object.
    payload = deepcopy(clear_settings["identity"])
    response = submit_unchanged_update(clear_api, clear_settings, payload, record_property)
    assert_validation_response(response, r"dashboard|dashbord|\bsettings\b")


@pytest.mark.parametrize("invalid_width", [
    pytest.param(-10, id="negative"),
    pytest.param("not-a-number", id="nonnumeric"),
])
def test_CLR_012_invalid_column_width_returns_validation(
    clear_api, clear_settings, supplied_settings, record_property, invalid_width,
):
    record_property("expected_status", "400/404/422 or 200 with validation error")
    record_property("expected_result", "Invalid columnWidth is rejected; preferences unchanged")
    settings = deepcopy(clear_settings["original"])
    widths = changed_widths(clear_settings, supplied_settings)
    widths[0]["columnWidth"] = invalid_width
    settings[UNASSIGNED]["columnWidthResize"] = widths
    payload = dict(clear_settings["identity"], dashboard_settings=settings)
    response = submit_unchanged_update(clear_api, clear_settings, payload, record_property)
    assert_validation_response(response, r"width|column|positive|numeric|number")


def test_CLR_013_string_dashboard_settings_returns_validation(
    clear_api, clear_settings, record_property,
):
    record_property("expected_status", "400/404/422 or 200 with validation error")
    record_property("expected_result", "String dashboard_settings is rejected; preferences unchanged")
    payload = dict(clear_settings["identity"], dashboard_settings="invalid-dashboard-settings")
    response = submit_unchanged_update(clear_api, clear_settings, payload, record_property)
    assert_validation_response(response, r"dashboard|dashbord|settings|object|structure")


def test_CLR_014_update_settings_without_authentication_is_denied(
    playwright, clear_settings, supplied_settings, record_property,
):
    record_property("expected_status", "401 or 403")
    record_property("expected_result", "Unauthenticated update denied; preferences unchanged")
    settings = deepcopy(clear_settings["original"])
    settings[UNASSIGNED]["columnWidthResize"] = changed_widths(clear_settings, supplied_settings)
    payload = dict(clear_settings["identity"], dashboard_settings=settings)
    # An isolated context has neither the bearer header nor authenticated cookies.
    anonymous = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"}, timeout=30000,
    )
    try:
        response = submit_unchanged_update(anonymous, clear_settings, payload, record_property)
        assert response.status in (401, 403), (
            f"Unauthenticated dashboard update must be denied; got HTTP {response.status}"
        )
    finally:
        anonymous.dispose()
