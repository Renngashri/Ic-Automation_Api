"""Read eligible critical findings from the IC Completed worklist."""
import json
import os
from pathlib import Path

import pytest
import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / '.env')

with (Path(__file__).resolve().parents[1] / 'config.json').open(encoding='utf-8') as config_file:
    _config = json.load(config_file)
RESOLVE_ISSUE_CONFIG = _config['RESOLVE_ISSUE_CONFIG']
RESOLVE_ISSUE_SCENARIOS = _config['RESOLVE_ISSUE_SCENARIOS']
from swagger_report import capture_response


def normalized(value):
    return ''.join(character for character in str(value).casefold() if character.isalnum())


def case_records(value, case_id_field):
    records = []

    def visit(item):
        if isinstance(item, dict):
            if case_id_field in item:
                records.append(item)
            for child in item.values():
                if isinstance(child, (dict, list)):
                    visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)

    visit(value)
    return records


def eligible_case_records(records, config):
    eligible_types = {
        normalized(value) for value in config['eligible_finding_types']
    }
    return [
        row for row in records
        if row.get(config['case_id_field']) is not None
        and str(row[config['case_id_field']]).isdigit()
        and normalized(row.get(config['critical_finding_type_field'])) in eligible_types
    ]


def login_completed_worklist_user(config):
    from playwright.sync_api import sync_playwright

    auth = config['authentication']
    username = os.getenv(auth['username_env'], '').strip()
    password = os.getenv(auth['password_env'], '')
    login_url = os.getenv(auth['login_url_env'], '').strip()
    missing = [
        env_name for env_name, value in (
            (auth['username_env'], username),
            (auth['password_env'], password),
            (auth['login_url_env'], login_url),
        ) if not value
    ]
    if missing:
        raise RuntimeError(
            'Set the IC login credentials and URL in the environment: '
            + ', '.join(missing)
        )

    step = 'launch browser'
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_default_timeout(auth['timeout_ms'])
                step = 'open login page'
                page.goto(login_url)
                step = 'enter username'
                page.locator(auth['username_selector']).fill(username)
                page.locator(auth['email_submit_selector']).click()
                step = 'select Imaging Center account'
                page.locator(auth['account_choice_selector']).click()
                step = 'enter password'
                page.locator(auth['password_selector']).fill(password)
                page.locator(auth['login_submit_selector']).click()
                step = 'wait for authenticated session'
                page.wait_for_function(
                    '''keys => sessionStorage.getItem(keys.user) !== null
                        && localStorage.getItem(keys.token) !== null''',
                    arg={
                        'user': auth['logged_in_storage_key'],
                        'token': auth['token_storage_key'],
                    },
                )
                user = page.evaluate(
                    'key => JSON.parse(sessionStorage.getItem(key))',
                    auth['logged_in_storage_key'],
                )
                assert user.get('email', '').casefold() == username.casefold(), (
                    'Logged-in account does not match the configured username'
                )
                token = page.evaluate(
                    'key => localStorage.getItem(key)', auth['token_storage_key']
                )
                if not token:
                    raise RuntimeError('IC login did not issue an API token')
                return token
            finally:
                browser.close()
    except Exception as exc:
        raise RuntimeError(
            f'IC login failed at {step} ({type(exc).__name__})'
        ) from None


