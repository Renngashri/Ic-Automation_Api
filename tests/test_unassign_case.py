"""Unassign scenarios and offline checks; use --run-live for UAT scenarios."""
import base64
import copy
import json
import os
import time
import uuid
from collections import Counter
from contextlib import ExitStack, suppress
from unittest.mock import Mock
from urllib.parse import quote
from pathlib import Path

import pytest
import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / '.env')

with (Path(__file__).resolve().parents[1] / 'config.json').open(encoding='utf-8') as config_file:
    _config = json.load(config_file)
UNASSIGN_CONFIG = _config['UNASSIGN_CONFIG']
UNASSIGN_PARAMETERS = _config['UNASSIGN_PARAMETERS']
UNASSIGN_SCENARIOS = _config['UNASSIGN_SCENARIOS']
UNASSIGN_TEST_CASES = _config['UNASSIGN_TEST_CASES']
LIVE_UNASSIGN_INPUTS = _config['LIVE_CASE_INPUTS'].get('unassign') or {}

C = UNASSIGN_CONFIG


def value(document, path):
    for part in path.split('.') if path else []:
        document = document[int(part)] if isinstance(document, list) else document[part]
    return document


def configured(setting, label):
    if setting is None or setting == '' or (isinstance(setting, (dict, list, tuple)) and not setting):
        pytest.skip(f'Configure UNASSIGN_CONFIG[{label}] in config.json')
    return setting


def decode(response):
    if 'text/event-stream' not in response.headers.get('Content-Type', '').lower():
        return response.json()
    events, lines = [], []
    for line in [*response.text.splitlines(), '']:
        if line.startswith('data:'):
            lines.append(line[5:].lstrip())
        elif not line and lines:
            raw = '\n'.join(lines)
            if raw != '[DONE]':
                events.append(json.loads(raw))
            lines.clear()
    return events


def application_ok(body):
    if isinstance(body, list):
        for item in body:
            application_ok(item)
    if isinstance(body, dict):
        envelope = body.get('response', body)
        if isinstance(envelope, dict):
            assert envelope.get('error') not in (1, True, '1'), 'Read returned application error'
            assert envelope.get('success') not in (False, 'false'), 'Read returned success=false'


def records(body, id_field):
    if isinstance(body, dict):
        if id_field in body:
            return [body]
        return [row for child in body.values() for row in records(child, id_field)]
    if isinstance(body, list):
        return [row for child in body for row in records(child, id_field)]
    return []


def contract(response, spec):
    """HTTP 200 is rejection only when the application error is verified."""
    status = getattr(response, 'status_code', None)
    if status is None:
        status = response.status  # Playwright responses captured from real UI batches.
    assert status in spec['statuses'], f'Unexpected HTTP {status}'
    fields = spec.get('fields', {})
    if status in spec.get('application_error_statuses', spec['statuses']):
        for path, expected in fields.items():
            try:
                actual = value(response.json(), path)
            except (ValueError, KeyError, IndexError, TypeError):
                pytest.fail(f'Response missing contract field {path}')
            assert actual == expected, f'Response contract mismatch at {path}'


def normalized(body, paths):
    result = copy.deepcopy(body)
    for path in paths:
        parts = path.split('.')
        try:
            parent = value(result, '.'.join(parts[:-1]))
            if isinstance(parent, list):
                parent[int(parts[-1])] = '<ignored>'
            else:
                parent.pop(parts[-1], None)
        except (KeyError, IndexError, TypeError, ValueError):
            pass
    return result


def compare_details(rows, old_rows, ignored, message):
    """Report changed field names without printing patient records."""
    actual = [normalized(row, ignored) for row in rows]
    expected = [normalized(row, ignored) for row in old_rows]
    assert len(actual) == len(expected), f'{message}: detail row count changed'
    changed = sorted({key for current, previous in zip(actual, expected)
                      for key in current.keys() | previous.keys()
                      if current.get(key) != previous.get(key) or
                      (key in current) != (key in previous)})
    assert not changed, f'{message}: {", ".join(changed)}'


