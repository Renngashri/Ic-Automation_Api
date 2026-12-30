"""Resolve an On Hold case and verify its resumed state."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import requests
from dotenv import load_dotenv

with (Path(__file__).resolve().parents[1] / 'config.json').open(encoding='utf-8') as config_file:
    _config = json.load(config_file)
RESOLVE_CASE_CONFIG = _config['RESOLVE_CASE_CONFIG']
RESOLVE_CASE_SCENARIOS = _config['RESOLVE_CASE_SCENARIOS']
load_dotenv(Path(__file__).resolve().parents[1] / '.env')
from swagger_report import capture_response


def normalized_status(value):
    return ''.join(character for character in str(value).casefold() if character.isalnum())


def value_at_path(value, path):
    for key in path:
        value = value[key] if isinstance(value, dict) else value[int(key)]
    return value


def matching_case_records(body, case_id, case_number):
    config = RESOLVE_CASE_CONFIG
    matches = []

    def visit(value):
        if isinstance(value, dict):
            if (
                str(value.get(config['case_id_field'], '')) == str(case_id)
                or str(value.get(config['case_number_field'], '')) == str(case_number)
            ):
                matches.append(value)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(body)
    return matches


def on_hold_cases(body):
    config = RESOLVE_CASE_CONFIG['case_fields']
    candidates = {}

    def visit(value):
        if isinstance(value, dict):
            case_id = value.get(config['case_id_field'])
            case_number = value.get(config['case_number_field'])
            status = value.get(config['status_field'])
            if (
                case_id is not None
                and case_number is not None
                and str(case_id).isdigit()
                and str(case_number).isdigit()
                and (
                    not status
                    or normalized_status(status)
                    == normalized_status(RESOLVE_CASE_CONFIG['on_hold_status'])
                )
            ):
                candidates[(str(case_id), str(case_number))] = {
                    RESOLVE_CASE_CONFIG['case_id_field']: str(case_id),
                    RESOLVE_CASE_CONFIG['case_number_field']: str(case_number),
                    RESOLVE_CASE_CONFIG['status_field']: status,
                }
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(body)
    return list(candidates.values())


class ResolveCaseAPI:
    def __init__(self, session, token, report_item):
        self.session = session
        self.token = token.removeprefix('Bearer ').strip()
        self.report_item = report_item
        self.config = RESOLVE_CASE_CONFIG

    def request(self, backend, method, path, *, authenticated=True, **kwargs):
        api = self.config['apis'][backend]
        base_url = os.getenv(api['base_url_env'], '').strip()
        if not base_url:
            pytest.fail(f'Set {api["base_url_env"]} in the environment')
        headers = {'Accept': 'application/json'}
        if authenticated and self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        try:
            response = self.session.request(
                method,
                base_url.rstrip('/') + '/' + path.lstrip('/'),
                headers=headers,
                timeout=self.config['timeout_seconds'],
                allow_redirects=False,
                **kwargs,
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                f'Resolve Case {backend} transport failed ({type(exc).__name__})'
            ) from None
        if self.report_item is not None:
            capture_response(self.report_item, response, backend)
        return response

    @staticmethod
    def json_body(response, label):
        content_type = response.headers.get('Content-Type', '').casefold()
        if 'text/event-stream' in content_type:
            documents, data_lines = [], []
            for line in response.text.splitlines() + ['']:
                if not line:
                    if data_lines:
                        payload = '\n'.join(data_lines).strip()
                        data_lines = []
                        if payload and payload != '[DONE]':
                            try:
                                documents.append(json.loads(payload))
                            except ValueError:
                                pytest.fail(f'{label} returned an invalid JSON event')
                elif line.startswith('data:'):
                    data_lines.append(line[5:].lstrip())
            return documents
        try:
            body = response.json()
        except ValueError:
            pytest.fail(
                f'{label} returned HTTP {response.status_code} with '
                f'non-JSON content ({content_type or "unknown content type"})'
            )
        return body

    @staticmethod
    def response_message(body):
        if isinstance(body, dict):
            for key in ('message', 'Message', 'error_description', 'detail', 'error'):
                value = body.get(key)
                if isinstance(value, (str, int, float)) and str(value).strip():
                    return str(value).strip()
                if isinstance(value, dict):
                    nested = ResolveCaseAPI.response_message(value)
                    if nested:
                        return nested
            for key in ('response', 'data'):
                nested = ResolveCaseAPI.response_message(body.get(key))
                if nested:
                    return nested
        elif isinstance(body, list):
            for value in body:
                nested = ResolveCaseAPI.response_message(value)
                if nested:
                    return nested
        return ''

    def assert_success(self, response, label):
        body = self.json_body(response, label)
        message = self.response_message(body)
        assert response.status_code in self.config['success_statuses'], (
            f'{label} failed: HTTP {response.status_code}'
            + (f' — API message: {message}' if message else '')
        )
        envelope = body.get('response', body) if isinstance(body, dict) else body
        if isinstance(envelope, dict):
            assert envelope.get('error') not in (1, True, '1'), (
                f'{label} returned an API error'
                + (f': {message}' if message else '')
            )
            assert str(envelope.get('success')).casefold() != 'false', (
                f'{label} returned success=false'
                + (f': {message}' if message else '')
            )
        return body

    def resolve(self, case_numbers, comments):
        api = self.config['apis']['csharp']
        payload = {
            self.config['case_numbers_field']: [
                int(case_number) for case_number in case_numbers
            ],
            **self.config['update_payload'],
            self.config['comments_field']: comments,
        }
        return self.request(
            'csharp', api['update_method'], api['update_path'], json=payload
        )

    def assert_rejected(self, response, label, statuses=None):
        allowed_statuses = statuses or self.config['rejection_statuses']
        try:
            body = response.json()
        except ValueError:
            body = None
        message = self.response_message(body)
        assert response.status_code in allowed_statuses, (
            f'{label} returned unexpected HTTP {response.status_code}'
            + (f'; API message: {message}' if message else '')
        )
        if body is None:
            assert response.status_code >= 400, f'{label} did not return JSON'
            return None
        envelope = body.get('response', body) if isinstance(body, dict) else body
        rejected = response.status_code >= 400
        if isinstance(envelope, dict):
            rejected = rejected or (
                envelope.get('error') not in (None, 0, False, '0', '')
                or str(envelope.get('success')).casefold() == 'false'
            )
        assert rejected, (
            f'{label} was not rejected (HTTP {response.status_code})'
            + (f'; API message: {message}' if message else '')
        )
        return body

    def read_ready_to_assign(self, case_id, case_number):
        api = self.config['apis']['php']
        path = api['ready_to_assign_path'].format(
            center_id=self.config['center_id']
        )
        params = dict(api['ready_to_assign_params'])
        params[api['token_param']] = self.token
        params[api['correlation_id_param']] = str(uuid4())
        response = self.request(
            'php', api['ready_to_assign_method'], path,
            params=params
        )
        body = self.assert_success(response, 'Ready to Assign worklist read')
        rows = matching_case_records(body, case_id, case_number)
        assert rows, (
            'Resolved case was not found in the Ready to Assign worklist'
        )
        expected = normalized_status(self.config['ready_to_assign_status'])
        observed = {
            normalized_status(row[self.config['status_field']])
            for row in rows
            if self.config['status_field'] in row
        }
        assert not observed or expected in observed, (
            'Resolved case has an unexpected Ready to Assign status'
        )
        return rows

    def read_on_hold(self):
        api = self.config['apis']['php']
        path = api['on_hold_path'].format(
            user_id=self.config['on_hold_user_id']
        )
        params = dict(api['on_hold_params'])
        params[api['token_param']] = self.token
        params[api['correlation_id_param']] = str(uuid4())
        response = self.request(
            'php', api['on_hold_method'], path, params=params
        )
        body = self.assert_success(response, 'On Hold worklist read')
        return on_hold_cases(body)

    def read_case_id_from_case_number(self, case):
        config = self.config
        api = config['apis']['csharp']
        case_number = str(case[config['case_number_field']])
        worklist_case_id = str(case[config['case_id_field']])
        path = api['case_detail_path'].format(case_id=worklist_case_id)
        response = self.request(
            'csharp', api['case_detail_method'], path
        )
        body = self.assert_success(
            response, f'C# case detail GET for case number {case_number}'
        )
        try:
            details = value_at_path(body, api['case_detail_data_path'])
            case_id = str(value_at_path(details, api['case_detail_case_id_path']))
            returned_number = str(value_at_path(
                details, api['case_detail_case_number_path']
            ))
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            pytest.fail(
                f'C# case detail GET could not map case number {case_number} '
                f'to case_id ({type(exc).__name__})'
            )
        assert returned_number == case_number, (
            f'C# case detail GET mismatch: requested case number {case_number}, '
            f'API returned {returned_number}'
        )
        assert case_id == worklist_case_id, (
            f'C# case detail GET mismatch for case number {case_number}: '
            f'On Hold worklist returned case_id {worklist_case_id}, '
            f'GET returned {case_id}'
        )
        return {
            **case,
            config['case_id_field']: case_id,
            config['case_number_field']: returned_number,
        }

    def read_case_details(self, case_id, case_number):
        api = self.config['apis']['php']
        path = api['case_detail_path'].format(case_id=case_id)
        response = self.request(
            'php', api['case_detail_method'], path,
            params=api['case_detail_params']
        )
        body = self.assert_success(response, 'Resolved case detail read')
        rows = matching_case_records(body, case_id, case_number)
        assert rows, 'Resolved case was not found in the PHP case details'
        expected = normalized_status(self.config['ready_to_assign_status'])
        observed = {
            normalized_status(row[self.config['status_field']])
            for row in rows
            if self.config['status_field'] in row
        }
        assert expected in observed, (
            'Resolved case details do not show Ready to Assign status'
        )
        return rows


@pytest.fixture
def on_hold_case_pool(request):
    params = getattr(getattr(request.node, 'callspec', None), 'params', {})
    test_case_id = params.get('scenario')
    if test_case_id is None:
        test_case_id = {
            'test_resolve_case_details_after_success': 'RES_008',
            'test_resolve_multiple_on_hold_cases': 'RES_004',
            'test_resolve_invalid_case_number': 'RES_005',
            'test_resolve_missing_required_fields': 'RES_006',
            'test_resolve_without_authentication': 'RES_007',
        }.get(request.node.originalname)
    if test_case_id not in RESOLVE_CASE_SCENARIOS:
        pytest.fail(f'Could not determine Resolve Case test ID for {request.node.name}')
    add_scenario_properties(request, test_case_id)
    configured = RESOLVE_CASE_CONFIG.get('case_numbers_by_tc', {})
    required_ids = tuple(RESOLVE_CASE_SCENARIOS)
    if not isinstance(configured, dict):
        pytest.fail('RESOLVE_CASE_CONFIG.case_numbers_by_tc must be a JSON object')
    current_numbers = configured.get(test_case_id)
    if current_numbers in (None, '', []):
        count = 'two' if test_case_id == 'RES_004' else 'one'
        pytest.skip(
            f'Configure RESOLVE_CASE_CONFIG.case_numbers_by_tc.{test_case_id} '
            f'with {count} distinct On Hold case number(s)'
        )
    normalized = {}
    all_numbers = []
    for configured_test_case_id in required_ids:
        if configured_test_case_id not in configured or configured[configured_test_case_id] in (None, '', []):
            continue
        raw_numbers = configured[configured_test_case_id]
        numbers = raw_numbers if isinstance(raw_numbers, list) else [raw_numbers]
        if configured_test_case_id == 'RES_004' and len(numbers) != 2:
            pytest.fail('RESOLVE_CASE_CONFIG.case_numbers_by_tc.RES_004 must contain exactly two case numbers')
        if configured_test_case_id != 'RES_004' and len(numbers) != 1:
            pytest.fail(f'RESOLVE_CASE_CONFIG.case_numbers_by_tc.{configured_test_case_id} must contain exactly one case number')
        if any(isinstance(number, bool) or not str(number).isdigit() for number in numbers):
            pytest.fail(f'RESOLVE_CASE_CONFIG.case_numbers_by_tc.{configured_test_case_id} must contain numeric case numbers')
        normalized[configured_test_case_id] = [str(number) for number in numbers]
        all_numbers.extend(normalized[configured_test_case_id])
    if len(set(all_numbers)) != len(all_numbers):
        pytest.fail('Each Resolve Case test case requires a distinct case number')
    token = os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip()
    if not token:
        pytest.fail(
            f"Set {RESOLVE_CASE_CONFIG['token_env']} in the project .env or environment"
        )
    with requests.Session() as session:
        api = ResolveCaseAPI(session, token, request.node)
        available = api.read_on_hold()
        by_number = {
            str(case[RESOLVE_CASE_CONFIG['case_number_field']]): case
            for case in available
        }
        missing = [number for number in normalized[test_case_id] if number not in by_number]
        if missing:
            pytest.skip(
                f'{test_case_id} configured case number(s) are not currently in the '
                'PHP On Hold worklist: ' + ', '.join(missing)
            )
        selected = [
            api.read_case_id_from_case_number(by_number[number])
            for number in normalized[test_case_id]
        ]
    return {
        test_case_id: selected if test_case_id == 'RES_004' else selected[0]
    }


def resolve_configured_case(case, report_item, label):
    token = os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip()
    if not token:
        pytest.fail(
            f"Set {RESOLVE_CASE_CONFIG['token_env']} in the project .env or environment"
        )
    comments = os.getenv(RESOLVE_CASE_CONFIG['comments_env']) or RESOLVE_CASE_CONFIG['comments']
    assert comments.strip(), 'Configure a non-empty resolve comment'
    case_number = case[RESOLVE_CASE_CONFIG['case_number_field']]
    with requests.Session() as session:
        api = ResolveCaseAPI(session, token, report_item)
        response = api.resolve([case_number], comments)
        api.assert_success(response, label)
        return response


@pytest.mark.parametrize('scenario', ('RES_001', 'RES_002', 'RES_003'))
@pytest.mark.live
def test_resolve_on_hold_case(scenario, request, on_hold_case_pool):
    spec = RESOLVE_CASE_SCENARIOS[scenario]
    selected_case = on_hold_case_pool[scenario]
    request.node.user_properties.extend((
        ('TestCase ID', scenario),
        ('Test Scenario', spec['Test Scenario']),
        ('Preconditions', spec['Preconditions']),
        ('Test Steps', spec['Test Steps']),
        ('Expected Result', spec['Expected Result']),
        ('Priority', spec['Priority']),
        ('selected_case_ids', selected_case[RESOLVE_CASE_CONFIG['case_id_field']]),
        ('selected_case_numbers', selected_case[RESOLVE_CASE_CONFIG['case_number_field']]),
    ))
    response = resolve_configured_case(selected_case, request.node, 'C# resolve request')
    if scenario == 'RES_001':
        with requests.Session() as session:
            api = ResolveCaseAPI(
                session,
                os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip(),
                request.node,
            )
            api.assert_success(response, 'C# resolve request')
        return

    case_id = selected_case[RESOLVE_CASE_CONFIG['case_id_field']]
    case_number = selected_case[RESOLVE_CASE_CONFIG['case_number_field']]
    with requests.Session() as session:
        api = ResolveCaseAPI(
            session,
            os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip(),
            request.node,
        )
        api.assert_success(response, 'C# resolve request')
        if scenario == 'RES_002':
            remaining_on_hold = {
                (case[RESOLVE_CASE_CONFIG['case_id_field']],
                 case[RESOLVE_CASE_CONFIG['case_number_field']])
                for case in api.read_on_hold()
            }
            assert (case_id, case_number) not in remaining_on_hold, (
                f'PHP On Hold worklist still contains resolved case '
                f'{case_id}/{case_number}'
            )
        elif scenario == 'RES_003':
            api.read_ready_to_assign(case_id, case_number)


@pytest.mark.live
def test_resolve_case_details_after_success(request, on_hold_case_pool):
    scenario = 'RES_008'
    selected_case = on_hold_case_pool[scenario]
    case = {
        RESOLVE_CASE_CONFIG['case_id_field']: selected_case[RESOLVE_CASE_CONFIG['case_id_field']],
        RESOLVE_CASE_CONFIG['case_number_field']: selected_case[RESOLVE_CASE_CONFIG['case_number_field']],
    }
    add_scenario_properties(request, scenario, (case,))
    response = resolve_configured_case(selected_case, request.node, 'C# resolve request')
    with requests.Session() as session:
        api = ResolveCaseAPI(
            session,
            os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip(),
            request.node,
        )
        api.assert_success(response, 'C# resolve request')
        details = api.read_case_details(case['case_id'], case['case_number'])
        worklist = api.read_ready_to_assign(case['case_id'], case['case_number'])

    expected_status = normalized_status(
        RESOLVE_CASE_CONFIG['ready_to_assign_status']
    )
    for label, rows in (('case details', details), ('RTA worklist', worklist)):
        observed = {
            normalized_status(row[RESOLVE_CASE_CONFIG['status_field']])
            for row in rows
            if RESOLVE_CASE_CONFIG['status_field'] in row
        }
        assert expected_status in observed, (
            f'{label} status does not match the successful C# resolve result'
        )


def add_scenario_properties(request, scenario, cases=()):
    spec = RESOLVE_CASE_SCENARIOS[scenario]
    request.node.user_properties.extend((
        ('TestCase ID', scenario),
        ('Test Scenario', spec['Test Scenario']),
        ('Preconditions', spec['Preconditions']),
        ('Test Steps', spec['Test Steps']),
        ('Expected Result', spec['Expected Result']),
        ('Priority', spec['Priority']),
    ))
    if cases:
        request.node.user_properties.extend((
            ('selected_case_ids', ', '.join(
                case[RESOLVE_CASE_CONFIG['case_id_field']] for case in cases
            )),
            ('selected_case_numbers', ', '.join(
                case[RESOLVE_CASE_CONFIG['case_number_field']] for case in cases
            )),
        ))


def assert_cases_still_on_hold(api, cases, label):
    remaining = {
        (case[RESOLVE_CASE_CONFIG['case_id_field']],
         case[RESOLVE_CASE_CONFIG['case_number_field']])
        for case in api.read_on_hold()
    }
    missing = [
        f"{case[RESOLVE_CASE_CONFIG['case_id_field']]}/"
        f"{case[RESOLVE_CASE_CONFIG['case_number_field']]}"
        for case in cases
        if (
            case[RESOLVE_CASE_CONFIG['case_id_field']],
            case[RESOLVE_CASE_CONFIG['case_number_field']],
        ) not in remaining
    ]
    assert not missing, f'{label} changed On Hold case(s): ' + ', '.join(missing)


@pytest.mark.live
def test_resolve_multiple_on_hold_cases(request, on_hold_case_pool):
    scenario = 'RES_004'
    cases = on_hold_case_pool[scenario]
    add_scenario_properties(request, scenario, cases)
    token = os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip()
    if not token:
        pytest.fail(
            f"Set {RESOLVE_CASE_CONFIG['token_env']} in the project .env or environment"
        )
    comments = os.getenv(RESOLVE_CASE_CONFIG['comments_env']) or (
        RESOLVE_CASE_CONFIG['comments']
    )
    case_ids = [case[RESOLVE_CASE_CONFIG['case_id_field']] for case in cases]
    case_numbers = [
        case[RESOLVE_CASE_CONFIG['case_number_field']] for case in cases
    ]
    with requests.Session() as session:
        api = ResolveCaseAPI(session, token, request.node)
        response = api.resolve(case_numbers, comments)
        api.assert_success(response, 'C# multiple-case resolve request')
        for case_id, case_number in zip(case_ids, case_numbers):
            api.read_ready_to_assign(case_id, case_number)


@pytest.mark.live
def test_resolve_invalid_case_number(
    request, on_hold_case_pool
):
    scenario = 'RES_005'
    guard = on_hold_case_pool[scenario]
    add_scenario_properties(request, scenario, (guard,))
    token = os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip()
    if not token:
        pytest.fail(
            f"Set {RESOLVE_CASE_CONFIG['token_env']} in the project .env or environment"
        )
    comments = os.getenv(RESOLVE_CASE_CONFIG['comments_env']) or (
        RESOLVE_CASE_CONFIG['comments']
    )
    api_config = RESOLVE_CASE_CONFIG['apis']['csharp']
    with requests.Session() as session:
        api = ResolveCaseAPI(session, token, request.node)
        response = api.request(
            'csharp',
            api_config['update_method'],
            api_config['update_path'],
            json={
                RESOLVE_CASE_CONFIG['case_numbers_field']:
                    [RESOLVE_CASE_CONFIG['invalid_case_number']],
                **RESOLVE_CASE_CONFIG['update_payload'],
                RESOLVE_CASE_CONFIG['comments_field']: comments,
            },
        )
        api.assert_rejected(response, 'C# invalid case_number request')
        assert_cases_still_on_hold(api, [guard], 'C# invalid case_number request')


@pytest.mark.live
def test_resolve_missing_required_fields(
    request, on_hold_case_pool
):
    scenario = 'RES_006'
    guard = on_hold_case_pool[scenario]
    add_scenario_properties(request, scenario, (guard,))
    token = os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip()
    if not token:
        pytest.fail(
            f'Set {RESOLVE_CASE_CONFIG["token_env"]} in ~/ic-modules.env'
        )
    comments = os.getenv(RESOLVE_CASE_CONFIG['comments_env']) or (
        RESOLVE_CASE_CONFIG['comments']
    )
    api_config = RESOLVE_CASE_CONFIG['apis']['csharp']
    case_number = guard[RESOLVE_CASE_CONFIG['case_number_field']]
    with requests.Session() as session:
        api = ResolveCaseAPI(session, token, request.node)
        no_case_number = api.request(
            'csharp',
            api_config['update_method'],
            api_config['update_path'],
            json={
                **RESOLVE_CASE_CONFIG['update_payload'],
                RESOLVE_CASE_CONFIG['comments_field']: comments,
            },
        )
        api.assert_rejected(no_case_number, 'C# request missing case_number')
        no_status = api.request(
            'csharp',
            api_config['update_method'],
            api_config['update_path'],
            json={
                RESOLVE_CASE_CONFIG['case_numbers_field']: [int(case_number)],
                RESOLVE_CASE_CONFIG['comments_field']: comments,
            },
        )
        api.assert_rejected(no_status, 'C# request missing status')
        assert_cases_still_on_hold(api, [guard], 'C# missing required fields requests')


@pytest.mark.live
def test_resolve_without_authentication(
    request, on_hold_case_pool
):
    scenario = 'RES_007'
    case = on_hold_case_pool[scenario]
    add_scenario_properties(request, scenario, (case,))
    api_config = RESOLVE_CASE_CONFIG['apis']['csharp']
    case_number = case[RESOLVE_CASE_CONFIG['case_number_field']]
    comments = os.getenv(RESOLVE_CASE_CONFIG['comments_env']) or (
        RESOLVE_CASE_CONFIG['comments']
    )
    with requests.Session() as session:
        api = ResolveCaseAPI(
            session,
            os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip(),
            request.node,
        )
        response = api.request(
            'csharp',
            api_config['update_method'],
            api_config['update_path'],
            authenticated=False,
            json={
                RESOLVE_CASE_CONFIG['case_numbers_field']: [int(case_number)],
                **RESOLVE_CASE_CONFIG['update_payload'],
                RESOLVE_CASE_CONFIG['comments_field']: comments,
            },
        )
        api.assert_rejected(
            response,
            'C# resolve request without authentication',
            RESOLVE_CASE_CONFIG['unauthorized_statuses'],
        )
        assert_cases_still_on_hold(api, [case], 'C# unauthenticated resolve request')


# Offline resolve-case contract checks.
def test_resolve_case_config_and_worklist_matching():
    settings = RESOLVE_CASE_CONFIG
    assert tuple(settings['case_numbers_by_tc']) == tuple(RESOLVE_CASE_SCENARIOS)
    assert settings['apis']['csharp']['update_method'] == 'POST'
    assert settings['apis']['csharp']['update_path'] == '/roomsexceptionapi/Action/cases/update_hold_status'
    assert settings['update_payload']['status'] == 'unhold'
    assert settings['selection_count'] == 1
    assert settings['multiple_selection_count'] == 2
    assert settings['invalid_case_number'] > 0
    assert settings['apis']['php']['ready_to_assign_method'] == 'GET'
    assert settings['apis']['php']['ready_to_assign_path'] == '/case/imaging_center/readytoassign/{center_id}'
    assert settings['apis']['php']['on_hold_method'] == 'GET'
    assert settings['apis']['php']['on_hold_path'] == '/case/imaging_center/onhold/{user_id}'
    assert tuple(RESOLVE_CASE_SCENARIOS) == (
        'RES_001', 'RES_002', 'RES_003', 'RES_004',
        'RES_005', 'RES_006', 'RES_007', 'RES_008',
    )


def test_resolve_case_rta_worklist_verification(monkeypatch):
    settings = RESOLVE_CASE_CONFIG['apis']['php']
    monkeypatch.setenv(settings['base_url_env'], 'https://example.test')
    response = requests.Response()
    response.status_code = 200
    response._content = (
        b'{"content":[{"case_id":20232898,"case_number":2042109,'
        b'"case_status":"readytoassign"}]}'
    )
    session = SimpleNamespace(request=Mock(return_value=response))
    api = ResolveCaseAPI(session, 'offline-token', None)

    api.read_ready_to_assign('20232898', '2042109')


def test_resolve_case_details_verification(monkeypatch):
    settings = RESOLVE_CASE_CONFIG['apis']['php']
    monkeypatch.setenv(settings['base_url_env'], 'https://example.test')
    response = requests.Response()
    response.status_code = 200
    response._content = (
        b'{"content":{"case_id":20232898,"case_number":2042109,'
        b'"case_status":"readytoassign"}}'
    )
    session = SimpleNamespace(request=Mock(return_value=response))
    api = ResolveCaseAPI(session, 'offline-token', None)

    rows = api.read_case_details('20232898', '2042109')
    assert rows[0]['case_status'] == 'readytoassign'
