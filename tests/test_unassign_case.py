"""Unassign scenarios and offline checks; use --run-live for UAT scenarios."""
import base64
import copy
import json
import os
import random
import time
import uuid
from collections import Counter
from contextlib import suppress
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
UNASSIGN_TEST_CASES = _config['UNASSIGN_TEST_CASES']
BACKENDS = ['csharp']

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
        self.api_activity = None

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
        selected_center_id = self.config['center_id'] if center_id is None else center_id
        path = self.config['apis'][backend]['path'].format(
            center_id=quote(str(selected_center_id), safe=''),
            case_id=quote(str(case_id), safe=''),
        )
        api = self.config['apis'][backend]
        base = os.getenv(api['base_url_env'], '').strip().rstrip('/')
        url = base + '/' + path.lstrip('/')
        activity = self.api_activity
        if activity is not None:
            # Replace this backend's planned report row with the real request,
            # including a transport-error row if the request cannot connect.
            activity[:] = [
                call for call in activity
                if not (call.get('planned') and call.get('backend') == backend)
            ]
        try:
            response = self.request(backend, path, token=token, method=self.config['method'])
        except Exception as exc:
            if activity is not None:
                activity.append({
                    'operation': f'Unassign Case API ({backend.upper()})',
                    'backend': backend,
                    'method': self.config['method'],
                    'url': url,
                    'inputs': {'center_id': selected_center_id, 'case_id': case_id},
                    'response_message': str(exc),
                })
            raise

        if activity is not None:
            try:
                body = response.json()
            except (ValueError, requests.RequestException):
                body = None
            metadata = body.get('response') if isinstance(body, dict) else None
            response_body = body
            message = ''
            if isinstance(metadata, dict):
                message = str(metadata.get('message') or metadata.get('sys_msg') or '')
            activity.append({
                'operation': f'Unassign Case API ({backend.upper()})',
                'backend': backend,
                'method': self.config['method'],
                'url': url,
                'inputs': {'center_id': selected_center_id, 'case_id': case_id},
                'http_status': response.status_code,
                'response_message': message or response.reason,
                'response_body': json.dumps(response_body, ensure_ascii=False) if response_body is not None else response.text,
            })
        return response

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
        available = available[:self.config['max_candidates']]
        random.Random(self.config.get('random_seed')).shuffle(available)
        chosen = []
        for case_id in available:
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


def _unassign_activity(api, method, path, response, inputs, *, visible=False, body=None):
    """Keep setup GETs hidden and show reads that verify a completed action."""
    if api.api_activity is None:
        return
    base = os.getenv(C['apis']['csharp']['base_url_env'], '').strip().rstrip('/')
    api.api_activity.append({
        'operation': 'Unassign Case Verification (C#)' if method.upper() == 'GET'
                     else 'Unassign Case API (C#)',
        'backend': 'csharp',
        'method': method.upper(),
        'url': base + '/' + path.lstrip('/'),
        'http_status': response.status_code,
        'inputs': inputs,
        'response_message': response.reason,
        'response_body': json.dumps(body, ensure_ascii=False) if body is not None else '',
        'omit_from_report': not visible,
    })


def _unassign_json(response, scenario, action):
    try:
        return response.json()
    except ValueError:
        pytest.fail(
            f'{scenario} {action} returned HTTP {response.status_code} '
            'with a non-JSON response; expected the configured C# API JSON contract.'
        )


def _unassign_case_record(body, scenario):
    path = C['apis']['csharp']['case_number_lookup']['case_record_path']
    try:
        row = value(body, path)
    except (KeyError, IndexError, TypeError, ValueError):
        row = None
    if not isinstance(row, dict):
        candidates = records(body, C['id_field'])
        row = candidates[0] if candidates else None
    if not isinstance(row, dict):
        pytest.fail(f'{scenario} case lookup response did not contain a case record.')
    return row


def _unassign_get(api, path, scenario, action, inputs, *, visible=False, detail=False):
    response = api.request('csharp', path)
    body = _unassign_json(response, scenario, action)
    _unassign_activity(api, 'GET', path, response, inputs, visible=visible)
    assert response.status_code == 200, (
        f'{scenario} {action} GET returned HTTP {response.status_code}; expected HTTP 200.'
    )
    application_ok(body)
    if detail:
        row = _unassign_case_record(body, scenario)
        if visible and api.api_activity:
            api.api_activity[-1]['response_body'] = json.dumps(
                {'case': _unassign_report_detail(row)}, ensure_ascii=False,
            )
        return row
    return body


