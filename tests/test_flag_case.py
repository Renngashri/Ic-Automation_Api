"""The 19 Flag Case scenarios; inputs and expectations are defined in config.json."""
import base64
import json
import os
import time
import uuid
from pathlib import Path

import pytest
import requests

with (Path(__file__).resolve().parents[1] / 'config.json').open(encoding='utf-8') as config_file:
    _config = json.load(config_file)
FLAG_CASE_CONFIG = _config['FLAG_CASE_CONFIG']
FLAG_CASE_SCENARIOS = _config['FLAG_CASE_SCENARIOS']
from swagger_report import capture_response


VALID_FLAGS = FLAG_CASE_CONFIG['valid_flags']


def decode_worklist(response):
    if 'text/event-stream' not in response.headers.get('Content-Type', '').lower():
        return response.json()
    events, data = [], []
    for line in [*response.text.splitlines(), '']:
        if not line and data:
            raw = '\n'.join(data)
            if raw != '[DONE]':
                events.append(json.loads(raw))
            data.clear()
        elif line.startswith('data:'):
            data.append(line[5:].lstrip())
    return events


def check_application(body):
    if isinstance(body, dict):
        envelope = body.get('response', body)
        if isinstance(envelope, dict):
            assert envelope.get('error') not in (1, True, '1'), 'API returned an application error'
            assert envelope.get('success') not in (False, 'false'), 'API returned success=false'


def case_records(body):
    """Find case rows in JSON envelopes or worklist SSE events."""
    rows = []
    if isinstance(body, dict):
        check_application(body)
        if 'case_id' in body:
            rows.append(body)
        else:
            for child in body.values():
                if isinstance(child, (dict, list)):
                    rows.extend(case_records(child))
    elif isinstance(body, list):
        for child in body:
            rows.extend(case_records(child))
    return rows


class FlagAPI:
    def __init__(self, session, token):
        self.session = session
        self.token = token.removeprefix('Bearer ').strip()
        self.center_id = FLAG_CASE_CONFIG['center_id']
        self.timeout = FLAG_CASE_CONFIG['timeout_seconds']
        self.allocated = set()
        self.pool = None

    def request(self, method, path, *, auth='valid', **kwargs):
        base_url = os.getenv(FLAG_CASE_CONFIG['base_url_env'], '').strip()
        if not base_url:
            pytest.fail(f'Set {FLAG_CASE_CONFIG["base_url_env"]} in the environment')
        headers = {'Accept': 'application/json', **kwargs.pop('headers', {})}
        if auth != 'missing':
            headers['Authorization'] = f'Bearer {self.token if auth == "valid" else auth}'
        try:
            return self.session.request(
                method, base_url.rstrip('/') + path, headers=headers, timeout=self.timeout,
                allow_redirects=False, **kwargs,
            )
        except requests.RequestException as exc:
            # Request exceptions may contain the worklist URL, including its token.
            raise RuntimeError(f'Flag API transport failed ({type(exc).__name__})') from None

    def worklist(self):
        params = dict(FLAG_CASE_CONFIG['worklist_params'])
        params.update(token=self.token, correlationId=str(uuid.uuid4()))
        response = self.request('GET', FLAG_CASE_CONFIG['worklist_path'].format(center_id=self.center_id),
                                params=params)
        assert response.status_code == FLAG_CASE_CONFIG['success_status'], f'Worklist returned HTTP {response.status_code}'
        return case_records(decode_worklist(response))

    def select(self, scenario):
        raw = FLAG_CASE_CONFIG['scenario_case_ids'].get(scenario)
        if isinstance(raw, bool) or not str(raw).isdigit() or int(raw) <= 0:
            pytest.fail(f'Configure scenario_case_ids[{scenario!r}] in config.json')
        case_id = int(raw)
        matches = [row for row in self.worklist() if str(row.get('case_id')) == str(case_id)]
        assert matches, f'Configured case {case_id} is absent from the worklist'
        assert all(str(row.get('case_type', '')).lower() in VALID_FLAGS for row in matches), (
            f'Configured case {case_id} has an unsupported case type'
        )
        return case_id

    def read(self, case_id):
        response = self.request('GET', self.case_path(case_id), params=dict(FLAG_CASE_CONFIG['detail_params']))
        assert response.status_code == FLAG_CASE_CONFIG['success_status'], f'Case read returned HTTP {response.status_code}'
        body = response.json()
        check_application(body)
        content = body.get('content', body) if isinstance(body, dict) else body
        rows = content if isinstance(content, list) else [content]
        rows = [row for row in rows if isinstance(row, dict) and 'case_type' in row]
        assert rows, 'Read-back response must contain case_type'
        assert all(str(row.get('case_id', case_id)) == str(case_id) for row in rows), 'Read returned another case'
        assert len({row['case_type'] for row in rows}) == 1, 'Case study rows have inconsistent flags'
        return rows[0]

    @staticmethod
    def case_path(case_id):
        return FLAG_CASE_CONFIG['case_path'].format(case_id=case_id)

    def put(self, case_id, payload, **kwargs):
        return self.request(FLAG_CASE_CONFIG['update_method'], self.case_path(case_id), json=payload, **kwargs)

    @staticmethod
    def success(response):
        assert response.status_code == FLAG_CASE_CONFIG['success_status'], f'Unexpected success status: HTTP {response.status_code}'
        body = response.json()
        assert isinstance(body, dict), 'Expected a JSON success object'
        check_application(body)

    def update(self, case_id, flag):
        self.success(self.put(case_id, {'case_type': flag}))
        assert self.read(case_id)['case_type'] == flag, 'Requested flag was not persisted'


