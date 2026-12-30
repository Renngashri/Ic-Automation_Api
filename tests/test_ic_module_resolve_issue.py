"""Configured IC critical-finding scenarios; live requests require --run-live."""
import json
import os
from pathlib import Path
from urllib.parse import quote

import pytest
import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / '.env')
with (ROOT / 'config.json').open(encoding='utf-8') as stream:
    settings = json.load(stream)
CONFIG = settings['RESOLVE_ISSUE_CONFIG']
SCENARIOS = settings['RESOLVE_ISSUE_SCENARIOS']


def decode(response, label):
    try:
        if 'text/event-stream' in response.headers.get('Content-Type', '').lower():
            events = []
            for block in response.text.split('\n\n'):
                data = '\n'.join(line[5:].lstrip() for line in block.splitlines() if line.startswith('data:'))
                if data and data != '[DONE]':
                    events.append(json.loads(data))
            return events
        return response.json()
    except (ValueError, TypeError):
        pytest.fail(f'{label}: response is not valid JSON.', pytrace=False)


def records(body):
    if isinstance(body, dict):
        if 'case_id' in body:
            return [body]
        return [row for child in body.values() for row in records(child)]
    if isinstance(body, list):
        return [row for child in body for row in records(child)]
    return []


def envelope(body):
    if not isinstance(body, dict):
        return {}
    return body.get('response', body) if isinstance(body.get('response', body), dict) else {}


def assert_success(response, label):
    assert response.status_code == 200, f'{label}: expected HTTP 200, got HTTP {response.status_code}.'
    body = decode(response, label)
    data = envelope(body)
    assert 'error' in data and data['error'] in (0, False, '0'), (
        f'{label}: expected application error=0, got {data.get("error")!r}; message={data.get("message", "")}.'
    )


def assert_rejected(response, label, statuses=None):
    statuses = statuses or (200, 400, 401, 403, 404, 422)
    assert response.status_code in statuses, f'{label}: unexpected HTTP {response.status_code}; expected {list(statuses)}.'
    if response.status_code == 200:
        data = envelope(decode(response, label))
        assert data.get('error') not in (None, 0, False, '0', '') or str(data.get('success', '')).lower() == 'false', (
            f'{label}: HTTP 200 did not contain an application rejection; message={data.get("message", "")}.'
        )