def _unassign_worklist_ids(api, workflow, scenario, *, visible):
    worklist_paths = {**C.get('lookup_worklists', {}), **C['worklists']}
    path = worklist_paths[workflow].format(center_id=C['center_id'])
    body = _unassign_get(
        api, path, scenario, f'{workflow} worklist verification',
        {'center_id': C['center_id'], 'worklist': workflow}, visible=visible,
    )
    rows = records(body, C['id_field'])
    return Counter(str(row[C['id_field']]) for row in rows)


def _unassign_report_detail(row):
    fields = [C['id_field'], 'case_number', C['status_field'], 'sub_status']
    return {field: row.get(field) for field in fields if field in row}


def _unassign_verify_after(api, scenario, case_records, before_rows, *, expect_moved):
    is_unassigned_case = scenario == 'NEG-06'
    for old in case_records:
        case_id = str(old[C['id_field']])
        path = C['apis']['csharp']['case_detail_path'].format(case_id=quote(case_id, safe=''))
        final = _unassign_get(
            api, path, scenario, 'case details after action',
            {'case_id': case_id, 'case_number': old.get('case_number')},
            visible=True, detail=True,
        )
        status = str(final.get(C['status_field'], '')).casefold()
        expected_status = (
            C['statuses']['unassigned']
            if (expect_moved or is_unassigned_case)
            else str(before_rows[case_id].get(C['status_field'], C['statuses']['rta']))
        ).casefold()
        assert status == expected_status, (
            f'{scenario} case {case_id} has case_status={status!r}; '
            f'expected {expected_status!r} after the action.'
        )
        if scenario == 'POS-12':
            compare_details(
                [final], [before_rows[case_id]],
                C['mutable_detail_fields'] + C.get('volatile_detail_fields', []),
                f'{scenario} changed case fields beyond the configured unassign fields.',
            )
    rta = _unassign_worklist_ids(api, 'rta', scenario, visible=True)
    unassigned = _unassign_worklist_ids(api, 'unassigned', scenario, visible=True)
    posted = _unassign_worklist_ids(api, 'posted', scenario, visible=True)
    for old in case_records:
        case_id = str(old[C['id_field']])
        old_status = str(before_rows[case_id].get(C['status_field'], '')).casefold()
        expected_rta = 1 if (
            not expect_moved and not is_unassigned_case
            and old_status == C['statuses']['rta'].casefold()
        ) else 0
        expected_unassigned = 1 if (expect_moved or is_unassigned_case) else 0
        expected_posted = 1 if (
            not expect_moved and not is_unassigned_case and old_status == 'posted'
        ) else 0
        assert rta[case_id] == expected_rta, (
            f'{scenario} case {case_id} occurs {rta[case_id]} time(s) in RTA; '
            f'expected {expected_rta}.'
        )
        assert unassigned[case_id] == expected_unassigned, (
            f'{scenario} case {case_id} occurs {unassigned[case_id]} time(s) in '
            f'Unassigned; expected {expected_unassigned}.'
        )
        assert posted[case_id] == expected_posted, (
            f'{scenario} case {case_id} occurs {posted[case_id]} time(s) in '
            f'Posted; expected {expected_posted}.'
        )