class UnassignAPI:
    def __init__(self, session, config=None):
        self.config = config or UNASSIGN_CONFIG
        self.session = session
        self.token = configured(os.getenv(self.config['token_env']), 'token_env / .env')
        self.used = set()
        self.fixed_cases = {}
        self.bulk_cases = {}
        self.preparations = []
        self.active_backend = self.config['read_backend']

    def request(self, backend, path, *, token=None, method='GET', **kwargs):
        api = self.config['apis'][backend]
        base = os.getenv(api['base_url_env'], '').strip()
        if not base:
            pytest.fail(f'Set {api["base_url_env"]} in the environment')
        secret = self.token if token is None else token
        headers = {'Accept': 'application/json'}
        if secret:
            headers['Authorization'] = 'Bearer ' + secret.removeprefix('Bearer ').strip()
        try:
            return self.session.request(
                method, base.rstrip('/') + '/' + path.lstrip('/'), headers=headers,
                timeout=self.config['timeout_seconds'], allow_redirects=False, **kwargs,
            )
        except requests.RequestException as exc:
            # Exception strings can contain worklist URLs with token parameters.
            raise RuntimeError(f'Unassign transport failed: {type(exc).__name__}') from None

    def mutate(self, backend, case_id, *, center_id=None, token=None):
        path = self.config['apis'][backend]['path'].format(
            center_id=quote(str(self.config['center_id'] if center_id is None else center_id), safe=''),
            case_id=quote(str(case_id), safe=''),
        )
        return self.request(backend, path, token=token, method=self.config['method'])

    def lists(self):
        result = {}
        for workflow, path in self.config['worklists'].items():
            params = dict(self.config['list_params'])
            if self.config['list_token_param']:
                params[self.config['list_token_param']] = self.token.removeprefix('Bearer ').strip()
            if self.config['list_correlation_param']:
                params[self.config['list_correlation_param']] = str(uuid.uuid4())
            response = self.request(self.config['read_backend'], path.format(center_id=self.config['center_id']),
                                    params=params)
            assert response.status_code == 200, f'{workflow} read HTTP {response.status_code}'
            body = decode(response)
            application_ok(body)
            rows_path = self.config['list_rows_path']
            rows = value(body, rows_path) if rows_path else records(body, self.config['id_field'])
            assert isinstance(rows, list), 'Worklist rows must be a list'
            ids = Counter(str(row[self.config['id_field']]) for row in rows)
            total_path = self.config['list_total_path']
            if total_path:
                assert int(value(body, total_path)) == len(ids), 'Worklist incomplete; configure pagination'
            else:
                limit = self.config['list_params']['limit']
                assert limit > 0 and len(rows) < limit, 'Worklist may be truncated; configure complete pagination'
            result[workflow] = ids
        return result

    def read(self, case_id):
        response = self.request(self.config['read_backend'],
                                self.config['detail_path'].format(case_id=quote(str(case_id), safe='')),
                                params=self.config['detail_params'])
        assert response.status_code == 200, f'Detail read HTTP {response.status_code}'
        body = response.json()
        application_ok(body)
        rows = value(body, self.config['detail_rows_path'])
        rows = rows if isinstance(rows, list) else [rows]
        assert rows and all(isinstance(row, dict) for row in rows), 'No detail records'
        assert all(str(row[self.config['id_field']]) == str(case_id) for row in rows), 'Wrong case returned'
        return sorted(rows, key=lambda row: json.dumps(
            [value(row, field) for field in self.config['detail_sort_fields']], sort_keys=True))

    def absent(self, case_id):
        response = self.request(self.config['read_backend'],
                                self.config['detail_path'].format(case_id=quote(str(case_id), safe='')),
                                params=self.config['detail_params'])
        contract(response, self.config['absent'])
        assert all(str(case_id) not in ids for ids in self.lists().values()), 'Missing ID exists in a worklist'

    def select(self, count=1, workflow='rta', equivalent_to=None, backend=None):
        expected = configured(self.config['statuses'][workflow], f'statuses.{workflow}')
        if self.fixed_cases:
            backend = backend or self.active_backend
            chosen = self.bulk_cases.setdefault(backend, [self.fixed_cases[backend]])
            if count > len(chosen):
                reference = self.read(self.fixed_cases[self.config['read_backend']])
                chosen.extend(self._select_unused(count - len(chosen), equivalent_to=reference))
            ids = chosen[:count]
            if self.config['reset']['enabled']:
                self.ensure_workflow(ids, workflow, backend)
            else:
                current = self.lists()[workflow]
                if any(current[case_id] != 1 or any(
                    value(row, self.config['status_field']) != expected for row in self.read(case_id)
                ) for case_id in ids):
                    pytest.skip(f'Fixed {backend} case is no longer in {workflow}; no replacement selected')
            if equivalent_to is not None:
                fields = configured(self.config['equivalence_fields'], 'equivalence_fields')
                for case_id in ids:
                    assert [tuple(value(row, field) for field in fields) for row in self.read(case_id)] == [
                        tuple(value(row, field) for field in fields) for row in equivalent_to
                    ], 'Selected parity cases no longer have equivalent fields'
            return ids
        return self._select_unused(count, workflow, equivalent_to)

    def _select_unused(self, count=1, workflow='rta', equivalent_to=None):
        expected = configured(self.config['statuses'][workflow], f'statuses.{workflow}')
        ids = self.lists()[workflow]
        available = [case_id for case_id, occurrences in ids.items()
                     if occurrences == 1 and case_id.isdigit() and int(case_id) > 0 and case_id not in self.used]
        chosen = []
        for case_id in available[:self.config['max_candidates']]:
            rows = self.read(case_id)
            if not all(value(row, self.config['status_field']) == expected for row in rows):
                continue
            if not all(value(row, path) == wanted for row in rows
                       for path, wanted in self.config['eligibility_filters'].items()):
                continue
            if equivalent_to is not None:
                fields = configured(self.config['equivalence_fields'], 'equivalence_fields')
                if [tuple(value(row, field) for field in fields) for row in rows] != [
                    tuple(value(row, field) for field in fields) for row in equivalent_to
                ]:
                    continue
            chosen.append(case_id)
            if len(chosen) == count:
                self.used.update(chosen)
                return chosen
        pytest.fail(f'Need {count} unused eligible {workflow} cases; found {len(chosen)}')

    def ensure_workflow(self, ids, workflow, backend):
        """Prepare only previously selected cases through the application's real APIs."""
        allowed = set(self.fixed_cases.values()) | {
            case_id for group in self.bulk_cases.values() for case_id in group
        }
        assert set(ids) <= allowed, 'Case preparation is restricted to the selected test cases'
        current = self.lists()
        pending = [case_id for case_id in ids if current[workflow][case_id] != 1]
        opposite = 'unassigned' if workflow == 'rta' else 'rta'
        assert all(current[opposite][case_id] == 1 for case_id in pending), 'Selected case left the supported workflows'
        if not pending:
            assert all(value(row, self.config['status_field']) == self.config['statuses'][workflow]
                       for case_id in ids for row in self.read(case_id)), 'Selected case status differs from workflow'
            return
        if pending:
            before = self.before(pending)
            if workflow == 'rta':
                spec = self.config['reset']
                response = self.request(spec['backend'], spec['path'].format(center_id=self.config['center_id']),
                                        method=spec['method'],
                                        json={spec['ids_field']: [int(case_id) for case_id in pending]})
                contract(response, self.config['success'])
            else:
                for case_id in pending:
                    contract(self.mutate(backend, case_id), self.config['success'])
            self.preparations.append({'case_ids': pending, 'workflow': workflow})
        deadline = time.monotonic() + self.config['settle_seconds']
        while True:
            try:
                actual = self.lists()
                for case_id in ids:
                    assert actual[workflow][case_id] == 1 and actual[opposite][case_id] == 0, 'Case preparation membership failed'
                    rows = self.read(case_id)
                    assert all(value(row, self.config['status_field']) == self.config['statuses'][workflow]
                               for row in rows), 'Case preparation status failed'
                    if case_id in pending:
                        refreshed = self.config['reset'].get('mutable_detail_fields', []) if workflow == 'rta' else []
                        changed = {field for row, old in zip(rows, before['details'][case_id])
                                   for field in refreshed if row.get(field) != old.get(field)}
                        if changed:
                            self.preparations[-1]['refreshed_fields'] = sorted(
                                set(self.preparations[-1].get('refreshed_fields', [])) | changed)
                        compare_details(rows, before['details'][case_id],
                                        self.config['mutable_detail_fields'] + self.config.get('volatile_detail_fields', []) + refreshed,
                                        'Case preparation changed unrelated details')
                return
            except AssertionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(self.config['poll_seconds'])

    def before(self, ids):
        return {'lists': self.lists(), 'details': {case_id: self.read(case_id) for case_id in ids}}

    def move_ready(self):
        configured(self.config['assignment_after'], 'assignment_after')
        configured(self.config['statuses']['rta'], 'statuses.rta')

    def verify(self, before, moved=()):
        """Verify selected-case membership and details, allowing unrelated UAT activity."""
        moved = set(moved)
        assert moved <= before['details'].keys(), 'Moved case missing from baseline details'
        for case_id in moved:
            assert before['lists']['rta'][case_id] == 1 and before['lists']['unassigned'][case_id] == 0, 'Invalid move precondition'
        deadline = time.monotonic() + self.config['settle_seconds']
        while True:
            try:
                current = self.lists()
                for workflow, original in before['lists'].items():
                    for case_id in before['details']:
                        expected = int(workflow == 'unassigned') if case_id in moved else original[case_id]
                        assert current[workflow][case_id] == expected, (
                            f'Worklist membership differs for selected case {case_id} in {workflow}')
                for case_id, old_rows in before['details'].items():
                    rows = self.read(case_id)
                    volatile = self.config.get('volatile_detail_fields', [])
                    if case_id not in moved:
                        compare_details(rows, old_rows, volatile,
                                        'Rejected/cancelled request changed case details')
                        continue
                    for row in rows:
                        assert value(row, self.config['status_field']) == self.config['statuses']['unassigned']
                        for path, expected in self.config['assignment_after'].items():
                            assert value(row, path) == expected, f'Assignment field {path} incorrect'
                    ignored = self.config['mutable_detail_fields'] + volatile
                    compare_details(rows, old_rows, ignored, 'Unrelated case details changed')
                return
            except AssertionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(self.config['poll_seconds'])