class ResolveAPI:
    def __init__(self, token, node, case_number):
        self.token = token.removeprefix('Bearer ').strip()
        self.node = node
        self.case_number = case_number
        self.case_id = None
        self.center_id = int(os.getenv(CONFIG['center_id_env'], str(CONFIG['center_id'])))
        self.session = requests.Session()
        self.base = os.getenv(CONFIG['apis']['csharp']['base_url_env'], '').strip().rstrip('/')
        self.php_base = os.getenv(CONFIG['apis']['php']['base_url_env'], '').strip().rstrip('/')
        assert self.base and self.php_base, 'Set UAT_RESOLVE_ISSUE_CSHARP_BASE_URL and UAT_API_BASE_URL.'
        self.node.api_activity = []

    def request(self, method, url, *, payload=None, authenticated=True, show=False, operation='API'):
        headers = {'Accept': 'application/json'}
        if authenticated:
            headers['Authorization'] = 'Bearer ' + self.token
        try:
            response = self.session.request(method, url, headers=headers, json=payload,
                                            timeout=CONFIG['timeout_seconds'], allow_redirects=False)
        except requests.RequestException as exc:
            if show:
                self.node.api_activity.append({'operation': operation, 'method': method, 'url': url,
                    'inputs': {'case_number': self.case_number, 'case_id': self.case_id, 'body': payload},
                    'response_message': f'Transport failed: {type(exc).__name__}'})
            pytest.fail(f'{operation}: transport failed ({type(exc).__name__}).', pytrace=False)
        if show:
            try:
                body = response.json()
                text = json.dumps(body, ensure_ascii=False)
            except ValueError:
                text = response.text
            self.node.api_activity.append({'operation': operation, 'backend': 'csharp', 'method': method,
                'url': url, 'http_status': response.status_code,
                'inputs': {'case_number': self.case_number, 'case_id': self.case_id, 'body': payload},
                'response_message': text or response.reason, 'response_body': text})
        return response

    def find_case(self):
        url = self.php_base + CONFIG['worklist_path'].format(center_id=self.center_id)
        response = self.request('GET', url)
        assert response.status_code == 200, f'Completed worklist returned HTTP {response.status_code}; expected 200.'
        body = decode(response, 'Completed worklist')
        assert envelope(body).get('error') not in (1, True, '1'), 'Completed worklist returned an application error.'
        assert str(envelope(body).get('success', '')).lower() != 'false', 'Completed worklist returned success=false.'
        matches = [row for row in records(body) if str(row.get('case_number', '')) == self.case_number]
        if not matches:
            pytest.skip(f'Case number {self.case_number} was not found in the Completed worklist for center {self.center_id}.')
        assert len(matches) == 1, f'Case number {self.case_number} appears {len(matches)} times in the Completed worklist.'
        case_id = matches[0].get('case_id')
        assert case_id is not None and str(case_id).isdigit(), f'Case number {self.case_number} has no valid case_id.'
        self.case_id = str(case_id)
        detail = self.detail(show=False, missing_is_skip=True)
        assert str(detail.get('case_number')) == self.case_number and str(detail.get('case_id')) == self.case_id, (
            f'Case lookup returned a different case number or case_id for {self.case_number}.'
        )
        return detail

    def detail(self, show, missing_is_skip=False):
        path = CONFIG['case_detail_path'].format(case_id=quote(str(self.case_id), safe=''))
        response = self.request('GET', self.base + path, show=show, operation='C# case details after action')
        if response.status_code == 404 and missing_is_skip:
            pytest.skip(f'Case number {self.case_number} (case_id {self.case_id}) was not found by the case detail API.')
        assert response.status_code == 200, f'Case detail returned HTTP {response.status_code}; expected 200.'
        body = decode(response, 'Case detail')
        case = body.get('data', {}).get('case') if isinstance(body, dict) and isinstance(body.get('data'), dict) else None
        assert isinstance(case, dict), 'Case detail response is missing data.case.'
        return case

    def completed_after(self):
        path = CONFIG['csharp_worklist_path'].format(center_id=self.center_id)
        response = self.request('GET', self.base + path, show=True, operation='C# Completed worklist after action')
        assert response.status_code == 200, f'C# Completed worklist returned HTTP {response.status_code}; expected 200.'
        found = [row for row in records(decode(response, 'C# Completed worklist')) if str(row.get('case_id')) == self.case_id]
        assert len(found) == 1, f'Case {self.case_id} appears {len(found)} times in Completed; expected once.'
        assert found[0].get('sub_status') == 'critical_finding_acknowledged', (
            f'Case {self.case_id} worklist sub_status={found[0].get("sub_status")!r}; expected critical_finding_acknowledged.'
        )

    def resolve(self, *, case_id=None, note='Automated resolve issue validation', omit=(), authenticated=True):
        payload = {'img_center_id': self.center_id, 'case_id': int(case_id or self.case_id), 'resolve_note': note}
        for field in omit:
            payload.pop(field, None)
        return self.request('POST', self.base + CONFIG['apis']['csharp']['resolve_path'], payload=payload,
                            authenticated=authenticated, show=True, operation='C# Resolve Issue API')


def verify_state(api, before, expected, *, show):
    after = api.detail(show=show)
    assert str(after.get('case_id')) == api.case_id, 'Post-action detail returned a different case_id.'
    assert after.get('sub_status') == expected, (
        f'Case {api.case_id} sub_status={after.get("sub_status")!r}; expected {expected!r}.'
    )
    if expected == before.get('sub_status'):
        assert after.get('status') == before.get('status'), (
            f'Case {api.case_id} status changed from {before.get("status")!r} to {after.get("status")!r}.'
        )
    return after


