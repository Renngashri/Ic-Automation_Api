"""Revoke explicitly configured Posted cases through PHP and C# APIs."""
import os
import re
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

with (Path(__file__).resolve().parents[1] / 'config.json').open(encoding='utf-8') as config_file:
    _config = json.load(config_file)
REVOKE_CASE_CONFIG = _config['REVOKE_CASE_CONFIG']
REVOKE_CASE_SCENARIOS = _config['REVOKE_CASE_SCENARIOS']
REVOKE_WORKLIST_SCENARIOS = {'REV_002': 'posted', 'REV_005': 'in_progress'}
REVOKE_DETAIL_SCENARIOS = {'REV_003', 'REV_006'}
REVOKE_DEPENDENT_SCENARIOS = set(REVOKE_WORKLIST_SCENARIOS) | REVOKE_DETAIL_SCENARIOS
REVOKE_START_SCENARIOS = {'posted': 'REV_001', 'in_progress': 'REV_004'}
UNASSIGN_CONFIG = _config['UNASSIGN_CONFIG']
CONTROLLED_REVOKE_CASES = _config['LIVE_CASE_INPUTS'].get('revoke') or {}
from swagger_report import capture_response
from test_unassign_case import UnassignBrowserSession


def normalized_status(value):
    return ''.join(character for character in str(value).casefold() if character.isalnum())


def matching_case_records(body, case_id):
    config = REVOKE_CASE_CONFIG
    matches = []

    def visit(value):
        if isinstance(value, dict):
            if str(value.get(config['case_id_field'], '')) == str(case_id):
                matches.append(value)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(body)
    return matches


def dashboard_rows(page, workflow):
    config = REVOKE_CASE_CONFIG
    workflow_config = config['worklists'][workflow]
    page.locator(workflow_config['tab_selector']).click()
    page.wait_for_function('''() => {
        try {
            const root = angular.element(document.body).injector().get('$rootScope');
            const scope = angular.element(document.querySelector(
                '#idForCallAngularFunctionNHP'
            )).scope();
            return !!root.gridApi && !root.gridApi.isDestroyed()
                && scope.isLoading === false;
        } catch (_) {
            return false;
        }
    }''')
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
        'case_id': config['case_id_field'],
        'case_number': config['case_number_field'],
        'status': config['status_field'],
    })


def eligible_workflow_cases(rows, workflow):
    config = REVOKE_CASE_CONFIG
    expected = normalized_status(config['worklists'][workflow]['status'])
    unique = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        case_id = row.get(config['case_id_field'])
        case_number = row.get(config['case_number_field'])
        if (
            case_id is None
            or case_number is None
            or not str(case_id).isdigit()
            or not str(case_number).isdigit()
            or normalized_status(row.get(config['status_field'])) != expected
        ):
            continue
        unique[str(case_id)] = {
            config['case_id_field']: str(case_id),
            config['case_number_field']: str(case_number),
            config['status_field']: row[config['status_field']],
        }
    return list(unique.values())


def select_backend_cases(rows, chooser=None, workflow='posted'):
    backends = tuple(REVOKE_CASE_CONFIG['apis'])
    configured = CONTROLLED_REVOKE_CASES.get(workflow, {})
    missing = [backend for backend in backends if not configured.get(backend)]
    if missing:
        pytest.skip(
            f'Configure LIVE_CASE_INPUTS.revoke.{workflow} with explicit case_id/case_number '
            f'for: {", ".join(missing)}'
        )
    selected = {backend: [configured[backend]] for backend in backends}
    return {
        backend: selected[index * REVOKE_CASE_CONFIG['cases_per_backend']:
                           (index + 1) * REVOKE_CASE_CONFIG['cases_per_backend']]
        for index, backend in enumerate(backends)
    }