class CompletedWorklistAPI:
    def __init__(self, token):
        self.config = RESOLVE_ISSUE_CONFIG
        self.token = token
        self.center_id = int(os.getenv(
            self.config['center_id_env'], str(self.config['center_id'])
        ))
        self.session = requests.Session()

    def request(
        self, backend, method, path, report_item=None, *,
        authenticated=True, json_body=None,
    ):
        config = self.config
        api = config['apis'][backend]
        base_url = os.getenv(api['base_url_env'], '').strip()
        if not base_url:
            pytest.fail(f'Set {api["base_url_env"]} in the environment')
        headers = {'Accept': 'application/json'}
        if authenticated and self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        kwargs = {
            'headers': headers,
            'timeout': config['timeout_seconds'],
            'allow_redirects': False,
        }
        if json_body is not None:
            kwargs['json'] = json_body
        try:
            response = self.session.request(
                method,
                base_url.rstrip('/') + '/' + path.lstrip('/'),
                **kwargs,
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                f'Resolve Issue {backend} request failed ({type(exc).__name__})'
            ) from None
        if report_item is not None:
            capture_response(report_item, response, backend)
        return response

    def completed_worklist(self, report_item, center_id=None):
        config = self.config
        center_id = self.center_id if center_id is None else int(center_id)
        path = self.config['worklist_path'].format(center_id=center_id)
        response = self.request('php', 'GET', path, report_item)
        assert response.status_code in config['success_statuses'], (
            f'Completed worklist returned HTTP {response.status_code}'
        )
        try:
            body = response.json()
        except ValueError:
            pytest.fail('Completed worklist did not return JSON')
        envelope = body.get('response', body) if isinstance(body, dict) else body
        if isinstance(envelope, dict):
            assert envelope.get('error') not in (1, True, '1'), (
                'Completed worklist returned an application error'
            )
            assert str(envelope.get('success', '')).casefold() != 'false', (
                'Completed worklist returned success=false'
            )
        return case_records(body, config['case_id_field'])

    def resolve(self, backend, case_id, center_id, resolve_note, report_item,
                *, authenticated=True, omit_fields=()):
        config = self.config
        api = config['apis'][backend]
        payload = {
            config['center_id_field']: center_id,
            config['case_id_field']: case_id,
            'resolve_note': resolve_note,
        }
        for field in omit_fields:
            payload.pop(field, None)
        return self.request(
            backend, 'POST', api['resolve_path'], report_item,
            authenticated=authenticated, json_body=payload,
        )

    @staticmethod
    def response_is_rejected(response, label):
        if response.status_code >= 400:
            return True
        if not response.content:
            return False
        try:
            body = response.json()
        except ValueError:
            pytest.fail(f'{label} did not return JSON')
        envelope = body.get('response', body) if isinstance(body, dict) else body
        if not isinstance(envelope, dict):
            return False
        return (
            envelope.get('error') not in (None, 0, False, '0', '')
            or str(envelope.get('success', '')).casefold() == 'false'
        )

    def assert_rejected(self, response, label):
        assert response.status_code in self.config['rejection_statuses'], (
            f'{label} returned unexpected HTTP {response.status_code}'
        )
        if response.status_code in self.config['success_statuses']:
            assert self.response_is_rejected(response, label), (
                f'{label} returned HTTP {response.status_code} without an '
                'application-level rejection'
            )

    def finding_is_active(self, case_id, center_id, report_item):
        records = self.completed_worklist(report_item, center_id)
        return any(
            str(row.get(self.config['case_id_field'])) == str(case_id)
            for row in eligible_case_records(records, self.config)
        )


def unique_eligible_cases(records, config):
    unique = {}
    for row in eligible_case_records(records, config):
        unique.setdefault(str(row[config['case_id_field']]), row)
    return list(unique.values())


@pytest.fixture(scope='module')
def completed_worklist_api():
    return CompletedWorklistAPI(login_completed_worklist_user(RESOLVE_ISSUE_CONFIG))


@pytest.mark.live
@pytest.mark.parametrize('scenario', tuple(f'CRI_{number:03d}' for number in range(1, 5)))
def test_completed_worklist_urgent_or_emergent_finding(
    scenario, completed_worklist_api, request
):
    config = RESOLVE_ISSUE_CONFIG
    records = completed_worklist_api.completed_worklist(request.node)
    matches = eligible_case_records(records, config)
    assert matches, (
        'No case with an Urgent Finding or Emergent Finding and numeric case_id '
        'was found in the IC Completed worklist'
    )


@pytest.fixture
def resolve_issue_case_pool(completed_worklist_api, scenario):
    config = RESOLVE_ISSUE_CONFIG
    scenarios = (scenario,)
    configured = config['scenario_case_ids']
    selected = {}
    used = set()
    for scenario in scenarios:
        selected[scenario] = {}
        for backend, api in config['apis'].items():
            case_id = configured.get(scenario, {}).get(backend)
            if isinstance(case_id, bool) or not str(case_id).isdigit() or int(case_id) <= 0:
                pytest.fail(f'Configure scenario_case_ids[{scenario!r}][{backend!r}] in config.json')
            assert str(case_id) not in used, 'Resolve Issue scenarios require distinct case IDs'
            records = completed_worklist_api.completed_worklist(None, api['center_id'])
            candidates = unique_eligible_cases(records, config)
            matches = [row for row in candidates if str(row[config['case_id_field']]) == str(case_id)]
            assert len(matches) == 1, f'{scenario}/{backend}: configured case {case_id} is not eligible in the worklist'
            selected[scenario][backend] = matches[0]
            used.add(str(case_id))
    return selected


def add_resolve_issue_properties(request, scenario, cases):
    config = RESOLVE_ISSUE_CONFIG
    spec = RESOLVE_ISSUE_SCENARIOS[scenario]
    request.node.user_properties.extend((
        ('TestCase ID', scenario),
        ('Test Scenario', spec['Test Scenario']),
        ('Preconditions', spec['Preconditions']),
        ('Test Steps', spec['Test Steps']),
        ('Expected Result', spec['Expected Result']),
        ('selected_php_case_id', cases['php'][config['case_id_field']]),
        ('selected_csharp_case_id', cases['csharp'][config['case_id_field']]),
    ))


