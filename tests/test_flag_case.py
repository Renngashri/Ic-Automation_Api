"""The 18 Flag Case scenarios; inputs and expectations are defined in config.json."""
import base64
import json
import os
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import requests

with (Path(__file__).resolve().parents[1] / 'config.json').open(encoding='utf-8') as config_file:
    _config = json.load(config_file)
FLAG_CASE_CONFIG = _config['FLAG_CASE_CONFIG']
FLAG_CASE_SCENARIOS = _config['FLAG_CASE_SCENARIOS']
from swagger_report import capture_response, redact


VALID_FLAGS = FLAG_CASE_CONFIG['valid_flags']


@pytest.fixture(autouse=True)
def flag_report_metadata(request):
    """Use configured titles and expected behavior for every scenario report card."""
    callspec = getattr(request.node, 'callspec', None)
    scenario = getattr(callspec, 'params', {}).get('scenario')
    spec = FLAG_CASE_SCENARIOS.get(scenario, {})
    if not spec:
        return
    if spec.get('title'):
        request.node.user_properties.append(('Scenario', spec['title']))
    if spec.get('expected'):
        request.node.user_properties.append(('report_description', spec['expected']))
    get_scenarios = FLAG_CASE_CONFIG.get('report_get_call_scenarios', [])
    request.node.user_properties.append(('show_get_calls', scenario in get_scenarios))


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
    rows = []
    if isinstance(body, dict):
        if 'case_id' in body:
            rows.append(body)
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
        self.csharp_updated_case_ids = set()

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

    def select(self, scenario):
        configured_ids = FLAG_CASE_CONFIG.get('scenario_case_ids', {})
        raw = configured_ids.get(scenario) if isinstance(configured_ids, dict) else None
        if isinstance(raw, bool) or not str(raw or '').isdigit() or int(raw or 0) <= 0:
            pytest.fail(
                f'Configure a positive FLAG_CASE_CONFIG.scenario_case_ids[{scenario!r}] '
                'in config.json; Flag Case does not select cases from a worklist.'
            )
        case_id = int(raw)
        params = dict(FLAG_CASE_CONFIG['worklist_params'])
        params.update(token=self.token, correlationId=str(uuid.uuid4()))
        response = self.request(
            'GET',
            FLAG_CASE_CONFIG['worklist_path'].format(center_id=self.center_id),
            params=params,
        )
        assert response.status_code == FLAG_CASE_CONFIG['success_status'], (
            f'Worklist verification returned HTTP {response.status_code}'
        )
        records = case_records(decode_worklist(response))
        matches = [row for row in records if str(row.get('case_id')) == str(case_id)]
        assert matches, f'Configured case {case_id} for {scenario} is absent from the UAT worklist'
        assert all(str(row.get('case_type', '')).strip().casefold() in VALID_FLAGS for row in matches), (
            f'Configured case {case_id} has an unsupported case type in the UAT worklist'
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

    def update_csharp(self, case_id, payload, *, auth='valid', headers=None):
        api = FLAG_CASE_CONFIG['csharp_update']
        if not api.get('enabled', False):
            return None
        csharp_payload = {api['case_id_field']: case_id}
        for key, value in payload.items():
            target_key = api['case_type_field'] if key == 'case_type' else key
            csharp_payload[target_key] = value
        request_headers = {'Accept': 'application/json', **(headers or {})}
        if auth != 'missing':
            request_headers['Authorization'] = (
                f'Bearer {self.token if auth == "valid" else auth}'
            )
        try:
            return self.session.request(
                api['method'], api['url'],
                headers=request_headers,
                json={api['payload_container']: [csharp_payload]},
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                f'Flag C# API transport failed ({type(exc).__name__})'
            ) from None

    @staticmethod
    def success(response):
        assert response.status_code == FLAG_CASE_CONFIG['success_status'], (
            f'Unexpected success status: HTTP {response.status_code}; '
            f'response={redact(response.text[:1000])}'
        )
        body = response.json()
        assert isinstance(body, dict), 'Expected a JSON success object'
        check_application(body)

    @staticmethod
    def success_csharp(response):
        config = FLAG_CASE_CONFIG['csharp_update']
        assert response.status_code == config['success_status'], (
            f'C# update-study returned HTTP {response.status_code}; '
            f'response={redact(response.text[:1000])}'
        )
        try:
            body = response.json()
        except ValueError:
            pytest.fail('C# update-study did not return JSON')
        assert isinstance(body, dict), 'C# update-study response must be a JSON object'
        assert body.get('content') == config['success_content'], (
            f'C# update-study returned content={body.get("content")!r}'
        )
        envelope = body.get('response', {})
        assert envelope.get('error') == config['success_error'], (
            f'C# update-study returned response.error={envelope.get("error")!r}'
        )
        assert envelope.get('sys_msg') == config['success_sys_msg'], (
            f'C# update-study returned sys_msg={envelope.get("sys_msg")!r}'
        )
        assert envelope.get('message') == config['success_message'], (
            f'C# update-study returned message={envelope.get("message")!r}'
        )

    def update(self, case_id, flag):
        self.success(self.put(case_id, {'case_type': flag}))
        csharp_response = self.update_csharp(case_id, {'case_type': flag})
        if csharp_response is not None:
            self.success_csharp(csharp_response)
            self.csharp_updated_case_ids.add(str(case_id))
        assert self.read(case_id)['case_type'] == flag, 'Requested flag was not persisted'

    def restore(self, case_id, original_flag):
        # Always restore the PHP case even if the C# endpoint rejects its request.
        self.success(self.put(case_id, {'case_type': original_flag}))
        if str(case_id) in self.csharp_updated_case_ids:
            response = self.update_csharp(case_id, {'case_type': original_flag})
            self.success_csharp(response)
            self.csharp_updated_case_ids.discard(str(case_id))
        assert self.read(case_id)['case_type'] == original_flag, (
            'Original flag was not restored'
        )


@pytest.fixture(scope='module')
def _flag_api():
    token = os.getenv(FLAG_CASE_CONFIG['authentication']['token_env'], '').strip()
    if not token:
        pytest.fail(f'Set {FLAG_CASE_CONFIG["authentication"]["token_env"]} in .env')
    with requests.Session() as session:
        yield FlagAPI(session, token)


@pytest.fixture
def flag_api(_flag_api, request):
    def hook(response, *args, **kwargs):
        csharp_path = urlsplit(FLAG_CASE_CONFIG['csharp_update']['url']).path
        backend = 'csharp' if urlsplit(response.url).path == csharp_path else 'php'
        capture_response(request.node, response, backend)
        records = getattr(request.node, '_api_responses', [])
        if not records:
            return
        record = records[-1]
        callspec = getattr(request.node, 'callspec', None)
        scenario = getattr(callspec, 'params', {}).get('scenario')
        scenario_spec = FLAG_CASE_SCENARIOS.get(scenario, {})
        request_body = record.get('inputs', {}).get('body')
        if request_body in scenario_spec.get('payloads', []):
            record.setdefault('inputs', {})['invalid_input'] = request_body
        path_parts = [part for part in urlsplit(response.url).path.split('/') if part]
        case_id = None
        for index, part in enumerate(path_parts[:-1]):
            if part == 'case' and path_parts[index + 1].isdigit():
                case_id = int(path_parts[index + 1])
                break
        if case_id is None and '/case/imaging_center/' in urlsplit(response.url).path:
            configured_ids = FLAG_CASE_CONFIG.get('scenario_case_ids', {})
            if scenario and isinstance(configured_ids, dict):
                case_id = configured_ids.get(scenario)
        if case_id is not None:
            record.setdefault('inputs', {})['case_id'] = case_id

    _flag_api.session.hooks['response'].append(hook)
    try:
        yield _flag_api
    finally:
        _flag_api.session.hooks['response'].remove(hook)


@pytest.fixture
def flagged_case(flag_api, request):
    scenario = request.node.callspec.params['scenario']
    case_id = flag_api.select(scenario)
    initial = flag_api.read(case_id)
    original = initial['case_type']
    assert original in VALID_FLAGS, 'Selected case has an unsupported initial flag'
    request.node.user_properties.append(('selected_case_id', case_id))
    try:
        yield flag_api, case_id, initial
    finally:
        # Also restore when the test or its read-back assertion failed.
        flag_api.restore(case_id, original)


def snapshot(row):
    # Stable business fields only; update timestamps are expected to change.
    return {key: row[key] for key in FLAG_CASE_CONFIG['snapshot_fields'] if key in row}



def assert_rejected(response, statuses, backend):
    if response is None:
        return
    assert response.status_code in statuses, (
        f'{backend} expected rejection HTTP {statuses}; received HTTP {response.status_code}'
    )
    if response.status_code == FLAG_CASE_CONFIG['success_status']:
        try:
            body = response.json()
        except ValueError:
            body = None
        envelope = body.get('response', body) if isinstance(body, dict) else {}
        error = envelope.get('error') if isinstance(envelope, dict) else None
        success = envelope.get('success') if isinstance(envelope, dict) else None
        rejected = error in (1, True, '1') or str(success).casefold() == 'false'
        assert rejected, (
            f'{backend} reported success for a request that should be rejected'
        )


def reject_unchanged(case, response, statuses, csharp_response=None):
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
    if csharp_response is not None:
        assert_rejected(csharp_response, statuses, 'C# API')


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
def test_flag_persists_after_refetch(flagged_case, scenario):
    api, case_id, initial = flagged_case
    target = next(value for value in VALID_FLAGS if value != initial['case_type'])
    api.update(case_id, target)
    for _ in range(FLAG_CASE_SCENARIOS[scenario]['refresh_count']):
        assert api.read(case_id)['case_type'] == target


@pytest.mark.parametrize('scenario', ['FLAG_007'])
@pytest.mark.live
def test_successful_api_response(flagged_case, scenario):
    api, case_id, _ = flagged_case
    api.update(case_id, FLAG_CASE_SCENARIOS[scenario]['flag'])


@pytest.mark.parametrize('scenario', ['FLAG_008', 'FLAG_009', 'FLAG_010', 'FLAG_011', 'FLAG_012'])
@pytest.mark.live
def test_invalid_payload_is_rejected(flagged_case, scenario):
    api, case_id, _ = flagged_case
    spec = FLAG_CASE_SCENARIOS[scenario]
    for payload in spec['payloads']:
        csharp_response = api.update_csharp(case_id, payload)
        reject_unchanged(
            flagged_case, api.put(case_id, payload), spec['statuses'], csharp_response
        )
@pytest.mark.parametrize('scenario', ['FLAG_013'])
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
    csharp_response = flag_api.update_csharp(spec['case_id'], spec['payload'])
    # Check absence even if PUT returned an unexpected success status.
    after = flag_api.request('GET', path)
    if after.status_code == FLAG_CASE_CONFIG['success_status']:
        try:
            after_body = after.json()
        except ValueError:
            after_body = None
        after_envelope = (
            after_body.get('response', after_body)
            if isinstance(after_body, dict) else {}
        )
        assert (
            isinstance(after_body, dict)
            and after_body.get('content') in (None, [], {})
            and isinstance(after_envelope, dict)
            and after_envelope.get('error') in spec.get('application_error_values', ())
        ), 'PUT created a record for the nonexistent identifier'
    else:
        assert after.status_code == 404, (
            f'Could not confirm nonexistent case remained absent: HTTP {after.status_code}'
        )
    assert response.status_code in spec['statuses'], (
        f'Expected HTTP {spec["statuses"]} for nonexistent case; received HTTP {response.status_code}.'
    )
    assert_rejected(csharp_response, spec['statuses'], 'C# API')
    if response.status_code == FLAG_CASE_CONFIG['success_status']:
        try:
            body = response.json()
        except ValueError:
            body = None
        envelope = body.get('response', body) if isinstance(body, dict) else {}
        error = envelope.get('error') if isinstance(envelope, dict) else None
        assert error in spec.get('application_error_values', ()), (
            'HTTP 200 for a nonexistent case must contain the configured '
            f'application rejection error; received response.error={error!r}'
        )


@pytest.mark.parametrize('scenario', ['FLAG_014', 'FLAG_015'])
@pytest.mark.live
def test_authentication_rejected(flagged_case, scenario):
    api, case_id, _ = flagged_case
    spec = FLAG_CASE_SCENARIOS[scenario]
    authentication = FLAG_CASE_CONFIG['authentication']
    for auth in spec['auth_modes']:
        if auth == 'invalid':
            invalid_token_env = authentication.get('invalid_token_env')
            auth = os.getenv(invalid_token_env, '').strip() if invalid_token_env else ''
            if not auth:
                pytest.skip(
                    f'Set {invalid_token_env or "FLAG_CASE_CONFIG.authentication.invalid_token_env"} '
                    'to an invalid UAT token'
                )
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
        csharp_response = api.update_csharp(case_id, spec['payload'], auth=auth)
        reject_unchanged(
            flagged_case, api.put(case_id, spec['payload'], auth=auth),
            spec['statuses'], csharp_response,
        )


@pytest.mark.parametrize('scenario', ['FLAG_016'])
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


@pytest.mark.parametrize('scenario', ['FLAG_017'])
@pytest.mark.live
def test_unsupported_content_type(flagged_case, scenario):
    api, case_id, _ = flagged_case
    spec = FLAG_CASE_SCENARIOS[scenario]
    response = api.request(FLAG_CASE_CONFIG['update_method'], api.case_path(case_id),
                           data=json.dumps(spec['payload']), headers={'Content-Type': spec['content_type']})
    csharp_response = api.update_csharp(
        case_id, spec['payload'], headers={'Content-Type': spec['content_type']}
    )
    reject_unchanged(flagged_case, response, spec['statuses'], csharp_response)


@pytest.mark.parametrize('scenario', ['FLAG_018'])
@pytest.mark.live
def test_failed_updates_preserve_business_fields(flagged_case, scenario):
    api, case_id, _ = flagged_case
    spec = FLAG_CASE_SCENARIOS[scenario]
    for payload in spec['payloads']:
        csharp_response = api.update_csharp(case_id, payload)
        reject_unchanged(
            flagged_case, api.put(case_id, payload), spec['statuses'], csharp_response
        )