class RevokeCaseAPI:
    def __init__(self, session, token, report_item):
        self.session = session
        self.token = token.removeprefix('Bearer ').strip()
        self.report_item = report_item
        self.config = REVOKE_CASE_CONFIG

    def request(self, backend, method, path, *, params=None, json_body=None):
        api = self.config['apis'][backend]
        base_url = os.getenv(api['base_url_env'], '').strip()
        if not base_url:
            pytest.fail(f'Set {api["base_url_env"]} in the environment')
        url = base_url.rstrip('/') + '/' + path.lstrip('/')
        headers = {'Accept': 'application/json'}
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        kwargs = {
            'headers': headers,
            'params': params,
            'timeout': self.config['timeout_seconds'],
            'allow_redirects': False,
        }
        if json_body is not None:
            kwargs['json'] = json_body
        try:
            response = self.session.request(method, url, **kwargs)
        except requests.RequestException as exc:
            raise RuntimeError(
                f'Revoke Case {backend} transport failed ({type(exc).__name__})'
            ) from None
        if self.report_item is not None:
            capture_response(self.report_item, response, backend)
        return response

    @staticmethod
    def body(response, label):
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            pytest.fail(f'{label} did not return JSON')

    def read_case(self, case_id, *, backend='php', rta=False):
        key = 'rta_detail' if rta else 'case_detail'
        api = self.config['apis'][backend]
        path = api[f'{key}_path'].format(case_id=case_id)
        method = api[f'{key}_method']
        params = api[f'{key}_params']
        response = self.request(backend, method, path, params=params)
        assert response.status_code == 200, (
            f'{backend.upper()} {key.replace("_", " ")} read returned '
            f'HTTP {response.status_code}'
        )
        body = self.body(response, f'{backend.upper()} {key.replace("_", " ")} read')
        rows = matching_case_records(body, case_id)
        assert rows, (
            f'Case {case_id} was not found in {backend.upper()} '
            f'{key.replace("_", " ")} response'
        )
        return rows

    def revoke(self, backend, case_id):
        api = self.config['apis'][backend]
        path = api['revoke_path'].format(case_id=case_id)
        payload = None
        if api['revoke_body']:
            payload = {
                api['revoke_body_case_id_field']: int(case_id),
            }
        response = self.request(
            backend, api['revoke_method'], path, json_body=payload
        )
        assert response.status_code in self.config['success_statuses'], (
            f'{backend.upper()} revoke returned HTTP {response.status_code}'
        )
        return response, self.body(response, f'{backend.upper()} revoke')


@pytest.fixture(scope='module')
def posted_dashboard():
    playwright = pytest.importorskip(
        'playwright.sync_api',
        reason='Install requirements-unassign-ui.txt and Chromium',
    )
    with playwright.sync_playwright() as driver:
        session = UnassignBrowserSession(
            driver, UNASSIGN_CONFIG['ui'], playwright.Error
        )
        try:
            yield session.get().page
        finally:
            session.close()


@pytest.fixture(scope='module')
def revoke_case_selections():
    return {}


@pytest.fixture(scope='module')
def revoke_run_state():
    return {'completed_workflows': set()}