class UnassignUI:
    """Optional Playwright driver; all application selectors come from config.json."""
    def __init__(self, page, config):
        self.page, self.config = page, config

    def loc(self, name, case_id=''):
        detail_name = f'detail_{name}'
        if getattr(self, 'action_mode', '') == 'detail' and detail_name in self.config['selectors']:
            name = detail_name
        selector = configured(self.config['selectors'][name], f'ui.selectors.{name}')
        return self.page.locator(selector.format(case_id=case_id))

    def goto(self, name, case_id=''):
        path = configured(self.config[f'{name}_path'], f'ui.{name}_path')
        base = os.getenv(self.config['base_url_env'], '').strip()
        if not base:
            pytest.fail(f'Set {self.config["base_url_env"]} in the environment')
        self.page.goto(base.rstrip('/') + '/' + path.format(case_id=case_id).lstrip('/'),
                       wait_until='domcontentloaded')
        if name in ('rta', 'unassigned'):
            self.visible('logged_in')
            # The dashboard initially loads Unassigned. Wait for its controller
            # before clicking a tab, or initialization can undo the selection.
            self.page.wait_for_function('''() => {
                try {
                    const root = angular.element(document.body).injector().get('$rootScope');
                    return !!(root.menuData && root.gridApi && !root.gridApi.isDestroyed());
                } catch (_) { return false; }
            }''')
            self.loc(f'{name}_tab').click()
            grid = configured(self.config['grid_classes'][name], f'ui.grid_classes.{name}')
            self.page.locator(grid + ' .ag-root-wrapper').wait_for(state='visible')
            self.page.wait_for_function('''() => {
                const scope = angular.element(document.querySelector('#idForCallAngularFunctionNHP')).scope();
                return scope.isLoading === false;
            }''')

    def visible(self, name, case_id=''):
        self.loc(name, case_id).wait_for(state='visible')

    def login(self):
        login_url = os.getenv(self.config['login_url_env'])
        if login_url:
            self.page.goto(login_url)
        else:
            self.goto('login')
        self.loc('username').fill(configured(os.getenv(self.config['username_env']), 'ui.username_env / .env'))
        if self.config['selectors'].get('email_submit'):
            self.loc('email_submit').click()
        if self.config['selectors'].get('account_choice'):
            self.loc('account_choice').click()
        self.loc('password').fill(configured(os.getenv(self.config['password_env']), 'ui.password_env / .env'))
        self.loc('login_submit').click()
        self.page.wait_for_function("sessionStorage.getItem('LoggedUserData') !== null")
        actual_user_id = self.page.evaluate("JSON.parse(sessionStorage.getItem('LoggedUserData')).user_id")
        assert str(actual_user_id) == str(C['detail_params']['user_id']), 'Browser account differs from configured detail user'
        # The unified login still has its own navigation in flight when it first
        # writes sessionStorage. Wait for the dashboard before navigating again.
        self.visible('logged_in')
        self.goto('rta')

    def show_row(self, case_id, selection=False):
        """Scroll the real grid node into view; offscreen rows are virtualized."""
        self.page.wait_for_function('''id => {
            const root = angular.element(document.body).injector().get('$rootScope');
            return !!root.gridApi.getRowNode(id);
        }''', arg=str(case_id))
        self.page.evaluate('''({id, selection}) => {
            const api = angular.element(document.body).injector().get('$rootScope').gridApi;
            api.ensureNodeVisible(api.getRowNode(id), 'middle');
            const column = selection ? api.getColumns().find(column => column.getColDef().checkboxSelection) : 'Actions';
            if (!column) throw new Error('Grid selection column is unavailable');
            api.ensureColumnVisible(column);
        }''', {'id': str(case_id), 'selection': selection})
        self.visible('row', case_id)

    def open_action(self, ids, mode):
        self.action_mode = mode
        if mode == 'detail':
            self.goto('detail', ids[0])
            self.loc('detail_actions').click()
        else:
            self.goto('rta')
            if mode == 'bulk':
                for case_id in ids:
                    self.show_row(case_id, selection=True)
                    self.loc('checkbox', case_id).check()
                self.visible('bulk_unassign')
            else:
                self.show_row(ids[0])
                self.loc('row', ids[0]).locator(self.config['selectors']['actions']).click()
        if mode != 'bulk':
            self.visible('unassign')

    def dialog(self):
        self.loc('bulk_unassign' if self.action_mode == 'bulk' else 'unassign').click()
        self.visible('dialog')

    def cases(self, ids, moved):
        for workflow in ('rta', 'unassigned'):
            self.goto(workflow)
            for case_id in ids:
                wanted = int((workflow == 'unassigned') == moved)
                present = self.page.evaluate('''id => !!angular.element(document.body).injector()
                    .get('$rootScope').gridApi.getRowNode(id)''', str(case_id))
                assert present == bool(wanted), 'Browser grid case membership differs from expected state'
                if wanted:
                    self.show_row(case_id)
                assert self.loc('row', case_id).count() == wanted, 'Browser case visibility/duplicate mismatch'


