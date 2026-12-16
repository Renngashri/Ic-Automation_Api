"""Case Type API tests; use --run-live to mutate and restore UAT cases."""
import json
import os
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
import requests
from dotenv import load_dotenv

from swagger_report import redact, safe_body


PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / '.env')

with (PROJECT_ROOT / 'config.json').open(encoding='utf-8') as config_file:
    _CONFIG_DATA = json.load(config_file)

CASE_TYPE_CONFIG = _CONFIG_DATA['CASE_TYPE_CONFIG']
CASE_TYPE_SCENARIOS = _CONFIG_DATA['CASE_TYPE_SCENARIOS']

for _api in CASE_TYPE_CONFIG['apis'].values():
    for _key in ('case_ids', 'detail_params', 'state_fields'):
        _env_name = _api.get(f'{_key}_env')
        if _env_name:
            _raw_value = os.getenv(_env_name, '').strip()
            if _raw_value:
                _api[_key] = json.loads(_raw_value)


def check_application(body):
    if isinstance(body, dict):
        envelope = body.get('response', body)
        if isinstance(envelope, dict):
            assert envelope.get('error') not in (1, True, '1'), 'API returned an application error'
            assert str(envelope.get('success')).lower() != 'false', 'API returned success=false'


def case_rows(body):
    if isinstance(body, dict):
        if 'case_type' in body:
            return [body]
        rows = []
        for child in body.values():
            if isinstance(child, (dict, list)):
                rows.extend(case_rows(child))
        return rows
    if isinstance(body, list):
        return [row for child in body for row in case_rows(child)]
    return []


def normalized_case_types(values):
    return {str(value).strip().casefold() for value in values}


def capture_case_type_response(item, response, backend):
    prepared = response.request
    body = response_json(response)
    summary = {}
    for field in ('error', 'success', 'message'):
        value = response_field(
            body, CASE_TYPE_CONFIG['response_fields'].get(field, (field,))
        )
        if value is not None:
            summary[field] = value
    message = summary.get('message')
    request_body = prepared.body
    if isinstance(request_body, bytes):
        request_body = request_body.decode('utf-8', errors='replace')
    if request_body:
        try:
            request_body = json.loads(request_body)
        except (ValueError, TypeError):
            pass
    inputs = safe_body({
        'query_parameters': dict(parse_qsl(urlsplit(response.url).query, keep_blank_values=True)),
        'content_type': prepared.headers.get('Content-Type'),
        'authentication': 'provided (redacted)' if prepared.headers.get('Authorization') else 'missing',
        'body': request_body,
        'backend': backend,
    })
    record = {
        'method': prepared.method,
        'url': response.url.split('?', 1)[0],
        'status': response.status_code,
        'backend': backend,
        'inputs': inputs,
        'body': redact(json.dumps(
            {'response_summary': summary} if summary else
            {'response_summary': 'No structured response fields returned.'},
            ensure_ascii=False,
            indent=2,
        )),
        'summary_message': redact(str(message)) if message is not None else 'No message returned.',
        'messages': redact(json.dumps(
            {'message': message} if message is not None else {},
            ensure_ascii=False,
            indent=2,
        )),
    }
    item._api_responses = getattr(item, '_api_responses', [])
    item._api_responses.append(record)