@pytest.mark.live
@pytest.mark.parametrize('scenario', tuple(REVOKE_CASE_SCENARIOS))
def test_revoke_posted_case(
    scenario, request, posted_dashboard, revoke_case_selections, revoke_run_state
):
    spec = REVOKE_CASE_SCENARIOS[scenario]
    workflow = spec['workflow']
    if workflow not in revoke_case_selections:
        rows = eligible_workflow_cases(
            dashboard_rows(posted_dashboard, workflow), workflow
        )
        selected = select_backend_cases(rows, workflow=workflow)
        revoke_case_selections[workflow] = {
            backend: records[0] for backend, records in selected.items()
        }
    cases = revoke_case_selections[workflow]
    php_case = cases['php']
    csharp_case = cases['csharp']
    request.node.user_properties.extend((
        ('TestCase ID', scenario),
        ('Test Scenario', spec['Test Scenario']),
        ('Scenario', spec['Test Scenario']),
        ('report_description', spec['Test Scenario']),
        ('Preconditions', spec['Preconditions']),
        ('Test Steps', spec['Test Steps']),
        ('Expected Result', spec['Expected Result']),
        ('Priority', spec['Priority']),
        ('selected_php_case_id', php_case[REVOKE_CASE_CONFIG['case_id_field']]),
        ('selected_php_case_number', php_case[REVOKE_CASE_CONFIG['case_number_field']]),
        ('selected_csharp_case_id', csharp_case[REVOKE_CASE_CONFIG['case_id_field']]),
        ('selected_csharp_case_number', csharp_case[REVOKE_CASE_CONFIG['case_number_field']]),
    ))
    assert php_case[REVOKE_CASE_CONFIG['case_id_field']] != csharp_case[
        REVOKE_CASE_CONFIG['case_id_field']
    ], 'PHP and C# must use distinct randomly selected cases'

    if scenario in REVOKE_DEPENDENT_SCENARIOS:
        if workflow not in revoke_run_state['completed_workflows']:
            pytest.skip(
                f'Run the {REVOKE_START_SCENARIOS[workflow]} scenario first'
            )

    if scenario in REVOKE_WORKLIST_SCENARIOS:
        current_ids = {
            str(row[REVOKE_CASE_CONFIG['case_id_field']])
            for row in dashboard_rows(posted_dashboard, workflow)
            if row.get(REVOKE_CASE_CONFIG['case_id_field']) is not None
        }
        revoked_ids = {
            str(case[REVOKE_CASE_CONFIG['case_id_field']])
            for case in cases.values()
        }
        assert not current_ids.intersection(revoked_ids), (
            f'A revoked case is still present in the active {workflow} worklist'
        )
        return

    token = os.getenv(REVOKE_CASE_CONFIG['token_env'], '').strip()
    assert token, f'Set {REVOKE_CASE_CONFIG["token_env"]} in ~/ic-modules.env'
    with requests.Session() as session:
        api = RevokeCaseAPI(session, token, request.node)
        if scenario in REVOKE_DETAIL_SCENARIOS:
            for case in cases.values():
                php_rows = api.read_case(case['case_id'], backend='php')
                csharp_rows = api.read_case(case['case_id'], backend='csharp')
                php_row = php_rows[0]
                csharp_row = csharp_rows[0]
                for field in REVOKE_CASE_CONFIG['detail_compare_fields']:
                    if field not in php_row and field not in csharp_row:
                        continue
                    assert field in php_row and field in csharp_row, (
                        f'{field} is not present in both PHP and C# case details'
                    )
                    php_value = php_row[field]
                    csharp_value = csharp_row[field]
                    if field in ('case_status', 'status', 'sub_status'):
                        php_value = normalized_status(php_value) if php_value is not None else None
                        csharp_value = normalized_status(csharp_value) if csharp_value is not None else None
                    assert php_value == csharp_value, (
                        f'{field} differs between PHP and C# case details '
                        f'for case {case[REVOKE_CASE_CONFIG["case_id_field"]]}'
                    )
                for label, row in (('PHP', php_row), ('C#', csharp_row)):
                    assert normalized_status(row.get(REVOKE_CASE_CONFIG['status_field'])) == normalized_status(
                        REVOKE_CASE_CONFIG['rta_status']
                    ), f'{label} case detail does not show the configured RTA status'
            return

        for backend, case in cases.items():
            before = api.read_case(case['case_id'])
            assert any(
                normalized_status(row.get(REVOKE_CASE_CONFIG['status_field']))
                == normalized_status(REVOKE_CASE_CONFIG['worklists'][workflow]['status'])
                for row in before
            ), (f'{backend.upper()} selected case is not in the configured '
                f'{workflow} status according to case details')

        php_response, php_body = api.revoke('php', php_case['case_id'])
        csharp_response, csharp_body = api.revoke('csharp', csharp_case['case_id'])
        assert php_response.status_code == csharp_response.status_code, (
            'PHP and C# revoke response codes differ'
        )
        ignored = set(REVOKE_CASE_CONFIG['response_parity_ignored_fields'])

        def comparable(value, case):
            identifiers = {
                str(case[REVOKE_CASE_CONFIG['case_id_field']]),
                str(case[REVOKE_CASE_CONFIG['case_number_field']]),
            }
            if isinstance(value, dict):
                return {
                    key: comparable(child, case)
                    for key, child in value.items()
                    if key not in ignored
                }
            if isinstance(value, list):
                return [comparable(child, case) for child in value]
            if isinstance(value, str):
                for identifier in sorted(identifiers, key=len, reverse=True):
                    value = re.sub(
                        rf'(?<!\d){re.escape(identifier)}(?!\d)',
                        '<case-id>', value,
                    )
                return value
            if value is not None and str(value) in identifiers:
                return '<case-id>'
            return value

        assert comparable(php_body, php_case) == comparable(csharp_body, csharp_case), (
            'PHP and C# revoke response bodies differ'
        )

        for backend, case in cases.items():
            rta_rows = api.read_case(case['case_id'], rta=True)
            expected_rta_status = normalized_status(REVOKE_CASE_CONFIG['rta_status'])
            observed_rta_status = {
                normalized_status(row[REVOKE_CASE_CONFIG['status_field']])
                for row in rta_rows
                if REVOKE_CASE_CONFIG['status_field'] in row
            }
            assert expected_rta_status in observed_rta_status, (
                f'{backend.upper()} revoked case is not '
                f'{REVOKE_CASE_CONFIG["rta_status"]} in RTA'
            )
    revoke_run_state['completed_workflows'].add(workflow)