@pytest.mark.live
@pytest.mark.parametrize('scenario', list(UNASSIGN_TEST_CASES))
def test_unassign_case_csharp_tc(scenario, unassign_api, request):
    """Run Unassign TCs using their intended API and report only that API."""
    api = unassign_api
    api.active_backend = 'csharp'
    api.read_backend = 'csharp'
    backend = 'php' if scenario in {'POS-01', 'POS-04'} else 'csharp'

    def mutate_selected(row, *, center_id=None, token=None):
        response = api.mutate(
            backend, row[C['id_field']], center_id=center_id, token=token,
        )
        if api.api_activity:
            api.api_activity[-1].setdefault('inputs', {})['case_number'] = row.get('case_number')
        return response

    # Former parity cases now validate C# only. PHP-only cases remain active
    # and validate their PHP response and resulting worklist state.
    skip_reasons = {
        'POS-07': 'UI Actions-menu visibility requires a browser; no API endpoint can verify this scenario.',
        'POS-08': 'UI confirmation popup requires a browser; no API request was sent.',
    }
    if scenario in skip_reasons:
        pytest.skip(skip_reasons[scenario])

    counts = {'POS-04': 3, 'POS-05': 3, 'POS-06': 3, 'POS-10': 3}
    count = counts.get(scenario, 1)
    if scenario in {'NEG-01', 'NEG-02'}:
        count = 0

    if scenario == 'NEG-01':
        invalid_id = str(C['negative_inputs']['NEG-01']['case_id'])
        response = api.mutate('csharp', invalid_id)
        contract(response, C['rejection'])
        for workflow in ('rta', 'unassigned'):
            current = _unassign_worklist_ids(api, workflow, scenario, visible=True)
            assert current[invalid_id] == 0, (
                f'{scenario} nonexistent ID {invalid_id} unexpectedly appears in {workflow}.'
            )
        return
    if scenario == 'NEG-02':
        for invalid_id in C['negative_inputs']['NEG-02']['case_ids']:
            response = api.mutate('csharp', invalid_id)
            contract(response, C['rejection'])
        for workflow in ('rta', 'unassigned'):
            current = _unassign_worklist_ids(api, workflow, scenario, visible=True)
            for invalid_id in C['negative_inputs']['NEG-02']['case_ids']:
                assert current[str(invalid_id)] == 0, (
                    f'{scenario} invalid ID {invalid_id!r} unexpectedly appears in {workflow}.'
                )
        return

    workflow = 'unassigned' if scenario == 'NEG-06' else 'rta'
    case_ids = api.select(count, workflow=workflow, backend='csharp') if count else []
    cases = []
    for case_id in case_ids:
        details = api.read(case_id)
        assert details, f'{scenario} selected case {case_id} has no detail record.'
        row = dict(details[0])
        row[C['id_field']] = str(case_id)
        cases.append(row)

    if scenario == 'NEG-06':
        if any(str(row.get(C['status_field'], '')).casefold() != C['statuses']['unassigned'].casefold() for row in cases):
            pytest.skip('Randomly selected case is not currently Unassigned; no mutation was sent.')
    else:
        for row in cases:
            if str(row.get(C['status_field'], '')).casefold() != C['statuses']['rta'].casefold():
                pytest.skip(
                    f'Randomly selected case_id={row[C["id_field"]]} is not in Ready to Assign; '
                    'no mutation was sent.'
                )

    before_rows = {str(row[C['id_field']]): row for row in cases}
    if scenario == 'POS-12':
        # Compare like-for-like detail records before and after the mutation.
        for row in cases:
            case_id = str(row[C['id_field']])
            detail_rows = api.read(case_id)
            assert detail_rows, f'{scenario} has no pre-action detail for case {case_id}.'
            before_rows[case_id] = detail_rows[0]
    # Snapshot both worklists before mutation, but do not include setup reads
    # in the report's API-call table.
    before_lists = {
        workflow: _unassign_worklist_ids(api, workflow, scenario, visible=False)
        for workflow in ('rta', 'unassigned', 'posted')
    }
    for row in cases:
        case_id = str(row[C['id_field']])
        if scenario != 'NEG-06':
            assert before_lists['rta'][case_id] == 1 and before_lists['unassigned'][case_id] == 0, (
                f'{scenario} precondition failed for case {case_id}: expected one RTA entry '
                'and no Unassigned entry.'
            )

    if scenario == 'NEG-03':
        for center_key, center_id in C['negative_inputs']['NEG-03']['center_ids'].items():
            response = mutate_selected(cases[0], center_id=center_id)
            contract(response, C['rejection'])
        _unassign_verify_after(api, scenario, cases, before_rows, expect_moved=False)
        return

    if scenario == 'NEG-04':
        token_cases = C['negative_inputs']['NEG-04']['tokens']
        for token_name in ('missing', 'invalid'):
            token = token_cases[token_name]
            response = mutate_selected(cases[0], token=token)
            contract(response, C['rejection'])
        expired_env = token_cases['expired_env']
        expired = os.getenv(expired_env, '').strip()
        if expired:
            response = mutate_selected(cases[0], token=expired)
            contract(response, C['rejection'])
        else:
            request.node.user_properties.append(('auth_variant_skipped', f'{expired_env} is not configured'))
        _unassign_verify_after(api, scenario, cases, before_rows, expect_moved=False)
        return

    if scenario == 'NEG-06':
        response = mutate_selected(cases[0])
        contract(response, C['repeat_response'])
        _unassign_verify_after(api, scenario, cases, before_rows, expect_moved=False)
        return

    if scenario in {'POS-01', 'POS-02', 'POS-03', 'POS-04', 'POS-05', 'POS-06', 'POS-09', 'POS-10', 'POS-11', 'POS-12'}:
        responses = [mutate_selected(row) for row in cases]
        for response in responses:
            contract(response, C['success'])
        _unassign_verify_after(api, scenario, cases, before_rows, expect_moved=True)