class CaseTypeAPI:
    def __init__(self, session, token, backend, report_item=None):
        self.session = session
        self.token = token.removeprefix('Bearer ').strip()
        self.backend = backend
        self.config = CASE_TYPE_CONFIG['apis'][backend]
        self.report_item = report_item

    def request(self, method, case_id, *, authenticated=True, capture=True, **kwargs):
        base_url_env = self.config.get('base_url_env')
        base_url = (
            os.getenv(base_url_env, '').strip() if base_url_env else ''
        ) or self.config.get('base_url', '').strip()
        if not base_url:
            pytest.fail(
                f'Configure base_url or base_url_env for the {self.backend} API'
            )
        detail_path = self.config.get(
            'detail_path', CASE_TYPE_CONFIG['detail_path']
        ).format(case_id=case_id)
        headers = {'Accept': 'application/json'}
        if authenticated:
            headers['Authorization'] = f'Bearer {self.token}'
        try:
            response = self.session.request(
                method,
                base_url.rstrip('/') + detail_path,
                headers=headers,
                timeout=CASE_TYPE_CONFIG['timeout_seconds'],
                allow_redirects=False,
                **kwargs,
            )
            # Record every live request, including the initial GETs. A test can
            # fail during its read/precondition phase before it reaches the PUT;
            # omitting GETs made those failures look like no API call happened.
            if capture and self.report_item is not None:
                capture_case_type_response(self.report_item, response, self.backend)
            return response
        except requests.RequestException as exc:
            raise RuntimeError(
                f'Case Type {self.backend} transport failed ({type(exc).__name__})'
            ) from None

    def read(self, case_id):
        response = self.request(
            'GET', case_id, params=dict(self.config['detail_params'])
        )
        assert response.status_code == CASE_TYPE_CONFIG['success_status'], (
            f'{self.backend} case read returned HTTP {response.status_code}'
        )
        try:
            body = response.json()
        except ValueError:
            pytest.fail(f'{self.backend} case read did not return JSON')
        check_application(body)
        content = body.get('content', body) if isinstance(body, dict) else body
        rows = case_rows(content)
        assert rows, f'{self.backend} read-back response must contain case_type'
        for row in rows:
            assert str(row.get('case_id', case_id)) == str(case_id), (
                f'{self.backend} read returned another case'
            )
        fields = self.config['state_fields']
        missing = sorted({field for row in rows for field in fields if field not in row})
        assert not missing, (
            f'{self.backend} read-back is missing configured assignment/workflow fields: '
            + ', '.join(missing)
        )
        states = [{field: row[field] for field in fields} for row in rows]
        states.sort(key=lambda state: json.dumps(state, sort_keys=True, default=str))
        return {
            'case_types': [row['case_type'] for row in rows],
            'states': states,
        }

    def update(self, case_id, case_type, *, capture=True):
        try:
            response = self.request(
                CASE_TYPE_CONFIG['update_method'], case_id,
                capture=capture,
                json={'case_type': case_type},
            )
        except RuntimeError as update_error:
            observed = self.read(case_id)
            if normalized_case_types(observed['case_types']) == {
                case_type.strip().casefold()
            }:
                return
            raise RuntimeError(
                f'{self.backend} PUT transport failed ({update_error}); '
                f'GET confirmed case_type was not '
                f'updated to {case_type}'
            ) from None
        assert response.status_code == CASE_TYPE_CONFIG['success_status'], (
            f'{self.backend} case update returned HTTP {response.status_code}'
        )
        check_application(response_json(response))
        observed = self.read(case_id)
        assert normalized_case_types(observed['case_types']) == {
            case_type.strip().casefold()
        }, (
            f'{self.backend} did not persist case_type {case_type}; '
            f'observed {observed["case_types"]}'
        )


def response_json(response):
    try:
        return response.json()
    except ValueError:
        return None


def response_field(body, paths):
    for path in paths:
        value = body
        try:
            for part in path.split('.'):
                value = value[int(part)] if isinstance(value, list) else value[part]
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        return value
    return None


def response_signature(response, fields):
    body = response_json(response)
    signature = {'status': response.status_code}
    for field in fields:
        if field == 'status':
            continue
        signature[field] = response_field(
            body, CASE_TYPE_CONFIG['response_fields'].get(field, (field,))
        )
    return signature


def is_rejection_response(response):
    if response.status_code >= 400:
        return True
    body = response_json(response)
    if not isinstance(body, dict):
        return False
    envelope = body.get('response', body)
    if not isinstance(envelope, dict):
        return False
    return (
        envelope.get('error') in (1, True, '1')
        or str(envelope.get('success')).casefold() == 'false'
    )


def assert_response_allowed(response, spec, scenario, backend):
    assert response.status_code in spec['allowed_statuses'], (
        f'{scenario} {backend} returned unexpected HTTP {response.status_code}'
    )
    if spec['require_rejection']:
        assert is_rejection_response(response), (
            f'{scenario} {backend} response did not indicate rejection: '
            f'{response_signature(response, ("status", "error", "message"))!r}'
        )


def assert_response_parity(responses, fields, scenario):
    signatures = {
        backend: response_signature(response, fields)
        for backend, response in responses.items()
    }
    php, csharp = signatures['php'], signatures['csharp']
    differences = sorted(field for field in fields if php.get(field) != csharp.get(field))
    assert not differences, (
        f'{scenario} PHP/C# response mismatch in: {", ".join(differences)}'
    )