@pytest.mark.live
@pytest.mark.parametrize('scenario', list(SCENARIOS))
def test_resolve_issue(scenario, request):
    spec = SCENARIOS[scenario]
    request.node.user_properties.extend([
        ('report_case_id', scenario), ('report_description', spec['description']),
        ('Test Scenario', spec['description']), ('Expected Result', spec['Expected Result']),
    ])
    number = str(spec.get('case_number') or '').strip()
    if not number:
        pytest.skip(f'{scenario}: Set RESOLVE_ISSUE_SCENARIOS.{scenario}.case_number in config.json.')
    token = os.getenv('UAT_API_TOKEN', '').strip()
    assert token, f'{scenario}: Set UAT_API_TOKEN in .env or the environment.'
    api = ResolveAPI(token, request.node, number)
    before = api.find_case()
    desired = 'critical_finding_acknowledged' if scenario == 'CRI_008' else 'critical_finding_published'
    if before.get('sub_status') != desired:
        pytest.skip(f'{scenario}: Case number {number} has sub_status={before.get("sub_status")!r}; requires {desired!r}.')
    if scenario in ('CRI_001', 'CRI_002', 'CRI_003'):
        response = api.resolve()
        assert_success(response, scenario)
        verify_state(api, before, 'critical_finding_acknowledged', show=scenario in ('CRI_002', 'CRI_003'))
        if scenario == 'CRI_002':
            api.completed_after()
    elif scenario == 'CRI_004':
        response = api.resolve(note='')
        rejected = response.status_code != 200 or envelope(decode(response, scenario)).get('error') not in (0, False, '0')
        if rejected:
            assert_rejected(response, scenario)
        else:
            assert_success(response, scenario)
        verify_state(api, before, desired if rejected else 'critical_finding_acknowledged', show=True)
    elif scenario == 'CRI_005':
        response = api.resolve(case_id=CONFIG['invalid_case_id'])
        assert_rejected(response, scenario)
        verify_state(api, before, desired, show=False)
    elif scenario == 'CRI_006':
        for field in ('case_id', 'img_center_id'):
            response = api.resolve(omit=(field,))
            assert_rejected(response, f'{scenario}: missing {field}')
        verify_state(api, before, desired, show=False)
    elif scenario == 'CRI_007':
        response = api.resolve(authenticated=False)
        assert_rejected(response, scenario, (401, 403))
        verify_state(api, before, desired, show=True)
    elif scenario == 'CRI_008':
        response = api.resolve()
        assert_rejected(response, scenario)
        verify_state(api, before, desired, show=True)
        pytest.skip(f'{scenario}: Repeat request was rejected and status remained acknowledged; duplicate resolution records cannot be verified because no audit-record API is configured.')
    else:
        response = api.resolve(omit=('case_id',))
        assert_rejected(response, scenario)
        verify_state(api, before, desired, show=True)

# Offline contract checks for this module.
import sys as _contract_sys
from types import SimpleNamespace
from unittest.mock import Mock
import swagger_report
module = _contract_sys.modules[__name__]

def response(status, body):
    result = requests.Response()
    result.status_code = status
    result.headers['Content-Type'] = 'application/json'
    import json
    result._content = json.dumps(body).encode()
    return result


