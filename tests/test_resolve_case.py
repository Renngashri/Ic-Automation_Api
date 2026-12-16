"""Resolve an On Hold case and verify its resumed state."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

with (Path(__file__).resolve().parents[1] / 'config.json').open(encoding='utf-8') as config_file:
    _config = json.load(config_file)
RESOLVE_CASE_CONFIG = _config['RESOLVE_CASE_CONFIG']
RESOLVE_CASE_SCENARIOS = _config['RESOLVE_CASE_SCENARIOS']
UNASSIGN_CONFIG = _config['UNASSIGN_CONFIG']
CONTROLLED_RESOLVE_CASES = _config['LIVE_CASE_INPUTS'].get('resolve') or []
from swagger_report import capture_response
from test_unassign_case import UnassignBrowserSession


def normalized_status(value):
    return ''.join(character for character in str(value).casefold() if character.isalnum())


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


def on_hold_cases(rows):
    config = RESOLVE_CASE_CONFIG['dashboard']
    candidates = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        case_id = row.get(config['case_id_field'])
        case_number = row.get(config['case_number_field'])
        status = row.get(config['status_field'])
        if (
            case_id is not None
            and case_number is not None
            and str(case_id).isdigit()
            and str(case_number).isdigit()
            and normalized_status(status)
            == normalized_status(RESOLVE_CASE_CONFIG['on_hold_status'])
        ):
            candidates[(str(case_id), str(case_number))] = {
                config['case_id_field']: str(case_id),
                config['case_number_field']: str(case_number),
                config['status_field']: status,
            }
    return list(candidates.values())


def select_cases(candidates, count, chooser=None):
    """Return the first explicit candidates; chooser is retained only for legacy callers."""
    assert 0 < count <= len(candidates), (
        f'Requested {count} On Hold case(s), but only {len(candidates)} are available'
    )
    return candidates[:count]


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
        try:
            body = response.json()
        except ValueError:
            pytest.fail(f'{label} did not return JSON')
        return body

    def assert_success(self, response, label):
        assert response.status_code in self.config['success_statuses'], (
            f'{label} returned HTTP {response.status_code}'
        )
        body = self.json_body(response, label)
        envelope = body.get('response', body) if isinstance(body, dict) else body
        if isinstance(envelope, dict):
            assert envelope.get('error') not in (1, True, '1'), (
                f'{label} returned an application error'
            )
            assert str(envelope.get('success')).casefold() != 'false', (
                f'{label} returned success=false'
            )
        return body

    def resolve(self, case_numbers, comments):
        api = self.config['apis']['csharp']
        payload = {
            self.config['case_numbers_field']: [
                int(case_number) for case_number in case_numbers
            ],
            **self.config['update_payload'],
            'comments': comments,
        }
        return self.request(
            'csharp', api['update_method'], api['update_path'], json=payload
        )

    def assert_rejected(self, response, label, statuses=None):
        allowed_statuses = statuses or self.config['rejection_statuses']
        assert response.status_code in allowed_statuses, (
            f'{label} returned unexpected HTTP {response.status_code}'
        )
        try:
            body = response.json()
        except ValueError:
            assert response.status_code >= 400, f'{label} did not return JSON'
            return None
        envelope = body.get('response', body) if isinstance(body, dict) else body
        rejected = response.status_code >= 400
        if isinstance(envelope, dict):
            rejected = rejected or (
                envelope.get('error') not in (None, 0, False, '0', '')
                or str(envelope.get('success')).casefold() == 'false'
            )
        assert rejected, f'{label} did not indicate rejection'
        return body

    def read_ready_to_assign(self, case_id, case_number):
        api = self.config['apis']['php']
        path = api['ready_to_assign_path'].format(
            center_id=self.config['center_id']
        )
        response = self.request(
            'php', api['ready_to_assign_method'], path,
            params=api['ready_to_assign_params']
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


@pytest.fixture(scope='module')
def on_hold_dashboard(request):
    playwright = pytest.importorskip(
        'playwright.sync_api',
        reason='Install requirements-unassign-ui.txt and Chromium',
    )
    with playwright.sync_playwright() as driver:
        session = UnassignBrowserSession(
            driver, UNASSIGN_CONFIG['ui'], playwright.Error
        )
        try:
            ui = session.get()
            wait_for_on_hold_dashboard(ui.page)
            yield ui.page
        finally:
            session.close()


def read_on_hold_dashboard(page):
    dashboard = RESOLVE_CASE_CONFIG['dashboard']
    return page.evaluate('''fields => {
        const api = angular.element(document.body).injector()
            .get('$rootScope').gridApi;
        const rows = [];
        api.forEachNodeAfterFilterAndSort(node => {
            if (!node.data) return;
            rows.push({
                [fields.case_id]: node.data[fields.case_id],
                [fields.case_number]: node.data[fields.case_number],
                [fields.status]: node.data[fields.status]
            });
        });
        return rows;
    }''', {
        'case_id': dashboard['case_id_field'],
        'case_number': dashboard['case_number_field'],
        'status': dashboard['status_field'],
    })


def wait_for_on_hold_dashboard(page):
    selector = RESOLVE_CASE_CONFIG['dashboard']['on_hold_tab_selector']
    page.locator(selector).click()
    page.wait_for_function('''() => {
        try {
            const root = angular.element(document.body).injector()
                .get('$rootScope');
            const scope = angular.element(document.querySelector(
                '#idForCallAngularFunctionNHP'
            )).scope();
            return !!root.gridApi && !root.gridApi.isDestroyed()
                && scope.isLoading === false;
        } catch (_) {
            return false;
        }
    }''')


@pytest.fixture(scope='module')
def on_hold_case_pool(on_hold_dashboard):
    if not isinstance(CONTROLLED_RESOLVE_CASES, list) or not CONTROLLED_RESOLVE_CASES:
        pytest.skip('Configure LIVE_CASE_INPUTS.resolve with explicit case_id/case_number pairs')

    selected = CONTROLLED_RESOLVE_CASES
    single_count = RESOLVE_CASE_CONFIG['selection_count']
    multiple_count = RESOLVE_CASE_CONFIG['multiple_selection_count']
    required = single_count + multiple_count + 2
    if len(selected) < required:
        pytest.skip(
            f'LIVE_CASE_INPUTS.resolve needs at least {required} explicit On Hold cases; '
            f'found {len(selected)}'
        )
    multiple_start = single_count
    guard_index = multiple_start + multiple_count
    return {
        'shared': selected[:single_count],
        'multiple': selected[multiple_start:guard_index],
        'invalid_guard': selected[guard_index],
        'missing_fields_guard': selected[guard_index],
        'unauthorized': selected[guard_index + 1],
    }


@pytest.fixture(scope='module')
def resolved_on_hold_case(on_hold_case_pool):
    token = os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip()
    if not token:
        pytest.fail(
            f'Set {RESOLVE_CASE_CONFIG["token_env"]} in ~/ic-modules.env'
        )

    comments = os.getenv(RESOLVE_CASE_CONFIG['comments_env']) or (
        RESOLVE_CASE_CONFIG['comments']
    )
    assert comments.strip(), 'Configure a non-empty resolve comment'
    with requests.Session() as session:
        api = ResolveCaseAPI(session, token, None)
        selected_case = on_hold_case_pool['shared'][0]
        response = api.resolve(
            [selected_case[RESOLVE_CASE_CONFIG['case_number_field']]],
            comments,
        )
        return {
            'case_id': selected_case[RESOLVE_CASE_CONFIG['case_id_field']],
            'case_number': selected_case[RESOLVE_CASE_CONFIG['case_number_field']],
            'response': response,
        }


@pytest.mark.parametrize('scenario', ('RES_001', 'RES_002', 'RES_003'))
@pytest.mark.live
def test_resolve_on_hold_case(scenario, request, on_hold_dashboard, resolved_on_hold_case):
    spec = RESOLVE_CASE_SCENARIOS[scenario]
    request.node.user_properties.extend((
        ('TestCase ID', scenario),
        ('Test Scenario', spec['Test Scenario']),
        ('Preconditions', spec['Preconditions']),
        ('Test Steps', spec['Test Steps']),
        ('Expected Result', spec['Expected Result']),
        ('Priority', spec['Priority']),
        ('selected_case_ids', resolved_on_hold_case['case_id']),
        ('selected_case_numbers', resolved_on_hold_case['case_number']),
    ))
    response = resolved_on_hold_case['response']
    if scenario == 'RES_001':
        capture_response(request.node, response, 'csharp')
        with requests.Session() as session:
            api = ResolveCaseAPI(
                session,
                os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip(),
                request.node,
            )
            api.assert_success(response, 'C# resolve request')
        return

    case_id = resolved_on_hold_case['case_id']
    case_number = resolved_on_hold_case['case_number']
    with requests.Session() as session:
        api = ResolveCaseAPI(
            session,
            os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip(),
            request.node,
        )
        api.assert_success(response, 'C# resolve request')
        if scenario == 'RES_002':
            on_hold_dashboard.reload()
            wait_for_on_hold_dashboard(on_hold_dashboard)
            remaining_on_hold = {
                (
                    case[RESOLVE_CASE_CONFIG['case_id_field']],
                    case[RESOLVE_CASE_CONFIG['case_number_field']],
                )
                for case in on_hold_cases(
                    read_on_hold_dashboard(on_hold_dashboard)
                )
            }
            assert (case_id, case_number) not in remaining_on_hold, (
                f'Resolved case {case_id}/{case_number} still appears in '
                'the On Hold worklist'
            )
        elif scenario == 'RES_003':
            api.read_ready_to_assign(case_id, case_number)


@pytest.mark.live
def test_resolve_case_details_after_success(request, resolved_on_hold_case):
    scenario = 'RES_008'
    case = {
        RESOLVE_CASE_CONFIG['case_id_field']: resolved_on_hold_case['case_id'],
        RESOLVE_CASE_CONFIG['case_number_field']: resolved_on_hold_case['case_number'],
    }
    add_scenario_properties(request, scenario, (case,))
    response = resolved_on_hold_case['response']
    capture_response(request.node, response, 'csharp')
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


def assert_cases_still_on_hold(page, cases, label):
    page.reload(wait_until='domcontentloaded')
    wait_for_on_hold_dashboard(page)
    remaining = {
        (
            case[RESOLVE_CASE_CONFIG['case_id_field']],
            case[RESOLVE_CASE_CONFIG['case_number_field']],
        )
        for case in on_hold_cases(read_on_hold_dashboard(page))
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
    cases = on_hold_case_pool['multiple']
    add_scenario_properties(request, scenario, cases)
    token = os.getenv(RESOLVE_CASE_CONFIG['token_env'], '').strip()
    if not token:
        pytest.fail(
            f'Set {RESOLVE_CASE_CONFIG["token_env"]} in ~/ic-modules.env'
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
    request, on_hold_dashboard, on_hold_case_pool
):
    scenario = 'RES_005'
    guard = on_hold_case_pool['invalid_guard']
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
                'comments': comments,
            },
        )
        api.assert_rejected(response, 'Invalid case number request')
    assert_cases_still_on_hold(
        on_hold_dashboard, [guard], 'Invalid case number request'
    )


@pytest.mark.live
def test_resolve_missing_required_fields(
    request, on_hold_dashboard, on_hold_case_pool
):
    scenario = 'RES_006'
    guard = on_hold_case_pool['missing_fields_guard']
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
            json={'status': 'unhold', 'comments': comments},
        )
        api.assert_rejected(no_case_number, 'Missing case_number request')
        no_status = api.request(
            'csharp',
            api_config['update_method'],
            api_config['update_path'],
            json={
                RESOLVE_CASE_CONFIG['case_numbers_field']: [int(case_number)],
                'comments': comments,
            },
        )
        api.assert_rejected(no_status, 'Missing status request')
    assert_cases_still_on_hold(
        on_hold_dashboard, [guard], 'Missing required fields requests'
    )


@pytest.mark.live
def test_resolve_without_authentication(
    request, on_hold_dashboard, on_hold_case_pool
):
    scenario = 'RES_007'
    case = on_hold_case_pool['unauthorized']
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
                'comments': comments,
            },
        )
        api.assert_rejected(
            response,
            'Unauthenticated resolve request',
            RESOLVE_CASE_CONFIG['unauthorized_statuses'],
        )
    assert_cases_still_on_hold(
        on_hold_dashboard, [case], 'Unauthenticated resolve request'
    )


# Offline resolve-case contract checks.
def test_resolve_case_config_and_worklist_matching():
    settings = RESOLVE_CASE_CONFIG
    assert settings['apis']['csharp']['update_method'] == 'POST'
    assert settings['apis']['csharp']['update_path'] == '/Action/cases/update_hold_status'
    assert settings['update_payload']['status'] == 'unhold'
    assert settings['selection_count'] == 1
    assert settings['multiple_selection_count'] == 2
    assert settings['invalid_case_number'] > 0
    assert settings['apis']['php']['ready_to_assign_method'] == 'GET'
    assert settings['apis']['php']['ready_to_assign_path'] == '/case/imaging_center/readytoassign/{center_id}'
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