BACKENDS = UNASSIGN_PARAMETERS['backends']


@pytest.fixture(autouse=True)
def supplied_test_case(request):
    if 'live' not in request.node.keywords:
        return
    scenario = request.node.callspec.params['scenario']
    assert scenario in UNASSIGN_TEST_CASES, 'Scenario is missing from the supplied testcase table'
    case = UNASSIGN_TEST_CASES[scenario]
    request.node.user_properties.extend((key, case[key]) for key in (
        'TestCase ID', 'Test Scenario', 'Preconditions', 'Test Steps',
        'Expected Result', 'Priority', 'Test Type',
    ))


@pytest.fixture(scope='module')
def _unassign_api_session(request):
    if hasattr(request.config, 'workerinput'):
        pytest.fail('Run Unassign serially: the selected cases are shared between scenarios')
    with requests.Session() as session:
        api = UnassignAPI(session)
        controlled = LIVE_UNASSIGN_INPUTS
        if controlled.get('fixed_cases'):
            api.fixed_cases = {str(k): str(v) for k, v in controlled['fixed_cases'].items()}
            api.bulk_cases = controlled.get('bulk_cases', {})
        elif C['reuse_selected_cases']:
            # Finish allocation before enabling reuse; selection excludes already chosen IDs.
            chosen = {}
            reference = None
            for backend in BACKENDS:
                chosen[backend] = api.select(equivalent_to=reference)[0]
                if reference is None:
                    reference = api.read(chosen[backend])
            api.fixed_cases = chosen
            print('Selected cases for this run: ' + ', '.join(
                f'{backend}={case_id}' for backend, case_id in chosen.items()))
        else:
            pytest.skip(
                'Configure LIVE_CASE_INPUTS.unassign.fixed_cases with explicit PHP/C# case IDs'
            )
        yield api


@pytest.fixture
def unassign_api(_unassign_api_session, request):
    api = _unassign_api_session
    api.active_backend = request.node.callspec.params.get('backend', C['read_backend'])
    request.node.user_properties.extend((f'{backend}_selected_case_id', case_id)
                                        for backend, case_id in api.fixed_cases.items())
    api.preparations = []
    try:
        yield api
    finally:
        if api.preparations:
            request.node.user_properties.append(('case_preparation', json.dumps(api.preparations)))


@pytest.fixture
def ui(request):
    settings = C['ui']
    # Resolve browser setup before any case mutation or partially completed flow.
    configured(os.getenv(settings.get('login_url_env', '')) or settings['login_path'],
               'ui.login_url_env / .env or ui.login_path')
    scenario = request.node.callspec.params['scenario']
    paths = ['rta_path', 'unassigned_path'] + (['detail_path'] if scenario == 'POS-11' else [])
    for key in paths:
        configured(settings[key], f'ui.{key}')
    # Optional controls are validated when their flow actually uses them.
    for key, selector in settings['selectors'].items():
        if key.startswith('detail_') or key == 'empty_selection_message':
            if key.startswith('detail_') and scenario == 'POS-11':
                configured(selector, f'ui.selectors.{key}')
            continue
        configured(selector, f'ui.selectors.{key}')
    return request.getfixturevalue('_unassign_browser')


class UnassignBrowserSession:
    """Reuse a healthy login; initialize outside the cached module fixture."""
    def __init__(self, driver, settings, error_type):
        self.driver, self.settings, self.error_type = driver, settings, error_type
        self.browser = self.context = self.ui = None

    def get(self):
        if (self.ui is not None and self.browser.is_connected()
                and not self.ui.page.is_closed()):
            return self.ui
        self.close()
        try:
            self.browser = self.driver.chromium.launch(headless=self.settings['headless'])
            self.context = self.browser.new_context()
            page = self.context.new_page()
            page.set_default_timeout(C['timeout_seconds'] * 1000)
            self.ui = UnassignUI(page, self.settings)
            self.ui.login()
            return self.ui
        except BaseException:
            # Cleanup must preserve login errors and KeyboardInterrupt.
            self.close()
            raise

    def close(self):
        resources = (self.context, self.browser)
        self.browser = self.context = self.ui = None
        for resource in resources:
            if resource is not None:
                # Ctrl+C can close Chromium before Playwright's cleanup runs.
                with suppress(self.error_type):
                    resource.close()


@pytest.fixture(scope='module')
def _unassign_browser_session():
    playwright = pytest.importorskip('playwright.sync_api', reason='Install requirements-unassign-ui.txt and Chromium')
    with playwright.sync_playwright() as driver:
        session = UnassignBrowserSession(driver, C['ui'], playwright.Error)
        try:
            yield session
        finally:
            session.close()


@pytest.fixture
def _unassign_browser(_unassign_browser_session):
    # Login failures belong to this test, so pytest won't cache them for the module.
    return _unassign_browser_session.get()


def selected(api, request, count=1, workflow='rta', backend=None):
    ids = api.select(count, workflow, backend=backend)
    request.node.user_properties.append(('selected_case_ids', ','.join(ids)))
    request.node.user_properties.append((f'{backend or api.active_backend}_case_ids', ','.join(ids)))
    return ids


def move(api, backend, ids, before):
    api.move_ready()
    for case_id in ids:
        assert before['lists']['rta'][case_id] == 1 and before['lists']['unassigned'][case_id] == 0, 'Stale eligible case'
        assert all(value(row, C['status_field']) == C['statuses']['rta'] for row in before['details'][case_id]), 'Stale RTA status'
    responses = [api.mutate(backend, case_id) for case_id in ids]
    # Read back even if the service returns an incorrect response contract.
    api.verify(before, ids)
    for response in responses:
        contract(response, C['success'])
    return responses


def parity(left, right):
    assert left.status_code == right.status_code, 'PHP/C# HTTP status mismatch'
    assert normalized(left.json(), C['parity_ignore_paths']) == normalized(right.json(), C['parity_ignore_paths']), (
        'PHP/C# response body mismatch')


@pytest.mark.live
@pytest.mark.parametrize('scenario,backend,count', UNASSIGN_PARAMETERS['api_unassign']['values'])
def test_api_unassign(unassign_api, request, scenario, backend, count):
    unassign_api.move_ready()
    browser = request.getfixturevalue('ui') if scenario != 'POS-12' else None
    ids = selected(unassign_api, request, count)
    before = unassign_api.before(ids)
    if browser:
        browser.cases(ids, moved=False)
    move(unassign_api, backend, ids, before)
    if browser:
        browser.cases(ids, moved=True)