def restore_case_states(apis, originals):
    for backend, api in apis.items():
        case_id, original = originals[backend]
        current = api.read(case_id)
        if normalized_case_types(current['case_types']) != normalized_case_types(
            original['case_types']
        ):
            api.update(case_id, original['case_types'][0], capture=False)
        restored = api.read(case_id)
        assert normalized_case_types(restored['case_types']) == normalized_case_types(
            original['case_types']
        ), f'{backend} cleanup did not restore the original case type'
        assert restored['states'] == original['states'], (
            f'{backend} cleanup changed assignment/workflow state'
        )


def configured_api_pair(session, token, report_item):
    return {
        backend: CaseTypeAPI(session, token, backend, report_item)
        for backend in CASE_TYPE_CONFIG['apis']
    }


def read_pair(apis, scenario):
    originals = {}
    failures = []
    for backend, api in apis.items():
        try:
            case_id = CASE_TYPE_CONFIG['apis'][backend]['case_ids'][scenario]
            original = api.read(case_id)
            assert len(normalized_case_types(original['case_types'])) == 1, (
                f'{backend} study rows have inconsistent case types'
            )
            originals[backend] = (case_id, original)
        except Exception as exc:
            # Still send the paired backend's read so the report captures both
            # API outcomes, then fail before any update if a precondition failed.
            failures.append(f'{backend} precondition read failed: {exc}')
    assert not failures, '; '.join(failures)
    return originals


@pytest.fixture
def case_type_case(backend, scenario, request):
    token = os.getenv(CASE_TYPE_CONFIG['token_env'], '').strip()
    if not token:
        pytest.fail(f'Set {CASE_TYPE_CONFIG["token_env"]} in .env')

    scenario_config = CASE_TYPE_SCENARIOS[scenario]
    case_id = CASE_TYPE_CONFIG['apis'][backend]['case_ids'].get(scenario)
    assert str(case_id).isdigit() and int(case_id) > 0, (
        f'Configure a positive {backend} case ID for {scenario} in CASE_TYPE_CONFIG'
    )
    request.node.user_properties.extend((
        ('case_id', case_id),
        ('backend', backend),
        ('Scenario', f"{scenario} - {scenario_config.get('title', scenario)}"),
    ))
    with requests.Session() as session:
        api = CaseTypeAPI(session, token, backend, request.node)
        entry_state = api.read(case_id)
        assert len(normalized_case_types(entry_state['case_types'])) == 1, (
            f'{backend} study rows have inconsistent case types'
        )
        entry_type = entry_state['case_types'][0]
        assert normalized_case_types([entry_type]) <= normalized_case_types(
            CASE_TYPE_CONFIG['allowed_case_types']
        ), (
            f'{backend} has an unsupported initial case type'
        )

        original = entry_state
        expected_current = scenario_config.get('expected_current')
        if expected_current is not None:
            if normalized_case_types(entry_state['case_types']) != {
                expected_current.strip().casefold()
            }:
                api.update(case_id, expected_current, capture=False)
                original = api.read(case_id)
            else:
                original = entry_state

        try:
            yield api, case_id, original
        finally:
            current = api.read(case_id)
            if normalized_case_types(current['case_types']) != {
                entry_type.strip().casefold()
            }:
                api.update(case_id, entry_type, capture=False)
            restored = api.read(case_id)
            assert normalized_case_types(restored['case_types']) == {
                entry_type.strip().casefold()
            }, (
                f'{backend} cleanup did not restore the original case type'
            )
            assert restored['states'] == entry_state['states'], (
                f'{backend} cleanup changed assignment/workflow state'
            )


VALID_CASE_TYPE_SCENARIOS = tuple(
    scenario for scenario, spec in CASE_TYPE_SCENARIOS.items()
    if spec['kind'] == 'valid_update'
)
PAIRED_CASE_TYPE_SCENARIOS = tuple(
    scenario for scenario, spec in CASE_TYPE_SCENARIOS.items()
    if spec['kind'] in ('reject_unchanged', 'reject_unauthenticated')
)