@pytest.fixture(scope='module')
def _flag_api():
    token = os.getenv(FLAG_CASE_CONFIG['authentication']['token_env'], '').strip()
    if not token:
        pytest.fail(f'Set {FLAG_CASE_CONFIG["authentication"]["token_env"]} in .env')
    with requests.Session() as session:
        yield FlagAPI(session, token)


@pytest.fixture
def flag_api(_flag_api, request):
    # Attach reporting only for this test; worklist tokens are removed by the reporter.
    hook = lambda response, *args, **kwargs: capture_response(request.node, response)
    _flag_api.session.hooks['response'].append(hook)
    try:
        yield _flag_api
    finally:
        _flag_api.session.hooks['response'].remove(hook)


@pytest.fixture
def flagged_case(flag_api, request):
    case_id = flag_api.select(request.node.callspec.params['scenario'])
    initial = flag_api.read(case_id)
    original = initial['case_type']
    assert original in VALID_FLAGS, 'Selected case has an unsupported initial flag'
    request.node.user_properties.append(('selected_case_id', case_id))
    try:
        yield flag_api, case_id, initial
    finally:
        # Also restore when the test or its read-back assertion failed.
        flag_api.update(case_id, original)


def snapshot(row):
    # Stable business fields only; update timestamps are expected to change.
    return {key: row[key] for key in FLAG_CASE_CONFIG['snapshot_fields'] if key in row}



def reject_unchanged(case, response, statuses):
    api, case_id, initial = case
    # Report the response and state change together; HTTP 200 alone is never rejection.
    observed = snapshot(api.read(case_id))
    expected = snapshot(initial)
    changed = sorted(key for key in expected.keys() | observed.keys()
                     if expected.get(key) != observed.get(key))
    try:
        body = response.json()
    except ValueError:
        body = None
    envelope = body.get('response', body) if isinstance(body, dict) else {}
    error = envelope.get('error') if isinstance(envelope, dict) else None
    problems = []
    if changed:
        problems.append('Invalid request changed business fields: ' + ', '.join(changed))
        if 'case_type' in changed:
            problems.append(f'case_type changed from {expected.get("case_type")!r} to {observed.get("case_type")!r}')
    if response.status_code not in statuses:
        problems.append(f'Expected rejection HTTP {statuses}; received HTTP {response.status_code}, response.error={error!r}')
        if response.status_code == FLAG_CASE_CONFIG['success_status'] and error in (0, False, '0'):
            problems.append('UAT reported application success for a request that should be rejected')
    assert not problems, '; '.join(problems)


@pytest.mark.parametrize('scenario', ['FLAG_001', 'FLAG_002', 'FLAG_003'])
@pytest.mark.live
def test_update_case_type(flagged_case, scenario):
    flag = FLAG_CASE_SCENARIOS[scenario]['flag']
    api, case_id, _ = flagged_case
    # Ensure this is an actual transition, even when the configured case already has this flag.
    api.update(case_id, next(value for value in VALID_FLAGS if value != flag))
    api.update(case_id, flag)