@pytest.mark.live
@pytest.mark.parametrize(
    'scenario', tuple(f'CRI_{number:03d}' for number in range(5, 9))
)
def test_resolve_issue_validation_scenarios(
    scenario, resolve_issue_case_pool, completed_worklist_api, request
):
    config = RESOLVE_ISSUE_CONFIG
    cases = resolve_issue_case_pool[scenario]
    add_resolve_issue_properties(request, scenario, cases)

    for backend, case in cases.items():
        api_config = config['apis'][backend]
        case_id = case[config['case_id_field']]
        center_id = api_config['center_id']
        assert completed_worklist_api.finding_is_active(
            case_id, center_id, request.node
        ), f'{backend.upper()} case {case_id} was not an active critical finding'

        if scenario == 'CRI_005':
            response = completed_worklist_api.resolve(
                backend, case_id, center_id, '', request.node
            )
            rejected = completed_worklist_api.response_is_rejected(
                response, f'{backend.upper()} empty-note request'
            )
            if rejected:
                completed_worklist_api.assert_rejected(
                    response, f'{backend.upper()} empty-note request'
                )
            else:
                assert response.status_code in config['success_statuses'], (
                    f'{backend.upper()} empty-note request returned '
                    f'HTTP {response.status_code}'
                )
            active_after = completed_worklist_api.finding_is_active(
                case_id, center_id, request.node
            )
            assert active_after is rejected, (
                f'{backend.upper()} empty-note response and finding state disagree'
            )
        elif scenario == 'CRI_006':
            backend_guard_cases = [
                scenario_cases[backend]
                for scenario_cases in resolve_issue_case_pool.values()
            ]
            for guard_case in backend_guard_cases:
                guard_id = guard_case[config['case_id_field']]
                assert completed_worklist_api.finding_is_active(
                    guard_id, center_id, request.node
                ), f'{backend.upper()} guard case {guard_id} was not active'
            response = completed_worklist_api.resolve(
                backend, config['invalid_case_id'], center_id,
                'resolve issue negative test', request.node,
            )
            completed_worklist_api.assert_rejected(
                response, f'{backend.upper()} invalid-case request'
            )
            for guard_case in backend_guard_cases:
                guard_id = guard_case[config['case_id_field']]
                assert completed_worklist_api.finding_is_active(
                    guard_id, center_id, request.node
                ), (
                    f'{backend.upper()} invalid-case request changed guard '
                    f'case {guard_id}'
                )
        elif scenario == 'CRI_007':
            for missing_field in ('case_id', 'img_center_id'):
                response = completed_worklist_api.resolve(
                    backend, case_id, center_id, 'resolve issue negative test',
                    request.node, omit_fields=(missing_field,),
                )
                completed_worklist_api.assert_rejected(
                    response,
                    f'{backend.upper()} request without {missing_field}',
                )
            assert completed_worklist_api.finding_is_active(
                case_id, center_id, request.node
            ), f'{backend.upper()} missing-fields requests changed case {case_id}'
        else:
            response = completed_worklist_api.resolve(
                backend, case_id, center_id, 'unauthenticated request',
                request.node, authenticated=False,
            )
            completed_worklist_api.assert_rejected(
                response, f'{backend.upper()} unauthenticated request'
            )
            assert completed_worklist_api.finding_is_active(
                case_id, center_id, request.node
            ), f'{backend.upper()} unauthenticated request changed case {case_id}'


def test_completed_worklist_uses_get_with_environment_login_token(monkeypatch):
    api = object.__new__(CompletedWorklistAPI)
    api.config = RESOLVE_ISSUE_CONFIG
    api.center_id = 4159
    api.token = 'test-login-token'

    class FakeResponse:
        status_code = 200
        headers = {'Content-Type': 'application/json'}
        request = requests.Request('GET', 'https://uat.docpanel.com/test').prepare()

        @staticmethod
        def json():
            return {'content': []}

    class FakeSession:
        def __init__(self):
            self.kwargs = None

        def request(self, method, url, **kwargs):
            self.kwargs = (method, url, kwargs)
            return FakeResponse()

    api.session = FakeSession()
    monkeypatch.setattr(
        'test_ic_module_resolve_issue.capture_response', lambda *args: None
    )

    assert api.completed_worklist(object()) == []
    method, url, kwargs = api.session.kwargs
    assert method == 'GET'
    assert url.endswith('/case/imaging_center/completed/4159')
    assert kwargs['headers']['Authorization'] == 'Bearer test-login-token'


def test_eligible_case_records_require_urgent_or_emergent_type_and_numeric_id():
    rows = [
        {'case_id': 123, 'critical_finding_type': 'Urgent Finding'},
        {'case_id': '456', 'critical_finding_type': 'Emergent Finding'},
        {'case_id': 789, 'critical_finding_type': 'Critical Finding'},
        {'case_id': 'invalid', 'critical_finding_type': 'Urgent Finding'},
        {'critical_finding_type': 'Emergent Finding'},
    ]

    assert eligible_case_records(rows, RESOLVE_ISSUE_CONFIG) == rows[:2]