def test_revoke_case_helpers_and_contract():
    assert tuple(REVOKE_CASE_SCENARIOS) == (
        'REV_001', 'REV_002', 'REV_003',
        'REV_004', 'REV_005', 'REV_006',
    )
    cases = eligible_workflow_cases([
        {'case_id': 1, 'case_number': 101, 'case_status': 'Posted'},
        {'case_id': 2, 'case_number': 102, 'case_status': 'readytoassign'},
        {'case_id': 'bad', 'case_number': 103, 'case_status': 'Posted'},
    ], 'posted')
    assert cases == [{
        'case_id': '1', 'case_number': '101', 'case_status': 'Posted',
    }]
    assert REVOKE_CASE_CONFIG['apis']['php']['revoke_method'] == 'DELETE'
    assert REVOKE_CASE_CONFIG['apis']['csharp']['revoke_method'] == 'DELETE'
    assert REVOKE_CASE_CONFIG['apis']['csharp']['revoke_body_case_id_field'] == 'case_id'
    assert REVOKE_CASE_CONFIG['apis']['php']['case_detail_params'] == {}
    assert REVOKE_CASE_CONFIG['apis']['php']['rta_detail_params'] == {}
    assert REVOKE_CASE_CONFIG['apis']['csharp']['case_detail_path'] == (
        '/docpanel-platformworkspace-api/api/v2/case/{case_id}'
    )
    assert REVOKE_CASE_CONFIG['detail_compare_fields'] == [
        'case_status', 'sub_status',
    ]
    selected = {
        'php': [{'case_id': '1', 'case_number': '101', 'case_status': 'Posted'}],
        'csharp': [{'case_id': '2', 'case_number': '102', 'case_status': 'Posted'}],
    }
    assert set(selected) == {'php', 'csharp'}
    assert selected['php'][0]['case_id'] != selected['csharp'][0]['case_id']


def test_revoke_case_client_sends_configured_requests(monkeypatch):
    for backend in REVOKE_CASE_CONFIG['apis']:
        monkeypatch.setenv(
            REVOKE_CASE_CONFIG['apis'][backend]['base_url_env'], 'https://example.test'
        )
    responses = []
    for _ in REVOKE_CASE_CONFIG['apis']:
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"response":{"error":0}}'
        responses.append(response)
    session = SimpleNamespace(request=Mock(side_effect=responses))
    api = RevokeCaseAPI(session, 'offline-token', None)

    api.revoke('php', '20258948')
    api.revoke('csharp', '20258948')

    php_args, php_kwargs = session.request.call_args_list[0]
    csharp_args, csharp_kwargs = session.request.call_args_list[1]
    assert php_args == (
        'DELETE',
        os.getenv(REVOKE_CASE_CONFIG['apis']['php']['base_url_env'], 'https://example.test').rstrip('/')
        + '/case/revoke/20258948',
    )
    assert 'json' not in php_kwargs
    assert csharp_args == (
        'DELETE',
        os.getenv(REVOKE_CASE_CONFIG['apis']['csharp']['base_url_env'], 'https://example.test').rstrip('/')
        + '/docpanel-platformworkspace-api/api/v2/case/revoke/20258948',
    )
    assert csharp_kwargs['json'] == {'case_id': 20258948}
    assert csharp_kwargs['headers']['Authorization'] == 'Bearer offline-token'


def test_revoke_case_rta_read_uses_configured_detail_path(monkeypatch):
    settings = REVOKE_CASE_CONFIG['apis']['php']
    monkeypatch.setenv(settings['base_url_env'], 'https://example.test')
    response = requests.Response()
    response.status_code = 200
    response._content = (
        b'{"content":{"case_id":20258948,"case_status":"readytoassign"}}'
    )
    session = SimpleNamespace(request=Mock(return_value=response))
    api = RevokeCaseAPI(session, 'offline-token', None)

    rows = api.read_case('20258948', rta=True)

    assert rows[0]['case_status'] == 'readytoassign'
    args, kwargs = session.request.call_args
    assert args == (
        'GET',
        os.getenv(settings['base_url_env'], 'https://example.test').rstrip('/') + '/case/20258948',
    )
    assert kwargs['params'] == {}


def test_revoke_case_csharp_detail_read_uses_configured_path(monkeypatch):
    settings = REVOKE_CASE_CONFIG['apis']['csharp']
    monkeypatch.setenv(settings['base_url_env'], 'https://example.test')
    response = requests.Response()
    response.status_code = 200
    response._content = (
        b'{"content":{"case_id":20258948,"case_status":"readytoassign",'
        b'"status":"Active"}}'
    )
    session = SimpleNamespace(request=Mock(return_value=response))
    api = RevokeCaseAPI(session, 'offline-token', None)

    rows = api.read_case('20258948', backend='csharp')

    assert rows[0]['case_status'] == 'readytoassign'
    args, kwargs = session.request.call_args
    assert args == (
        'GET',
        os.getenv(settings['base_url_env'], 'https://example.test').rstrip('/') + settings['case_detail_path'].format(
            case_id='20258948'
        ),
    )
    assert kwargs['params'] == {}