@pytest.mark.parametrize('scenario', ['FLAG_004'])
@pytest.mark.live
def test_replace_existing_flag(flagged_case, scenario):
    api, case_id, initial = flagged_case
    target = next(value for value in VALID_FLAGS if value != initial['case_type'])
    api.update(case_id, target)
    expected = snapshot(initial) | {'case_type': target}
    assert snapshot(api.read(case_id)) == expected


@pytest.mark.parametrize('scenario', ['FLAG_005'])
@pytest.mark.live
def test_repeated_flag_is_idempotent(flagged_case, scenario):
    api, case_id, _ = flagged_case
    spec = FLAG_CASE_SCENARIOS[scenario]
    api.update(case_id, spec['flag'])
    first = snapshot(api.read(case_id))
    for _ in range(spec['repeat_count'] - 1):
        api.update(case_id, spec['flag'])
        assert snapshot(api.read(case_id)) == first


@pytest.mark.parametrize('scenario', ['FLAG_006'])
@pytest.mark.live
def test_dashboard_display(flag_api, scenario, request):
    spec = FLAG_CASE_SCENARIOS[scenario]
    assert spec['case_type'] in VALID_FLAGS, 'Configure a supported case_type for the image asset'
    request.node.user_properties.append(('case_type', spec['case_type']))
    # This checks the supplied image asset, not browser rendering of a case flag.
    try:
        response = flag_api.session.request(
            spec['method'], spec['url'],
            headers={'Accept': spec['content_type'], 'Authorization': f'Bearer {flag_api.token}'},
            timeout=flag_api.timeout, allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f'STAT asset request failed ({type(exc).__name__})') from None
    assert response.status_code in spec['statuses'], f'Asset returned HTTP {response.status_code}'
    media_type = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
    assert media_type == spec['content_type'], f'Unexpected asset Content-Type: {media_type}'
    signature = bytes.fromhex(spec['signature_hex'])
    assert response.content.startswith(signature), 'Asset response does not have the configured PNG signature'
    assert len(response.content) > len(signature), 'Asset response is empty after the PNG signature'


@pytest.mark.parametrize('scenario', ['FLAG_007'])
@pytest.mark.live
def test_flag_persists_after_refetch(flagged_case, scenario):
    api, case_id, initial = flagged_case
    target = next(value for value in VALID_FLAGS if value != initial['case_type'])
    api.update(case_id, target)
    for _ in range(FLAG_CASE_SCENARIOS[scenario]['refresh_count']):
        assert api.read(case_id)['case_type'] == target


@pytest.mark.parametrize('scenario', ['FLAG_008'])
@pytest.mark.live
def test_successful_api_response(flagged_case, scenario):
    api, case_id, _ = flagged_case
    api.update(case_id, FLAG_CASE_SCENARIOS[scenario]['flag'])


@pytest.mark.parametrize('scenario', ['FLAG_009', 'FLAG_010', 'FLAG_011', 'FLAG_012', 'FLAG_013'])
@pytest.mark.live
def test_invalid_payload_is_rejected(flagged_case, scenario):
    api, case_id, _ = flagged_case
    spec = FLAG_CASE_SCENARIOS[scenario]
    for payload in spec['payloads']:
        reject_unchanged(flagged_case, api.put(case_id, payload), spec['statuses'])