@pytest.mark.live
@pytest.mark.parametrize('scenario,count', UNASSIGN_PARAMETERS['api_parity']['values'])
def test_api_parity(unassign_api, ui, request, scenario, count):
    api = unassign_api
    api.move_ready()
    left_ids = selected(api, request, count, backend='php')
    right_ids = (selected(api, request, count, backend='csharp') if api.fixed_cases else
                 [api.select(equivalent_to=api.read(case_id), backend='csharp')[0] for case_id in left_ids])
    for left_id, right_id in zip(left_ids, right_ids):
        assert [[value(row, field) for field in C['equivalence_fields']] for row in api.read(left_id)] == [
            [value(row, field) for field in C['equivalence_fields']] for row in api.read(right_id)
        ], 'Parity cases differ in configured equivalence fields'
    request.node.user_properties.append(('csharp_case_ids', ','.join(right_ids)))
    # Allocate both complete equivalent sets before either service mutates a case.
    ui.cases(left_ids + right_ids, moved=False)
    left = move(api, 'php', left_ids, api.before(left_ids))
    ui.cases(left_ids, moved=True)
    right = move(api, 'csharp', right_ids, api.before(right_ids))
    ui.cases(left_ids + right_ids, moved=True)
    for first, second in zip(left, right):
        parity(first, second)


@pytest.mark.live
@pytest.mark.parametrize('scenario,mode,count', UNASSIGN_PARAMETERS['browser_unassign']['values'])
def test_browser_unassign(unassign_api, ui, request, scenario, mode, count):
    api = unassign_api
    api.move_ready()
    ids = selected(api, request, count)
    before = api.before(ids)
    # POS-07 checks option availability; POS-08 checks the confirmation popup.
    # Their supplied expected results do not require moving a case or comparing
    # worklist totals. Movement scenarios verify selected-case membership
    # and details in the API and browser.
    if scenario not in ('POS-07', 'POS-08'):
        ui.cases(ids, moved=False)
    ui.open_action(ids, mode)
    if scenario == 'POS-07':
        api.verify(before)
        return
    ui.dialog()
    api.verify(before)  # Merely opening the dialog must never mutate the case.
    if scenario == 'POS-08':
        ui.loc('cancel').click()
        ui.loc('dialog').wait_for(state='hidden')
        api.verify(before)
        return
    ui.loc('confirm').click()
    api.verify(before, ids)
    ui.cases(ids, moved=True)


@pytest.mark.live
@pytest.mark.parametrize('scenario', UNASSIGN_SCENARIOS['nonexistent_id'])
@pytest.mark.parametrize('backend', UNASSIGN_PARAMETERS['backends'])
@pytest.mark.parametrize('case_id', UNASSIGN_PARAMETERS['nonexistent_id']['values'])
def test_nonexistent_id(unassign_api, request, scenario, backend, case_id):
    api = unassign_api
    case_id = configured(case_id, 'negative_inputs.NEG-01.case_id')
    api.absent(case_id)
    guard = selected(api, request)
    before = api.before(guard)
    response = api.mutate(backend, case_id)
    api.verify(before)
    api.absent(case_id)
    contract(response, C['rejection'])


@pytest.mark.live
@pytest.mark.parametrize('scenario', UNASSIGN_SCENARIOS['invalid_id'])
@pytest.mark.parametrize('backend', UNASSIGN_PARAMETERS['backends'])
@pytest.mark.parametrize(
    'invalid_id', UNASSIGN_PARAMETERS['invalid_id']['values'],
    ids=UNASSIGN_PARAMETERS['invalid_id']['ids'],
)
def test_invalid_id(unassign_api, request, scenario, backend, invalid_id):
    api = unassign_api
    before = api.before(selected(api, request))
    response = api.mutate(backend, invalid_id)
    api.verify(before)
    contract(response, C['rejection'])


@pytest.mark.live
@pytest.mark.parametrize('scenario', UNASSIGN_SCENARIOS['center_validation'])
@pytest.mark.parametrize('backend', UNASSIGN_PARAMETERS['backends'])
@pytest.mark.parametrize(
    'center_key,center_id',
    UNASSIGN_PARAMETERS['center_validation']['values'],
    ids=UNASSIGN_PARAMETERS['center_validation']['ids'],
)
def test_center_validation(unassign_api, request, scenario, backend, center_key, center_id):
    center_id = configured(
        center_id,
        f'negative_inputs.NEG-03.center_ids.{center_key}',
    )
    assert str(center_id) != str(C['center_id']), 'Negative center matches the authorized center'
    api = unassign_api
    ids = selected(api, request)
    before = api.before(ids)
    response = api.mutate(backend, ids[0], center_id=center_id)
    api.verify(before)
    contract(response, C['rejection'])


@pytest.mark.live
@pytest.mark.parametrize('scenario', UNASSIGN_SCENARIOS['authentication'])
@pytest.mark.parametrize('backend', UNASSIGN_PARAMETERS['backends'])
@pytest.mark.parametrize(
    'auth,token_setting',
    UNASSIGN_PARAMETERS['authentication']['values'],
    ids=UNASSIGN_PARAMETERS['authentication']['ids'],
)
def test_authentication(unassign_api, request, scenario, backend, auth, token_setting):
    if auth == 'expired_env':
        token = configured(
            os.getenv(token_setting),
            f'negative_inputs.NEG-04.tokens.{auth} / .env',
        )
        try:
            payload = token.removeprefix('Bearer ').split('.')[1]
            expiry = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))['exp']
            assert float(expiry) < time.time(), 'Expired token has not expired'
        except (ValueError, KeyError, IndexError, TypeError):
            pytest.fail('Expired token must be a JWT with an expired exp claim')
    else:
        token = token_setting
    api = unassign_api
    ids = selected(api, request)
    before = api.before(ids)
    response = api.mutate(backend, ids[0], token=token)
    api.verify(before)
    contract(response, C['rejection'])


@pytest.mark.live
@pytest.mark.parametrize('scenario', UNASSIGN_SCENARIOS['already_unassigned'])
@pytest.mark.parametrize('backend', UNASSIGN_PARAMETERS['backends'])
def test_already_unassigned(unassign_api, request, scenario, backend):
    expected = configured(C['repeat_response'], 'repeat_response')
    api = unassign_api
    ids = selected(api, request, workflow='unassigned')
    before = api.before(ids)
    response = api.mutate(backend, ids[0])
    api.verify(before)
    contract(response, expected)