@pytest.mark.parametrize('backend', tuple(CASE_TYPE_CONFIG['apis']))
@pytest.mark.parametrize('scenario', VALID_CASE_TYPE_SCENARIOS)
@pytest.mark.live
def test_case_type_update_preserves_assignment_and_workflow(case_type_case, scenario):
    api, case_id, original = case_type_case
    scenario_config = CASE_TYPE_SCENARIOS[scenario]
    target = scenario_config['case_type']
    assert target.strip().casefold() in normalized_case_types(
        CASE_TYPE_CONFIG['allowed_case_types']
    ), (
        f'Configure a supported case_type for {scenario}'
    )

    api.update(case_id, target)
    updated = api.read(case_id)
    assert normalized_case_types(updated['case_types']) == {target.strip().casefold()}, (
        f'{api.backend} did not persist case_type {target}'
    )
    assert updated['states'] == original['states'], (
        f'{api.backend} case type update changed assignment/workflow state'
    )


@pytest.mark.parametrize('scenario', PAIRED_CASE_TYPE_SCENARIOS)
@pytest.mark.live
def test_case_type_negative_requests_preserve_state_and_compare_responses(scenario, request):
    spec = CASE_TYPE_SCENARIOS[scenario]
    request.node.user_properties.append((
        'Scenario',
        f"{scenario} - {spec.get('title', scenario)}",
    ))
    token = os.getenv(CASE_TYPE_CONFIG['token_env'], '').strip()
    if not token:
        pytest.fail(f'Set {CASE_TYPE_CONFIG["token_env"]} in .env')

    with requests.Session() as session:
        apis = configured_api_pair(session, token, request.node)
        originals = read_pair(apis, scenario)
        responses = {}
        problems = []
        try:
            for backend, api in apis.items():
                case_id, _ = originals[backend]
                responses[backend] = api.request(
                    CASE_TYPE_CONFIG['update_method'],
                    case_id,
                    authenticated=spec['kind'] != 'reject_unauthenticated',
                    json=spec['payload'],
                )
            for backend, api in apis.items():
                case_id, original = originals[backend]
                current = api.read(case_id)
                if normalized_case_types(current['case_types']) != normalized_case_types(
                    original['case_types']
                ):
                    problems.append(f'{backend} case type changed')
                if current['states'] != original['states']:
                    problems.append(f'{backend} assignment/workflow state changed')
            for backend, response in responses.items():
                try:
                    assert_response_allowed(response, spec, scenario, backend)
                except AssertionError as exc:
                    problems.append(str(exc))
            try:
                assert_response_parity(
                    responses, spec['compare_fields'], scenario
                )
            except AssertionError as exc:
                problems.append(str(exc))
        finally:
            restore_case_states(apis, originals)
        assert not problems, f'{scenario} validation failed: ' + '; '.join(problems)


@pytest.mark.parametrize(
    'scenario',
    tuple(
        scenario for scenario, spec in CASE_TYPE_SCENARIOS.items()
        if spec['kind'] == 'response_parity'
    ),
)
@pytest.mark.live
def test_case_type_valid_update_response_parity(scenario, request):
    spec = CASE_TYPE_SCENARIOS[scenario]
    request.node.user_properties.append((
        'Scenario',
        f"{scenario} - {spec.get('title', scenario)}",
    ))
    token = os.getenv(CASE_TYPE_CONFIG['token_env'], '').strip()
    if not token:
        pytest.fail(f'Set {CASE_TYPE_CONFIG["token_env"]} in .env')

    with requests.Session() as session:
        apis = configured_api_pair(session, token, request.node)
        originals = read_pair(apis, scenario)
        responses = {}
        try:
            for backend, api in apis.items():
                case_id, _ = originals[backend]
                responses[backend] = api.request(
                    CASE_TYPE_CONFIG['update_method'], case_id,
                    json={'case_type': spec['case_type']}
                )
                assert responses[backend].status_code == spec['expected_status'], (
                    f'{scenario} {backend} returned HTTP '
                    f'{responses[backend].status_code}'
                )
                check_application(response_json(responses[backend]))
            assert_response_parity(
                responses, spec['compare_fields'], scenario
            )
            for backend, api in apis.items():
                case_id, original = originals[backend]
                current = api.read(case_id)
                assert normalized_case_types(current['case_types']) == {
                    spec['case_type'].strip().casefold()
                }, f'{scenario} did not update {backend} case type'
                assert current['states'] == original['states'], (
                    f'{scenario} changed {backend} assignment/workflow state'
                )
        finally:
            restore_case_states(apis, originals)