@pytest.fixture(autouse=True)
def supplied_test_case(request):
    if 'live' not in request.node.keywords:
        return
    scenario = request.node.callspec.params['scenario']
    assert scenario in UNASSIGN_TEST_CASES, 'Scenario is missing from the supplied testcase table'
    case = UNASSIGN_TEST_CASES[scenario]
    report_fields = (
        'TestCase ID', 'Test Scenario', 'Preconditions', 'Test Steps',
        'Expected Result', 'Priority', 'Test Type',
    )
    request.node.user_properties.extend(
        (key, case.get(key, scenario if key == 'TestCase ID' else ''))
        for key in report_fields
    )
    # Put intended API endpoints on the report before any setup can fail (for
    # example, a browser launch failure before the API mutation is attempted).
    params = request.node.callspec.params
    test_name = request.node.originalname
    backends = []
    if test_name == 'test_api_parity':
        backends = ['csharp']
    elif test_name == 'test_unassign_case_csharp_tc' and scenario in {'POS-01', 'POS-04'}:
        backends = ['php']
    elif test_name == 'test_unassign_case_csharp_tc' and scenario in {
        'POS-02', 'POS-03', 'POS-05', 'POS-06', 'POS-09', 'POS-10', 'POS-11', 'POS-12',
        'NEG-01', 'NEG-02', 'NEG-03', 'NEG-04', 'NEG-06',
    }:
        backends = ['csharp']
    elif test_name in {
        'test_api_unassign', 'test_nonexistent_id', 'test_invalid_id',
        'test_center_validation', 'test_authentication', 'test_already_unassigned',
    } and params.get('backend') in C['apis']:
        backends = [params['backend']]
    elif test_name == 'test_browser_unassign' and scenario not in {'POS-07', 'POS-08'}:
        backends = ['php']

    planned_calls = []
    configured_cases = {}
    for backend in backends:
        api = C['apis'][backend]
        case_id = configured_cases.get(backend, '<selected case ID>')
        base = os.getenv(api['base_url_env'], '').strip().rstrip('/')
        endpoint = api['path'].format(
            center_id=C['center_id'], case_id=case_id
        )
        url = (base + '/' if base else f"<{api['base_url_env']}>/") + endpoint.lstrip('/')
        planned_calls.append({
            'operation': f"Unassign Case API ({backend.upper()}) — not sent",
            'backend': backend,
            'method': C['method'],
            'url': url,
            'inputs': {'center_id': C['center_id'], 'case_id': case_id},
            'response_message': 'Request not sent: test stopped before sending the API request.',
            'planned': True,
        })
    if planned_calls:
        request.node.api_activity = planned_calls

    # The live C# TC runner selects eligible cases from the configured
    # worklists; it does not depend on per-TC case-number inputs.


@pytest.fixture(scope='module')
def _unassign_api_session(request):
    if hasattr(request.config, 'workerinput'):
        pytest.fail('Run Unassign serially: the selected cases are shared between scenarios')
    with requests.Session() as session:
        api = UnassignAPI(session)
        if C['reuse_selected_cases']:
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
        yield api


@pytest.fixture
def unassign_api(_unassign_api_session, request):
    api = _unassign_api_session
    if not isinstance(getattr(request.node, 'api_activity', None), list):
        request.node.api_activity = []
    api.api_activity = request.node.api_activity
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
@pytest.mark.parametrize('scenario,backend,count', [])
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
@pytest.mark.parametrize('scenario,count', [])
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
@pytest.mark.parametrize('scenario,mode,count', [])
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
@pytest.mark.parametrize('scenario', [])
@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('case_id', [])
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
@pytest.mark.parametrize('scenario', [])
@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('invalid_id', [])
def test_invalid_id(unassign_api, request, scenario, backend, invalid_id):
    api = unassign_api
    before = api.before(selected(api, request))
    response = api.mutate(backend, invalid_id)
    api.verify(before)
    contract(response, C['rejection'])


@pytest.mark.live
@pytest.mark.parametrize('scenario', [])
@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('center_key,center_id', [])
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
@pytest.mark.parametrize('scenario', [])
@pytest.mark.parametrize('backend', BACKENDS)
@pytest.mark.parametrize('auth,token_setting', [])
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
@pytest.mark.parametrize('scenario', [])
@pytest.mark.parametrize('backend', BACKENDS)
def test_already_unassigned(unassign_api, request, scenario, backend):
    expected = configured(C['repeat_response'], 'repeat_response')
    api = unassign_api
    ids = selected(api, request, workflow='unassigned')
    before = api.before(ids)
    response = api.mutate(backend, ids[0])
    api.verify(before)
    contract(response, expected)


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


def test_detail_read_accepts_case_without_study_id(api):
    detail = row()
    detail.pop('study_id')
    api.request = Mock(return_value=response({'data': {'case': detail}}))

    assert api.read('101') == [detail]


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
    'moved', [False, True],
    ids=['rejected', 'successful'],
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