@pytest.mark.live
@pytest.mark.parametrize('scenario', UNASSIGN_SCENARIOS['dismiss_confirmation'])
@pytest.mark.parametrize('dismiss', UNASSIGN_PARAMETERS['dismiss_confirmation']['values'])
def test_dismiss_confirmation(unassign_api, ui, request, scenario, dismiss):
    api = unassign_api
    ids = selected(api, request)
    before = api.before(ids)
    ui.open_action(ids, 'single')
    ui.dialog()
    ui.loc(dismiss).click()
    ui.loc('dialog').wait_for(state='hidden')
    api.verify(before)
    ui.cases(ids, moved=False)


@pytest.mark.live
@pytest.mark.parametrize('scenario', UNASSIGN_SCENARIOS['bulk_without_selection'])
def test_bulk_without_selection(unassign_api, ui, request, scenario):
    api = unassign_api
    ids = selected(api, request)
    before = api.before(ids)
    ui.goto('rta')
    if not ui.loc('bulk_unassign').is_disabled():
        ui.loc('bulk_unassign').click()
        ui.visible('empty_selection_message')
    api.verify(before)
    ui.cases(ids, moved=False)


@pytest.mark.live
@pytest.mark.parametrize('scenario', UNASSIGN_SCENARIOS['bulk_selection_validation'])
def test_bulk_selection_validation(unassign_api, ui, request, scenario):
    """Exercise the actual dashboard batch; there is no array-payload endpoint."""
    api = unassign_api
    api.move_ready()
    mixed = scenario == 'NEG-10'
    if mixed:
        assert configured(C['bulk']['mixed_behavior'], 'bulk.mixed_behavior') == 'partial'
        invalid = configured(
            C['negative_inputs']['NEG-01']['case_id'],
            'negative_inputs.NEG-01.case_id',
        )
        api.absent(invalid)
    ids = selected(api, request, 2 if mixed else 1)
    before = api.before(ids)
    # Selecting the same real checkbox twice must not duplicate the grid selection.
    ui.open_action(ids if mixed else ids * 2, 'bulk')
    if mixed:
        # Model a stale client selection without deleting or changing a real
        # server case. Only the second selected browser row's submitted ID changes.
        ui.page.evaluate('''invalidId => {
            const api = angular.element(document.body).injector().get('$rootScope').gridApi;
            const selected = api.getSelectedRows();
            if (selected.length !== 2) throw new Error('Expected two selected grid rows');
            selected[1].case_id = invalidId;
        }''', invalid)
    submitted = ui.page.evaluate('''() => angular.element(document.body).injector()
        .get('$rootScope').gridApi.getSelectedRows().map(row => String(row.case_id))''')
    expected_ids = [ids[0], str(invalid)] if mixed else ids
    assert Counter(submitted) == Counter(expected_ids), 'Unexpected bulk grid selection'
    request.node.user_properties.append(('submitted_case_ids', ','.join(submitted)))
    php = C['apis']['php']
    base = os.getenv(php['base_url_env'], '').strip()
    assert base, f'Set {php["base_url_env"]} in the environment'
    urls = {base.rstrip('/') + '/' + php['path'].format(center_id=C['center_id'], case_id=case_id).lstrip('/'):
            case_id for case_id in expected_ids}
    captured = []

    def record_response(response):
        if response.url.split('?', 1)[0] in urls and response.request.method == C['method']:
            captured.append(response)

    ui.page.on('response', record_response)
    try:
        ui.dialog()
        with ExitStack() as stack:
            waits = {url: stack.enter_context(ui.page.expect_response(
                lambda response, expected_url=url: response.url.split('?', 1)[0] == expected_url
            )) for url in urls}
            ui.loc('confirm').click()
        api.verify(before, [ids[0]])
        for url, wait in waits.items():
            contract(wait.value, C['success'] if urls[url] == ids[0] else C['rejection'])
        assert Counter(response.url.split('?', 1)[0] for response in captured) == Counter(urls.keys()), (
            'Bulk selection sent duplicate or missing requests')
    finally:
        ui.page.remove_listener('response', record_response)
    if mixed:
        api.absent(invalid)


# Offline behavioral checks use mocked requests and credentials.
def test_browser_cleanup_preserves_keyboard_interrupt_and_allows_next_login(monkeypatch):
    driver = Mock()
    browser = driver.chromium.launch.return_value
    context = browser.new_context.return_value
    context.close.side_effect = RuntimeError('Target already closed')
    browser.close.side_effect = RuntimeError('Browser already closed')
    login = Mock(side_effect=[KeyboardInterrupt(), None])
    monkeypatch.setattr(UnassignUI, 'login', login)
    session = UnassignBrowserSession(driver, C['ui'], RuntimeError)

    with pytest.raises(KeyboardInterrupt):
        session.get()
    context.close.assert_called_once()
    browser.close.assert_called_once()
    assert session.ui is None

    ui = session.get()
    assert ui is session.ui
    assert login.call_count == 2
    assert driver.chromium.launch.call_count == 2


def test_browser_login_error_is_preserved_when_cleanup_fails(monkeypatch):
    driver = Mock()
    browser = driver.chromium.launch.return_value
    context = browser.new_context.return_value
    context.close.side_effect = RuntimeError('Target already closed')
    login_error = ValueError('Original login failure')
    monkeypatch.setattr(UnassignUI, 'login', Mock(side_effect=login_error))
    session = UnassignBrowserSession(driver, C['ui'], RuntimeError)
    with pytest.raises(ValueError) as caught:
        session.get()
    assert caught.value is login_error
    browser.close.assert_called_once()
    assert session.ui is None


def test_browser_reuses_login_and_reopens_closed_page(monkeypatch):
    driver = Mock()
    browser = driver.chromium.launch.return_value
    page = browser.new_context.return_value.new_page.return_value
    browser.is_connected.return_value = True
    page.is_closed.return_value = False
    login = Mock()
    monkeypatch.setattr(UnassignUI, 'login', login)
    session = UnassignBrowserSession(driver, C['ui'], RuntimeError)
    first = session.get()
    assert session.get() is first
    login.assert_called_once()

    page.is_closed.return_value = True
    assert session.get() is not first
    assert login.call_count == 2
    assert driver.chromium.launch.call_count == 2