@pytest.mark.parametrize('scenario', ['FLAG_014'])
@pytest.mark.live
def test_nonexistent_case(flag_api, scenario):
    # Establish absence before PUT so an unexpected existing record is never modified.
    spec = FLAG_CASE_SCENARIOS[scenario]
    path = flag_api.case_path(spec['case_id'])
    response = flag_api.request('GET', path)
    if response.status_code == FLAG_CASE_CONFIG['success_status']:
        body = response.json()
        assert body.get('content') in (None, [], {}), 'Nonexistent ID unexpectedly has case content'
        assert body.get('response', {}).get('error') in (1, True, '1'), 'GET did not establish absence'
    else:
        assert response.status_code in spec['statuses'], 'Could not establish missing case precondition'
    response = flag_api.put(spec['case_id'], spec['payload'])
    # Check absence even if PUT returned an unexpected success status.
    after = flag_api.request('GET', path)
    assert after.status_code in spec['statuses'] or (
        after.status_code == FLAG_CASE_CONFIG['success_status'] and after.json().get('content') in (None, [], {})
        and after.json().get('response', {}).get('error') in (1, True, '1')
    ), 'PUT created a record for the nonexistent identifier'
    assert response.status_code in spec['statuses'], (
        f'Expected HTTP {spec["statuses"]} for nonexistent case; received HTTP {response.status_code}. '
        'An unchanged/missing record does not make a success response a valid rejection.'
    )


@pytest.mark.parametrize('scenario', ['FLAG_015', 'FLAG_016'])
@pytest.mark.live
def test_authentication_rejected(flagged_case, scenario):
    api, case_id, _ = flagged_case
    spec = FLAG_CASE_SCENARIOS[scenario]
    authentication = FLAG_CASE_CONFIG['authentication']
    for auth in spec['auth_modes']:
        if auth == 'invalid':
            auth = authentication['invalid_token']
        if auth == 'expired':
            auth = next((os.getenv(key) for key in authentication['expired_token_envs'] if os.getenv(key)), None)
            if not auth:
                pytest.skip(f'Set one of {authentication["expired_token_envs"]} to a genuinely expired UAT JWT')
            try:
                payload = auth.split('.')[1]
                expiry = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))['exp']
                assert float(expiry) < time.time(), 'Expired-token fixture has not expired'
            except (ValueError, KeyError, IndexError, TypeError):
                pytest.fail('Expired-token fixture must be a JWT with an expired exp claim')
        reject_unchanged(flagged_case, api.put(case_id, spec['payload'], auth=auth), spec['statuses'])


@pytest.mark.parametrize('scenario', ['FLAG_017'])
@pytest.mark.live
def test_other_methods_do_not_update(flagged_case, scenario):
    api, case_id, initial = flagged_case
    spec = FLAG_CASE_SCENARIOS[scenario]
    for method, statuses in spec['methods'].items():
        response = api.request(method, api.case_path(case_id), json=spec['payload'])
        assert snapshot(api.read(case_id)) == snapshot(initial)
        assert response.status_code in statuses, f'Expected HTTP {statuses}, received {response.status_code}'
        if method == 'GET' and response.status_code == FLAG_CASE_CONFIG['success_status']:
            # This route has an established detail GET; it is a supported read method.
            api.success(response)


@pytest.mark.parametrize('scenario', ['FLAG_018'])
@pytest.mark.live
def test_unsupported_content_type(flagged_case, scenario):
    api, case_id, _ = flagged_case
    spec = FLAG_CASE_SCENARIOS[scenario]
    response = api.request(FLAG_CASE_CONFIG['update_method'], api.case_path(case_id),
                           data=json.dumps(spec['payload']), headers={'Content-Type': spec['content_type']})
    reject_unchanged(flagged_case, response, spec['statuses'])


@pytest.mark.parametrize('scenario', ['FLAG_019'])
@pytest.mark.live
def test_failed_updates_preserve_business_fields(flagged_case, scenario):
    api, case_id, _ = flagged_case
    spec = FLAG_CASE_SCENARIOS[scenario]
    for payload in spec['payloads']:
        reject_unchanged(flagged_case, api.put(case_id, payload), spec['statuses'])


@pytest.mark.parametrize('scenario', ['FLAG_001'])
def test_configured_worklist_case_is_selected_and_validated(monkeypatch, scenario):
    monkeypatch.setitem(FLAG_CASE_CONFIG, 'scenario_case_ids', {'FLAG_001': 123})
    api = FlagAPI(None, 'token')
    monkeypatch.setattr(api, 'worklist', lambda: [{'case_id': 123, 'case_type': VALID_FLAGS[0]}])
    assert api.select('FLAG_001') == 123
    monkeypatch.setitem(FLAG_CASE_CONFIG['scenario_case_ids'], 'FLAG_002', 456)
    with pytest.raises(AssertionError, match='absent from the worklist'):
        api.select('FLAG_002')