@pytest.mark.omit_from_html_report
def test_http_200_requires_explicit_application_result():
    with pytest.raises(AssertionError, match='application error=0'):
        module.assert_success(response(200, {'response': {'message': 'unknown'}}), 'CRI_001')
    with pytest.raises(AssertionError, match='did not contain an application rejection'):
        module.assert_rejected(response(200, {'response': {'error': 0}}), 'CRI_005')
    module.assert_rejected(response(200, {'response': {'error': 1, 'message': 'invalid'}}), 'CRI_005')


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize(('scenario', 'calls', 'status'), [
    ('CRI_001', [{}], 'critical_finding_acknowledged'),
    ('CRI_002', [{}], 'critical_finding_acknowledged'),
    ('CRI_003', [{}], 'critical_finding_acknowledged'),
    ('CRI_004', [{'note': ''}], 'critical_finding_published'),
    ('CRI_005', [{'case_id': module.CONFIG['invalid_case_id']}], 'critical_finding_published'),
    ('CRI_006', [{'omit': ('case_id',)}, {'omit': ('img_center_id',)}], 'critical_finding_published'),
    ('CRI_007', [{'authenticated': False}], 'critical_finding_published'),
    ('CRI_009', [{'omit': ('case_id',)}], 'critical_finding_published'),
])
def test_each_scenario_sends_the_intended_request(monkeypatch, scenario, calls, status):
    monkeypatch.setenv('UAT_API_TOKEN', 'test-token')
    monkeypatch.setitem(module.SCENARIOS[scenario], 'case_number', '2071829')
    before = {'case_id': 42, 'case_number': '2071829', 'status': 'completed', 'sub_status': 'critical_finding_published'}
    api = Mock(case_id='42')
    api.find_case.return_value = before
    code = 200 if scenario in ('CRI_001', 'CRI_002', 'CRI_003') else 401 if scenario == 'CRI_007' else 400
    api.resolve.return_value = response(code, {'response': {'error': 0 if code == 200 else 1}})
    monkeypatch.setattr(module, 'ResolveAPI', lambda *args: api)
    checked = Mock()
    monkeypatch.setattr(module, 'verify_state', checked)
    request = SimpleNamespace(node=SimpleNamespace(user_properties=[]))
    module.test_resolve_issue(scenario, request)
    assert [call.kwargs for call in api.resolve.call_args_list] == calls
    assert checked.call_args.args[2] == status
    assert api.completed_after.call_count == (scenario == 'CRI_002')


@pytest.mark.omit_from_html_report
def test_repeat_case_is_not_reported_pass_without_audit_api(monkeypatch):
    monkeypatch.setenv('UAT_API_TOKEN', 'test-token')
    monkeypatch.setitem(module.SCENARIOS['CRI_008'], 'case_number', '2071829')
    api = Mock(case_id='42')
    api.find_case.return_value = {'sub_status': 'critical_finding_acknowledged'}
    api.resolve.return_value = response(200, {'response': {'error': 1}})
    monkeypatch.setattr(module, 'ResolveAPI', lambda *args: api)
    monkeypatch.setattr(module, 'verify_state', Mock())
    with pytest.raises(pytest.skip.Exception, match='duplicate resolution records'):
        module.test_resolve_issue('CRI_008', SimpleNamespace(node=SimpleNamespace(user_properties=[])))


@pytest.mark.omit_from_html_report
def test_case_number_lookup_uses_worklist_then_internal_id(monkeypatch):
    monkeypatch.setenv('UAT_API_BASE_URL', 'https://php.example/api')
    monkeypatch.setenv('UAT_RESOLVE_ISSUE_CSHARP_BASE_URL', 'https://csharp.example')
    node = SimpleNamespace()
    api = module.ResolveAPI('test-token', node, '2071829')
    api.session.request = Mock(side_effect=[
        response(200, {'content': [{'case_id': 20262857, 'case_number': 2071829}]}),
        response(200, {'data': {'case': {'case_id': 20262857, 'case_number': 2071829}}}),
    ])
    api.find_case()
    assert api.case_id == '20262857'
    assert api.session.request.call_args_list[1].args[1].endswith('/case/20262857')
    assert node.api_activity == []


@pytest.mark.omit_from_html_report
def test_missing_case_skips_before_any_resolve_request(monkeypatch):
    monkeypatch.setenv('UAT_API_BASE_URL', 'https://php.example/api')
    monkeypatch.setenv('UAT_RESOLVE_ISSUE_CSHARP_BASE_URL', 'https://csharp.example')
    api = module.ResolveAPI('test-token', SimpleNamespace(), 'missing')
    api.session.request = Mock(return_value=response(200, {'content': []}))
    with pytest.raises(pytest.skip.Exception, match='not found in the Completed worklist'):
        api.find_case()
    assert api.session.request.call_count == 1