def response(body, status=200, content_type='application/json'):
    result = requests.Response()
    result.status_code = status
    result.headers['Content-Type'] = content_type
    result._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    return result


@pytest.fixture
def api(monkeypatch):
    settings = copy.deepcopy(UNASSIGN_CONFIG)
    settings.update(token_env='UNASSIGN_UNIT_TOKEN', random_seed=12, settle_seconds=0)
    settings['statuses']['rta'] = 'readytoassign'
    settings['assignment_after']['reading_radiologist'] = None
    settings['reset']['enabled'] = False
    monkeypatch.setenv('UNASSIGN_UNIT_TOKEN', 'offline-token')
    return UnassignAPI(Mock(), settings)


def row(case_id='101', **changes):
    return {'case_id': case_id, 'study_id': 1, 'case_status': 'readytoassign',
            'sub_status': None, 'reading_radiologist': 'reader',
            'patient_id': 'unchanged', **changes}


def initial():
    return {'lists': {'rta': Counter({'101': 1, '102': 1}), 'unassigned': Counter({'103': 1})},
            'details': {'101': [row()]}}


def test_selection_uses_unique_eligible_cases_without_replacement(api):
    api.lists = Mock(return_value={'rta': Counter({'101': 1, '102': 1, '103': 1, '104': 2}), 'unassigned': Counter()})
    api.read = lambda case_id: [row(case_id, case_status='unassigned' if case_id == '103' else 'readytoassign')]
    chosen = api.select(2)
    assert set(chosen) == {'101', '102'}
    with pytest.raises(pytest.fail.Exception, match='unused eligible'):
        api.select()


def test_fixed_selection_reuses_backend_case_and_never_replaces_moved_case(api):
    api.fixed_cases = {'php': '101', 'csharp': '102'}
    api.lists = Mock(return_value={
        'rta': Counter({'101': 1, '102': 1, '104': 1}), 'unassigned': Counter(),
    })
    api.read = Mock(side_effect=lambda case_id: [row(case_id)])
    assert api.select(backend='php') == ['101']
    assert api.select(backend='php') == ['101']
    assert api.select(backend='csharp') == ['102']
    api.lists.return_value = {
        'rta': Counter({'102': 1, '104': 1}), 'unassigned': Counter({'101': 1}),
    }
    api.read.side_effect = lambda case_id: [row(case_id, case_status='unassigned')]
    with pytest.raises(pytest.skip.Exception, match='no replacement'):
        api.select(backend='php')
    assert api.select(workflow='unassigned', backend='php') == ['101']
    assert all(call.args[0] in {'101', '102'} for call in api.read.call_args_list)


def test_bulk_selection_allocates_additional_cases_once_and_reuses_them(api):
    api.fixed_cases = {'php': '101', 'csharp': '102'}
    api.used = {'101', '102'}
    api.config['equivalence_fields'] = ['modality']
    api.lists = Mock(return_value={
        'rta': Counter({'101': 1, '102': 1, '104': 1, '105': 1}), 'unassigned': Counter(),
    })
    api.read = lambda case_id: [row(case_id, modality='CT')]
    first = api.select(2, backend='php')
    assert api.select(2, backend='php') == first
    second = api.select(2, backend='csharp')
    assert first[0] == '101' and second[0] == '102'
    assert len(set(first + second)) == 4
    assert api.select(backend='php') == ['101']


def test_case_reset_uses_supported_request_and_preserves_business_details(api):
    api.fixed_cases = {'php': '101', 'csharp': '102'}
    unassigned = {'rta': Counter(), 'unassigned': Counter({'101': 1})}
    ready = {'rta': Counter({'101': 1}), 'unassigned': Counter()}
    api.lists = Mock(side_effect=[unassigned, unassigned, ready])
    api.read = Mock(side_effect=[[row(case_status='unassigned')], [row()]])
    api.request = Mock(return_value=response({'response': {'error': 0}}))
    api.ensure_workflow(['101'], 'rta', 'php')
    api.request.assert_called_once_with(
        'php', C['reset']['path'].format(center_id=C['center_id']),
        method='POST', json={'case_list': [101]},
    )
    assert api.preparations == [{'case_ids': ['101'], 'workflow': 'rta'}]

    api.lists = Mock(side_effect=[unassigned, unassigned, ready])
    api.read = Mock(side_effect=[[row(case_status='unassigned')], [row(patient_id='changed')]])
    with pytest.raises(AssertionError, match='unrelated details'):
        api.ensure_workflow(['101'], 'rta', 'php')


def test_case_reset_cannot_touch_an_unselected_case(api):
    api.fixed_cases = {'php': '101', 'csharp': '102'}
    api.request = Mock()
    with pytest.raises(AssertionError, match='restricted to the selected'):
        api.ensure_workflow(['999'], 'rta', 'php')
    api.request.assert_not_called()


def test_procedure_refresh_allowed_only_during_rta_preparation(api):
    api.fixed_cases = {'php': '101', 'csharp': '102'}
    unassigned = {'rta': Counter(), 'unassigned': Counter({'101': 1})}
    ready = {'rta': Counter({'101': 1}), 'unassigned': Counter()}
    api.lists = Mock(side_effect=[unassigned, unassigned, ready])
    api.read = Mock(side_effect=[
        [row(case_status='unassigned', requested_procedure_code='old')],
        [row(requested_procedure_code='refreshed')],
    ])
    api.request = Mock(return_value=response({'response': {'error': 0}}))
    api.ensure_workflow(['101'], 'rta', 'php')
    assert api.preparations[-1]['refreshed_fields'] == ['requested_procedure_code']
    before = initial()
    before['details']['101'][0]['requested_procedure_code'] = 'refreshed'
    api.lists = Mock(return_value=unassigned)
    api.read = Mock(return_value=[row(case_status='unassigned', reading_radiologist=None,
                                    requested_procedure_code='unexpected')])
    with pytest.raises(AssertionError, match='requested_procedure_code'):
        api.verify(before, ['101'])


def test_insufficient_pool_does_not_reserve_partial_selection(api):
    api.lists = Mock(return_value={'rta': Counter({'101': 1}), 'unassigned': Counter()})
    api.read = lambda case_id: [row(case_id)]
    with pytest.raises(pytest.fail.Exception):
        api.select(2)
    assert not api.used


def test_parity_selection_requires_equivalent_details(api):
    api.lists = Mock(return_value={'rta': Counter({'101': 1, '102': 1}), 'unassigned': Counter()})
    api.config['equivalence_fields'] = ['modality']
    api.read = lambda case_id: [row(case_id, modality='CT' if case_id == '101' else 'MR')]
    assert api.select(equivalent_to=[row(modality='CT')]) == ['101']


def test_move_checks_assignment_and_unchanged_details(api):
    api.lists = Mock(return_value={'rta': Counter({'102': 1}), 'unassigned': Counter({'103': 1, '101': 1})})
    api.read = Mock(return_value=[row(case_status='unassigned', reading_radiologist=None)])
    api.verify(initial(), ['101'])
    api.read.return_value[0]['patient_id'] = 'unexpected-change'
    with pytest.raises(AssertionError, match='Unrelated'):
        api.verify(initial(), ['101'])


def test_success_message_cannot_hide_a_case_that_did_not_move(api):
    api.lists = Mock(return_value=initial()['lists'])
    with pytest.raises(AssertionError, match='membership'):
        api.verify(initial(), ['101'])


def test_move_requires_assignment_substatus_to_be_cleared(api):
    before = initial()
    before['details']['101'][0]['sub_status'] = 'case_revoked'
    api.lists = Mock(return_value={
        'rta': Counter({'102': 1}), 'unassigned': Counter({'103': 1, '101': 1}),
    })
    after = row(case_status='unassigned', reading_radiologist=None)
    api.read = Mock(return_value=[after])
    api.verify(before, ['101'])
    after['sub_status'] = 'case_revoked'
    with pytest.raises(AssertionError, match='Assignment field sub_status incorrect'):
        api.verify(before, ['101'])


def test_duplicate_destination_fails(api):
    api.lists = Mock(return_value={'rta': Counter({'102': 1}), 'unassigned': Counter({'103': 1, '101': 2})})
    with pytest.raises(AssertionError, match='membership'):
        api.verify(initial(), ['101'])


def test_selected_case_verification_allows_unrelated_worklist_activity(api):
    api.lists = Mock(return_value={
        'rta': Counter(), 'unassigned': Counter({'103': 1, '101': 1, '102': 1}),
    })
    api.read = Mock(return_value=[row(case_status='unassigned', reading_radiologist=None)])
    api.verify(initial(), ['101'])


def test_other_selected_case_must_remain_in_rta_during_partial_move(api):
    before = initial()
    before['details']['102'] = [row('102')]
    api.lists = Mock(return_value={
        'rta': Counter(), 'unassigned': Counter({'103': 1, '101': 1, '102': 1}),
    })
    api.read = Mock(return_value=[row(case_status='unassigned', reading_radiologist=None)])
    with pytest.raises(AssertionError, match='selected case 102'):
        api.verify(before, ['101'])


def test_rejected_request_must_preserve_details(api):
    api.lists = Mock(return_value=initial()['lists'])
    api.read = Mock(return_value=[row(reading_radiologist=None)])
    with pytest.raises(AssertionError, match='Rejected/cancelled'):
        api.verify(initial())


@pytest.mark.parametrize(
    'moved', UNASSIGN_PARAMETERS['viewer_link_movement']['values'],
    ids=UNASSIGN_PARAMETERS['viewer_link_movement']['ids'],
)
def test_regenerated_viewer_link_does_not_hide_business_changes(api, moved):
    before = initial()
    before['details']['101'][0]['study_viewer_link'] = 'https://viewer.invalid/old'
    after = row(study_viewer_link='https://viewer.invalid/new')
    lists = copy.deepcopy(before['lists'])
    if moved:
        del lists['rta']['101']
        lists['unassigned']['101'] = 1
        after.update(case_status='unassigned', reading_radiologist=None)
    api.lists = Mock(return_value=lists)
    api.read = Mock(return_value=[after])
    api.verify(before, ['101'] if moved else [])
    after['patient_id'] = 'unexpected-change'
    expected_error = 'Unrelated' if moved else 'Rejected/cancelled'
    with pytest.raises(AssertionError, match=expected_error):
        api.verify(before, ['101'] if moved else [])


def test_rejected_request_cannot_change_status_or_assignment(api):
    api.lists = Mock(return_value=initial()['lists'])
    for changes in ({'case_status': 'unassigned'}, {'reading_radiologist': None}):
        api.read = Mock(return_value=[row(**changes)])
        with pytest.raises(AssertionError, match='Rejected/cancelled'):
            api.verify(initial())


def test_http_200_success_is_not_accepted_as_rejection(api):
    with pytest.raises(AssertionError, match='contract mismatch'):
        contract(response({'response': {'error': 0}}), api.config['rejection'])
    contract(response({'response': {'error': 1}}), api.config['rejection'])
    contract(response('Forbidden', 403), api.config['rejection'])


def test_sse_reads_every_event_and_detects_application_errors(api):
    stream = 'data: {"content":[{"case_id":101}]}\n\ndata: {"response":{"error":1}}\n\ndata: [DONE]\n\n'
    result = response(stream, content_type='text/event-stream')
    assert len(decode(result)) == 2
    api.request = Mock(return_value=result)
    with pytest.raises(AssertionError, match='application error'):
        api.lists()


def test_truncated_worklist_fails_instead_of_using_partial_counts(api):
    api.config['list_params']['limit'] = 1
    api.request = Mock(return_value=response({'content': [{'case_id': 101}]}))
    with pytest.raises(AssertionError, match='truncated'):
        api.lists()


def test_mutation_encodes_invalid_id_and_removes_missing_auth(api, monkeypatch):
    monkeypatch.setenv(api.config['apis']['php']['base_url_env'], 'https://offline.invalid/api')
    api.session.request.return_value = response({})
    api.mutate('php', '!@#', token='')
    args, kwargs = api.session.request.call_args
    assert args[0] == api.config['method']
    expected_path = api.config['apis']['php']['path'].format(
        center_id=quote(str(api.config['center_id']), safe=''), case_id='%21%40%23',
    )
    assert args[1] == 'https://offline.invalid/api/' + expected_path.lstrip('/')
    assert 'Authorization' not in kwargs['headers']
    assert kwargs['allow_redirects'] is False


def test_transport_exception_does_not_expose_query_token(api):
    api.session.request.side_effect = requests.ConnectionError('https://example.invalid/?token=private')
    with pytest.raises(RuntimeError) as caught:
        api.request('php', '/worklist')
    assert 'private' not in str(caught.value)
