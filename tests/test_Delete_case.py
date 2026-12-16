"""Delete Case tests and helpers; offline utilities use report/templates subcommands."""
import argparse
import ast
import copy
import json
import importlib.util
import os
import string
import sys
import time
import uuid
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import quote, urlsplit
import xml.etree.ElementTree as ET

import pytest
import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / '.env', override=False)

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from swagger_report import capture_response, delete_metadata, render_report, safe_body

with (Path(__file__).resolve().parents[1] / "config.json").open(encoding="utf-8") as config_file:
    config_data = json.load(config_file)
DELETE_CASE_CONFIG = config_data["DELETE_CASE_CONFIG"]
DELETE_CASE_SCENARIOS = config_data["DELETE_CASE_SCENARIOS"]
BACKENDS = config_data["DELETE_CASE_BACKENDS"]
UNCHANGED = config_data["DELETE_CASE_UNCHANGED"]
DELETE_CASE_INPUTS = config_data["LIVE_CASE_INPUTS"].get("delete") or config_data["DELETE_CASE_INPUTS"]
DELETE_CASE_WORKLISTS = config_data["DELETE_CASE_WORKLISTS"]
DELETE_CASE_WORKLIST_SCENARIOS = config_data["DELETE_CASE_WORKLIST_SCENARIOS"]


# API request, case-selection, and response helpers.

def value_at(body, path):
    if path == '$':
        return body
    for part in path.split('.'):
        body = body[int(part)] if isinstance(body, list) else body[part]
    return body


def worklist_body(response):
    """The fetch_sequence worklists return SSE; completed returns plain JSON."""
    if 'text/event-stream' not in response.headers.get('Content-Type', '').lower():
        try:
            return response.json()
        except ValueError:
            raise ValueError('Worklist returned neither JSON nor an event stream') from None
    events, data = [], []

    def finish():
        if data:
            payload = '\n'.join(data)
            if payload != '[DONE]':
                try:
                    events.append(json.loads(payload))
                except ValueError:
                    raise ValueError('Worklist event contains invalid JSON') from None
            data.clear()

    for line in response.text.splitlines():
        if not line:
            finish()
        elif line.startswith('data:'):
            data.append(line[5:].lstrip(' '))
    finish()
    return events


def expectation_valid(expected):
    assert isinstance(expected, dict), 'A documented response expectation is required'
    statuses = expected.get('statuses')
    assert isinstance(statuses, list) and statuses, 'Configure exact documented HTTP statuses'
    assert all(type(s) is int and 100 <= s < 500 for s in statuses), 'Server errors cannot be expected'
    assert isinstance(expected.get('fields'), dict), 'Configure fields ({} for an empty/non-JSON body)'
    for field in expected['fields'].values():
        assert isinstance(field.get('path'), str) and field['path'], 'Each field needs a JSON path'
        assert 'value' in field, 'Each field needs an expected value'


def check_response(response, expected):
    assert response.status_code in expected['statuses'], f'Unexpected HTTP {response.status_code}'
    if response.status_code in expected.get('status_only', []):
        return {'status': response.status_code, 'fields': {'error': 1}}
    fields = expected['fields']
    body = response.json() if fields else None
    actual = {}
    for name, field in fields.items():
        observed = value_at(body, field['path'])
        if field.get('transform') == 'length':
            observed = len(observed or [])
        elif field.get('transform') == 'distinct_count':
            observed = len({str(row[field['field']]) for row in observed
                            if isinstance(row, dict) and row.get(field['field']) not in (None, '')})
        if field.get('operator') == 'gte':
            assert observed >= field['value'], f'Business field {name} is below the required minimum'
        else:
            assert observed == field['value'], f'Business field {name}: expected {field["value"]!r}, received {observed!r}'
        # Explicit contract mapping supports numeric enums versus string labels.
        actual[name] = field.get('canonical', observed)
    return {'status': response.status_code, 'fields': actual}


class DeleteSuite:
    def __init__(self, contract, cases, token, session=None, selection=None, worklists=None, worklist_scenarios=None):
        self.contract = contract
        self.cases = cases
        self.token = token
        self.session = session or requests.Session()
        self.used = set()
        self.selection = selection or {}
        self.worklists = worklists or {}
        self.worklist_scenarios = worklist_scenarios or {}
        self.last_selection = None
        self.report_item = None
        self.timeout = float(contract.get('timeout_seconds', 30))
        assert self.timeout > 0
        assert token, 'Set UAT_API_TOKEN'

    def close(self):
        self.session.close()

    def record_request_failure(self, backend, method, url, headers, params, exc, inputs=None, target=False):
        if self.report_item is None:
            return
        activity = getattr(self.report_item, 'api_activity', None)
        if activity is None:
            activity = []
            self.report_item.api_activity = activity
        parsed = urlsplit(url)
        context = inputs or {}
        case_id = (
            context.get('Case_id')
            or context.get('case_id')
            or context.get('path_parameters', {}).get('case_id')
        )
        input_details = {
            'headers': dict(headers),
            'query_parameters': params or {},
            'test_context': context,
        }
        if case_id is not None:
            input_details['Case_id'] = case_id
        activity.append({
            'operation': f'API request ({backend.upper()})',
            'method': method,
            'url': parsed.netloc + parsed.path,
            'http_status': 'No response',
            'inputs': safe_body(input_details),
            'response_message': f'Request failed before a response ({type(exc).__name__}).',
            'delete_target': target,
        })

    def record_api_activity(self, backend, response, inputs=None, request_data=None, target=False):
        if self.report_item is None:
            return
        request_data = request_data or {}
        request_object = getattr(response, 'request', None)
        url = request_data.get('url') or getattr(request_object, 'url', '')
        method = request_data.get('method') or getattr(request_object, 'method', 'GET')
        headers = request_data.get('headers') or getattr(request_object, 'headers', {})
        params = request_data.get('params', {})
        is_mock = isinstance(response, Mock)
        if is_mock:
            json_method = getattr(response, 'json', None)
            body = getattr(json_method, 'return_value', None)
            if (getattr(json_method, 'side_effect', None) is not None
                    or not isinstance(body, (dict, list, str, int, float, bool, type(None)))):
                body = None
                body_text = 'Response body not decoded by the reporting hook.'
            else:
                body_text = json.dumps(safe_body(body), ensure_ascii=False, indent=2)
        else:
            response_content = response.content
            try:
                body = json.loads(response_content) if response_content else None
                body_text = json.dumps(safe_body(body), ensure_ascii=False, indent=2)
            except (ValueError, TypeError):
                body = None
                body_text = response.text
        business = body.get('response', {}) if isinstance(body, dict) else {}
        message = ''
        for source in (business, body):
            if isinstance(source, dict):
                message = next((str(source[key]) for key in ('message', 'sys_msg', 'detail')
                                if source.get(key)), '')
                if message:
                    break
        activity = getattr(self.report_item, 'api_activity', None)
        if activity is None:
            activity = []
            self.report_item.api_activity = activity
        backend_label = {'php': 'PHP', 'csharp': 'C#'}.get(backend, backend.upper())
        context = inputs or {}
        case_id = (
            context.get('Case_id')
            or context.get('case_id')
            or context.get('path_parameters', {}).get('case_id')
        )
        input_details = {
            'headers': dict(headers),
            'query_parameters': params,
            'test_context': context,
        }
        if case_id is not None:
            input_details['Case_id'] = case_id
        activity.append({
            'operation': f'{"Delete case" if target else "API request"} ({backend_label})',
            'method': method,
            'url': urlsplit(url).netloc + urlsplit(url).path,
            'http_status': response.status_code,
            'inputs': safe_body(input_details),
            'response_message': message,
            'response_body': body_text,
            'delete_target': target,
        })
        capture_response_target = response
        if is_mock:
            prepared = requests.Request(
                method, url, params=params or None, headers=headers,
            ).prepare()
            capture_response_target = requests.Response()
            capture_response_target.status_code = response.status_code
            capture_response_target.url = prepared.url
            capture_response_target.request = prepared
            capture_response_target.headers['Content-Type'] = 'application/json'
            capture_response_target._content = body_text.encode('utf-8')
        elif not isinstance(request_object, requests.PreparedRequest) and request_data:
            prepared = requests.Request(
                method, url, params=params or None, headers=headers,
            ).prepare()
            response.request = prepared
            response.url = prepared.url
        capture_response(self.report_item, capture_response_target, backend)
        records = getattr(self.report_item, '_api_responses', [])
        if inputs:
            records[-1]['inputs']['test_context'] = safe_body(inputs)

    @staticmethod
    def auth_headers(token):
        scheme = os.getenv('UAT_AUTH_SCHEME', 'Bearer').strip()
        token = token.removeprefix('Bearer ').strip()
        authorization = f'{scheme} {token}' if scheme else token
        return {'Accept': 'application/json', 'Authorization': authorization}

    def url(self, backend, template, record, case_id=None):
        api = self.contract['apis'][backend]
        for _, field, _, _ in string.Formatter().parse(template):
            if field and not (field == 'case_id' and case_id is not None):
                assert record.get(field) is not None and str(record[field]).strip(), f'Configure path value {field}'
        substitutions = {key: quote(str(val), safe='') for key, val in record.items()}
        if case_id is not None:
            substitutions['case_id'] = quote(str(case_id), safe='')
        path = template.format(**substitutions)
        base = api['base_url'].rstrip('/')
        assert urlsplit(base).scheme == 'https', 'Live API base URLs must use HTTPS'
        assert not urlsplit(path).netloc and not urlsplit(path).scheme, 'Paths must be relative'
        return base + '/' + path.lstrip('/')

    def send(self, backend, template, record, method='GET', auth='valid', case_id=None, target=True):
        api = self.contract['apis'][backend]
        token = os.environ.get(api.get('token_env', ''), self.token)
        if auth == 'invalid':
            token = self.contract['authentication']['invalid_token']
        elif auth == 'expired':
            token = os.environ[self.contract['authentication']['expired_token_env']]
        headers = {'Accept': 'application/json'}
        if auth != 'missing':
            headers = self.auth_headers(token)
        start = time.perf_counter()
        url = self.url(backend, template, record, case_id)
        values = dict(record)
        if case_id is not None:
            values['case_id'] = case_id
        path_parameters = {field: values[field] for _, field, _, _ in string.Formatter().parse(template)
                           if field and field in values}
        inputs = {'path_parameters': path_parameters}
        if 'case_id' in path_parameters:
            inputs['Case_id'] = path_parameters['case_id']
        try:
            response = self.session.request(
                method, url, headers=headers,
                timeout=self.timeout, allow_redirects=False,
            )
        except requests.RequestException as exc:
            self.record_request_failure(backend, method, url, headers, None, exc, inputs, target)
            raise
        self.record_api_activity(
            backend, response,
            inputs,
            {'method': method, 'url': url, 'headers': headers},
            target=target,
        )
        return response, time.perf_counter() - start

    @staticmethod
    def matches(row, predicate):
        try:
            actual = value_at(row, predicate['path'])
        except (KeyError, IndexError, TypeError):
            return False
        operator = predicate.get('operator', 'eq')
        assert operator in ('eq', 'gte', 'length_gte', 'distinct_gte', 'truthy'), 'Unknown eligibility operator'
        if operator == 'distinct_gte':
            return isinstance(actual, list) and len({str(row[predicate['field']]) for row in actual
                if isinstance(row, dict) and row.get(predicate['field']) not in (None, '')}) >= predicate['value']
        if operator == 'truthy':
            return bool(actual)
        if operator == 'length_gte':
            return isinstance(actual, (list, dict, str)) and len(actual) >= predicate['value']
        if operator == 'eq':
            return actual == predicate['value']
        return type(actual) in (int, float) and actual >= predicate['value']

    def observe(self, backend, record, expectations):
        result = {}
        for name, expected in expectations.items():
            probe = self.contract['apis'][backend]['probes'][name]
            source, path = (probe.get('backend', backend), probe['path']) if isinstance(probe, dict) else (backend, probe)
            if isinstance(probe, dict) and probe.get('workflow'):
                workflow = self.selection['workflows'][probe['workflow']]
                token = os.environ.get(self.contract['apis'][source].get('token_env', ''), self.token)
                params = dict(workflow['params'], token=token, correlationId=str(uuid.uuid4()))
                try:
                    url = self.url(source, path, record)
                    response = self.session.get(url, params=params,
                        headers=self.auth_headers(token),
                        timeout=self.timeout, allow_redirects=False)
                except requests.RequestException as exc:
                    self.record_request_failure(source, 'GET', url, self.auth_headers(token), params, exc,
                                                {'case_id': record.get('case_id')})
                    raise RuntimeError(f'{source}: worklist observation failed ({type(exc).__name__})') from None
                safe_params = {key: value for key, value in params.items()
                               if key.lower() not in ('token', 'authorization')}
                self.record_api_activity(
                    source, response, {'case_id': record.get('case_id'), **safe_params},
                    {'method': 'GET', 'url': url,
                     'headers': self.auth_headers(token), 'params': params},
                )
                assert response.status_code in expected['statuses'], 'Worklist observation failed'
                body = worklist_body(response)
                ids = set()

                def visit(value):
                    if isinstance(value, dict):
                        assert value.get('error') not in (1, True, '1'), 'Worklist observation returned an application error'
                        if workflow['id_field'] in value:
                            ids.add(str(value[workflow['id_field']]))
                        else:
                            for child in value.values():
                                visit(child)
                    elif isinstance(value, list):
                        for child in value:
                            visit(child)

                visit(body)
                present = str(record['case_id']) in ids
                assert present == expected['fields']['present']['value'], 'Case worklist membership differs from expectation'
                result[name] = {'status': response.status_code, 'fields': {'present': present}}
                continue
            response, _ = self.send(source, path, record, target=False)
            result[name] = check_response(response, expected)
        return result

    def verify_deleted_from_worklist(self, record):
        """Verify the deleted pair is absent from a configured post-delete worklist."""
        settings = self.contract['post_delete_worklist']
        backend = settings['backend']
        workflow = self.selection['workflows'][settings['workflow']]
        api = self.contract['apis'][backend]
        token = os.environ.get(api.get('token_env', ''), self.token)
        params = dict(workflow['params'], token=token, correlationId=str(uuid.uuid4()))
        path = workflow['path']
        url = self.url(backend, path, {})
        try:
            response = self.session.get(
                url, params=params, headers=self.auth_headers(token),
                timeout=self.timeout, allow_redirects=False,
            )
        except requests.RequestException as exc:
            self.record_request_failure(
                backend, 'GET', url, self.auth_headers(token), params,
                exc, {'case_id': record},
            )
            raise RuntimeError(f'{backend}: post-delete worklist request failed ({type(exc).__name__})') from None
        safe_params = {key: value for key, value in params.items()
                       if key.lower() not in ('token', 'authorization')}
        self.record_api_activity(
            backend, response, {'case_ids': record, **safe_params},
            {'method': 'GET', 'url': url,
             'headers': self.auth_headers(token), 'params': params},
        )
        assert response.status_code in (200,), 'Post-delete worklist observation failed'
        body = worklist_body(response)
        ids = set()

        def visit(value):
            if isinstance(value, dict):
                assert value.get('error') not in (1, True, '1'), 'Worklist observation returned an application error'
                if workflow['id_field'] in value:
                    ids.add(str(value[workflow['id_field']]))
                else:
                    for child in value.values():
                        visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)

        visit(body)
        deleted_ids = {str(data['case_id']) for data in record.values() if isinstance(data, dict)}
        present = sorted(deleted_ids & ids)
        assert not present, f'Deleted cases remain in the post-delete worklist: {present}'

    def worklist_ids(self, name):
        """Read every page; a truncated or invalid response cannot prove absence."""
        config = self.worklists[name]
        url = config['url']
        assert urlsplit(url).scheme == 'https' and urlsplit(url).netloc, 'Worklist URL must use HTTPS'
        assert config['method'] == 'GET', 'Worklist method must be GET'
        page_size, max_pages = int(config['page_size']), int(config['max_pages'])
        assert page_size > 0 and max_pages > 0
        api = self.contract['apis'][config['backend']]
        token = os.environ.get(api.get('token_env', ''), self.token)
        ids, pages = set(), set()
        offset = 0
        for _ in range(max_pages):
            params = dict(config['params'])
            params[config['limit_param']] = page_size
            params[config['offset_param']] = offset
            try:
                response = self.session.request(
                    config['method'], url, params=params,
                    headers=self.auth_headers(token),
                    timeout=self.timeout, allow_redirects=False,
                )
            except requests.RequestException as exc:
                self.record_request_failure(config['backend'], config['method'], url,
                                            self.auth_headers(token), params, exc)
                raise RuntimeError(f'Worklist request failed ({type(exc).__name__})') from None
            self.record_api_activity(
                config['backend'], response,
                {'limit': page_size, 'offset': offset},
                {'method': config['method'], 'url': url,
                 'headers': self.auth_headers(token), 'params': params},
            )
            assert response.status_code == 200, f'Worklist returned HTTP {response.status_code}'
            body = response.json()
            assert value_at(body, config['error_path']) == config['success_value'], 'Worklist returned an application error'
            rows = value_at(body, config['rows_path'])
            assert isinstance(rows, list), 'Worklist case collection must be a list'
            if not rows:
                return ids
            assert all(isinstance(row, dict) and row.get(config['case_id_field']) is not None for row in rows), 'Worklist row is missing its case ID'
            page_ids = tuple(str(row[config['case_id_field']]) for row in rows)
            assert page_ids not in pages, 'Worklist pagination repeated a page; cannot verify absence'
            pages.add(page_ids)
            ids.update(page_ids)
            offset += len(rows)
        raise AssertionError('Worklist pagination reached max_pages; cannot verify absence')

    def validate(self, scenario, method, variant=None):
        """Validate both backends and all samples before the first mutation."""
        spec = copy.deepcopy(self.contract['scenarios'][scenario])
        if variant:
            spec = spec['variants'][variant]
        spec['post_delete_worklist_scenarios'] = self.contract.get('post_delete_worklist_scenarios', [])
        for backend in BACKENDS:
            for phase in ('before', 'after'):
                spec[backend][phase] = {
                    name: expectation for name, expectation in spec[backend][phase].items()
                    if not (isinstance(self.contract['apis'][backend]['probes'][name], dict)
                            and self.contract['apis'][backend]['probes'][name].get('workflow'))
                }
        if scenario == 'DEL_004':
            # A missing-ID request has no target case or case state to inspect.
            assert method == 'DELETE'
            assert spec.get('documented_rule'), 'Configure the missing-ID rejection rule'
            for backend in BACKENDS:
                expected = spec[backend]
                expectation_valid(expected['response'])
                assert not expected['before'] and not expected['after'], (
                    'Missing-ID tests must not require case observations'
                )
                path = self.contract['apis'][backend]['missing_id_path']
                assert '{case_id}' not in path
                self.url(backend, path, {})
            return spec, [{backend: {} for backend in BACKENDS}]
        key = f'{scenario}_{variant}' if variant else scenario
        count = int(spec.get('samples', 1)) if scenario == 'DEL_023' else 1
        assert count >= (2 if scenario == 'DEL_023' else 1)
        record_key = key if method == 'DELETE' else f'{key}_{method}'
        records = self.cases.get(record_key, [])
        assert records, f'{record_key}: configure disposable PHP and C# case IDs in config.json under DELETE_CASE_INPUTS'
        self.last_selection = {'scenario': record_key, 'records': copy.deepcopy(records[:count])}
        assert spec.get('documented_rule'), f'{scenario}: cases selected; configure the expected deletion business rule'
        assert len(records) >= count, f'{scenario}: insufficient distinct disposable pairs'
        required = {'case'}
        required |= {'attachments'} if scenario == 'DEL_017' else set()
        required |= {'studies'} if scenario == 'DEL_018' else set()
        for backend in BACKENDS:
            expected = spec[backend]
            response_spec = expected['methods'][method] if scenario == 'DEL_024' else expected['response']
            expectation_valid(response_spec)
            if scenario == 'DEL_003':
                expectation_valid(expected['repeat_response'])
            if scenario == 'DEL_020':
                assert response_spec['fields'], 'Response parity requires business field mappings'
            for phase in ('before', 'after'):
                probes = expected[phase]
                assert required <= probes.keys(), f'{scenario}: missing required {phase} observations'
                for expectation in probes.values():
                    expectation_valid(expectation)
                if phase == 'before':
                    assert probes['case']['fields'], 'Read-back must verify the initial workflow state'
                    assert all(200 <= s < 300 for s in probes['case']['statuses'])
            assert expected['before'].keys() == expected['after'].keys(), 'Read the same probes before and after'
            if scenario in UNCHANGED:
                assert expected['before'] == expected['after'], 'Rejected requests must preserve observed state'
            if scenario == 'DEL_023':
                assert float(spec['max_seconds'][backend]) > 0
            if scenario == 'DEL_003':
                assert expected['before'] != expected['after'], 'First DELETE must establish deletion before repeat'
            for record in records[:count]:
                assert record.get('disposable') is True, (
                    f'{record_key}: Only explicitly disposable cases are permitted. '
                    'Provide distinct verified disposable PHP and C# case IDs in '
                    'config.json under DELETE_CASE_INPUTS, then set disposable to true.'
                )
                data = record[backend]
                assert type(data['case_id']) is int and data['case_id'] > 0, (
                    f'{record_key}: configure a positive disposable {backend} case_id in '
                    'config.json under DELETE_CASE_INPUTS'
                )
                api = self.contract['apis'][backend]
                self.url(backend, api['delete_path'], data)
                for name in expected['before']:
                    probe = api['probes'][name]
                    source, path = (probe.get('backend', backend), probe['path']) if isinstance(probe, dict) else (backend, probe)
                    self.url(source, path, data)
        if scenario in ('DEL_011', 'DEL_012'):
            authentication = self.contract['authentication']
            token = authentication['invalid_token'] if scenario == 'DEL_011' else os.getenv(authentication['expired_token_env'])
            assert token, 'Configure a negative token; use a genuinely issued expired token for DEL_012'
            assert token != self.token, 'Negative token must differ from the valid token'
        if scenario in {f'DEL_{i:03}' for i in range(5, 10)}:
            assert 'invalid_id' in spec, 'Configure the invalid identifier for this scenario'
            assert type(spec['invalid_id']) in (str, int, float), 'Invalid identifier must be explicitly supplied'
            raw = str(spec['invalid_id'])
            valid = {
                'DEL_005': lambda: raw.isalpha(),
                'DEL_006': lambda: int(raw) < 0,
                'DEL_007': lambda: raw == '0',
                'DEL_008': lambda: '.' in raw and float(raw) != int(float(raw)),
                'DEL_009': lambda: int(raw) > int(self.contract['max_case_id']),
            }
            assert valid[scenario](), 'Invalid ID does not match the scenario'
        # Reserve samples only for scenarios that can mutate or delete a case.
        mutating_scenarios = {
            'DEL_001', 'DEL_002', 'DEL_003', 'DEL_013', 'DEL_014',
            'DEL_015', 'DEL_017', 'DEL_018', 'DEL_020', 'DEL_021',
            'DEL_023',
        }
        reserved = set()
        reserves_delete = method == 'DELETE' and (
            scenario in mutating_scenarios or scenario not in UNCHANGED
        )
        if reserves_delete:
            for record in records[:count]:
                for backend in BACKENDS:
                    identity = (backend, record[backend]['case_id'])
                    assert identity not in self.used | reserved, 'Disposable ID was reused in this run'
                    reserved.add(identity)
            self.used.update(reserved)
        return spec, copy.deepcopy(records[:count])

    def run(self, scenario, method='DELETE', variant=None):
        spec, records = self.validate(scenario, method, variant)
        timings = {backend: [] for backend in BACKENDS}
        for index, record in enumerate(records):
            # Verify both preconditions before deleting either equivalent case.
            before, precondition_failures = {}, []
            for backend in BACKENDS:
                try:
                    before[backend] = self.observe(backend, record[backend], spec[backend]['before'])
                except (AssertionError, KeyError, ValueError, requests.RequestException, RuntimeError) as exc:
                    precondition_failures.append(f'{backend} precondition: {exc}')
            assert not precondition_failures, (
                '\n'.join(precondition_failures) + '\nDelete requests were not sent.'
            )
            assert {k: v['fields'] for k, v in before['php'].items()} == {
                k: v['fields'] for k, v in before['csharp'].items()
            }, 'Initial cases are not equivalent; use common semantic field names'
            outcomes = {}
            after = {}
            failures = []
            # Alternate service order to reduce systematic timing bias.
            for backend in BACKENDS[::1 if index % 2 == 0 else -1]:
                api, expected = self.contract['apis'][backend], spec[backend]
                route = api['missing_id_path'] if scenario == 'DEL_004' else api['delete_path']
                auth = spec.get('auth', {'DEL_010': 'missing', 'DEL_011': 'invalid', 'DEL_012': 'expired'}.get(scenario, 'valid'))
                response, elapsed = self.send(backend, route, record[backend], method, auth, spec.get('invalid_id'))
                timings[backend].append(elapsed)
                response_spec = expected['methods'][method] if scenario == 'DEL_024' else expected['response']
                try:
                    outcomes[backend] = check_response(response, response_spec)
                except (AssertionError, KeyError, ValueError) as exc:
                    failures.append(f'{backend} response: {exc}')
                try:
                    after[backend] = self.observe(backend, record[backend], expected['after'])
                    if scenario in UNCHANGED:
                        assert before[backend] == after[backend], 'Rejected request changed observed state'
                    if scenario == 'DEL_003':
                        repeated, _ = self.send(backend, route, record[backend], method)
                        check_response(repeated, expected['repeat_response'])
                        assert after[backend] == self.observe(backend, record[backend], expected['after']), 'Repeat delete changed state'
                except (AssertionError, KeyError, ValueError) as exc:
                    failures.append(f'{backend} state/repeat: {exc}')
            assert not failures, '\n'.join(failures)
            if scenario in spec.get('post_delete_worklist_scenarios', []):
                self.verify_deleted_from_worklist(record)
            if scenario == 'DEL_020':
                assert outcomes['php']['fields'] == outcomes['csharp']['fields'], 'Business response parity failed'
            if {k: v['fields'] for k, v in after['php'].items()} != {
                k: v['fields'] for k, v in after['csharp'].items()
            }:
                assert spec.get('state_difference_reason'), 'Document differing state representations'
            statuses = [outcomes[b]['status'] for b in BACKENDS]
            if statuses[0] != statuses[1]:
                assert spec.get('status_difference_reason'), 'Document the HTTP status difference'
        if scenario == 'DEL_023':
            for backend, samples in timings.items():
                assert max(samples) <= float(spec['max_seconds'][backend]), f'{backend} exceeded maximum latency'
        return timings


# Optional offline command-line utilities; pytest never runs these automatically.

def read_results(source):
    results = []
    for case in ET.parse(source).iter('testcase'):
        name = case.get('name', '')
        filename = case.get('file') or case.get('classname', '').replace('.', '/') + '.py'
        nodeid = f'{filename}::{name}'
        failure = case.find('failure')
        if failure is None:
            failure = case.find('error')
        skipped = case.find('skipped')
        outcome = 'failed' if failure is not None else 'skipped' if skipped is not None else 'passed'
        metadata = delete_metadata(nodeid) if filename.endswith('test_delete_case.py') else {
            'title': name, 'method': 'TEST', 'expected': 'Verify the test assertions.'}
        properties = {}
        for prop in case.findall('./properties/property'):
            value = prop.get('value', '')
            try:
                value = ast.literal_eval(value)
            except (ValueError, SyntaxError):
                pass
            properties[prop.get('name', '')] = value
        actual = ('Assertions passed in the saved run.' if outcome == 'passed'
                  else skipped.get('message', 'Skipped') if skipped is not None
                  else failure.get('message', 'Test failed'))
        results.append(dict(
            **metadata, nodeid=nodeid, outcome=outcome, duration=float(case.get('time', 0)),
            actual=actual + ' HTTP response bodies were not captured in this JUnit report.',
            error=(failure.text or failure.get('message', '')) if failure is not None else '',
            responses=[], properties=safe_body(properties),
        ))
    return results


def build_templates():
    return copy.deepcopy((DELETE_CASE_CONFIG['contract'], DELETE_CASE_CONFIG['cases']))


def create_delete_case_templates(destination=Path(__file__).resolve().parents[1] / 'delete-case-inputs'):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    for name, data in zip(('contract.json', 'cases.json'), build_templates()):
        # Exclusive creation prevents accidentally overwriting curated inputs.
        with (destination / name).open('x', encoding='utf-8') as stream:
            json.dump(data, stream, indent=2)
            stream.write('\n')
    print(f'Created templates in {destination}. Fill contract and disposable case details before running.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    report_parser = commands.add_parser('report', help='Render saved JUnit results without running API tests')
    report_parser.add_argument('--junit', type=Path, required=True, help='Existing JUnit results file to convert')
    report_parser.add_argument('--output', type=Path, required=True, help='Destination HTML report path')
    templates_parser = commands.add_parser('templates', help='Export configuration snapshots without contacting UAT')
    templates_parser.add_argument('destination', nargs='?', type=Path, default=Path(__file__).resolve().parents[1] / 'delete-case-inputs')
    args = parser.parse_args(argv)
    if args.command == 'templates':
        if not args.destination.is_absolute():
            args.destination = Path(__file__).resolve().parents[1] / args.destination
        create_delete_case_templates(args.destination)
        return
    if not args.output.is_absolute():
        args.output = Path(__file__).resolve().parents[1] / args.output
    results = read_results(args.junit)
    if not results:
        report_parser.error('The JUnit report contains no test results')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(render_report(results), encoding='utf-8')
    print(f'Generated {args.output} from {args.junit} ({len(results)} results; no API requests sent)')


# Live API tests.

SCENARIO_PARAMETERS = [
    pytest.param(scenario, id=f'{scenario}-{DELETE_CASE_SCENARIOS[scenario]}')
    for scenario in sorted(DELETE_CASE_SCENARIOS)
    if scenario not in (DELETE_CASE_CONFIG['status_scenario'], DELETE_CASE_CONFIG['method_scenario'])
]


@pytest.fixture(scope='module')
def delete_suite(request):
    if hasattr(request.config, 'workerinput'):
        pytest.fail('Run deletion tests serially; disposable ID allocation is process-local')
    try:
        settings = copy.deepcopy(DELETE_CASE_CONFIG)
        for api in settings['contract']['apis'].values():
            env_name = api.get('base_url_env')
            if env_name:
                parsed = urlsplit(os.getenv(env_name, '').strip())
                api['base_url'] = f'{parsed.scheme}://{parsed.netloc}' if parsed.scheme and parsed.netloc else ''
        suite = DeleteSuite(
            settings['contract'], copy.deepcopy(DELETE_CASE_INPUTS),
            os.getenv(settings['token_env']) or os.getenv(settings['fallback_token_env']),
            selection=settings.get('random_selection'),
        )
    except (ValueError, OSError) as exc:
        pytest.fail(str(exc), pytrace=False)
    yield suite
    suite.close()


@pytest.fixture(autouse=True)
def omit_offline_regressions_from_html_report(request):
    """Keep mocked helper checks out of the report of the 24 live cases."""
    if 'live' not in request.node.keywords:
        request.node.add_marker('omit_from_html_report')


@pytest.fixture
def selected_cases_in_report(delete_suite, record_property):
    delete_suite.last_selection = None
    yield
    if delete_suite.last_selection:
        record_property('selected_cases', delete_suite.last_selection)


@pytest.mark.live
@pytest.mark.usefixtures('selected_cases_in_report')
@pytest.mark.parametrize('scenario', SCENARIO_PARAMETERS)
def test_delete_case(scenario, delete_suite, record_property, request):
    delete_suite.report_item = request.node
    timings = delete_suite.run(scenario)
    record_property('delete_timings_seconds', timings)




@pytest.mark.live
@pytest.mark.usefixtures('selected_cases_in_report')
@pytest.mark.parametrize('variant', DELETE_CASE_CONFIG['status_variants'])
def test_delete_case_status_parity(variant, delete_suite, request):
    delete_suite.report_item = request.node
    delete_suite.run(DELETE_CASE_CONFIG['status_scenario'], variant=variant)


@pytest.mark.live
@pytest.mark.usefixtures('selected_cases_in_report')
@pytest.mark.parametrize('method', DELETE_CASE_CONFIG['other_methods'])
def test_delete_case_method_handling(method, delete_suite, request):
    delete_suite.report_item = request.node
    # GET may legitimately be the retrieve route. Its documented response belongs
    # in methods.GET, and the same before/after observations prove no deletion.
    delete_suite.run(DELETE_CASE_CONFIG['method_scenario'], method)


# Offline selection and API-behavior checks (mocked requests only).

@pytest.fixture
def suite(request, monkeypatch):
    monkeypatch.setenv('UAT_API_TOKEN', 'test-token')
    session = Mock()
    session.get.return_value.status_code = 200
    session.get.return_value.headers = {'Content-Type': 'application/json'}
    session.get.return_value.json.return_value = {
        'response': {'error': 0, 'cases': [
            {'case_id': str(i), 'study_count': i % 3} for i in range(1, 21)
        ]},
    }
    settings = copy.deepcopy(DELETE_CASE_CONFIG)
    for api in settings['contract']['apis'].values():
        env_name = api.get('base_url_env')
        if env_name:
            parsed = urlsplit(os.getenv(env_name, '').strip())
            api['base_url'] = f'{parsed.scheme}://{parsed.netloc}' if parsed.scheme and parsed.netloc else ''
    cases = {key: [{'disposable': True, 'php': {'case_id': 101},
                    'csharp': {'case_id': 102, 'type': 'unassigned'}}]
             for key in ('DEL_001', 'DEL_003', 'DEL_005', 'DEL_024_PUT')}
    instance = DeleteSuite(settings['contract'], cases, 'test-token',
                           session=session, selection=settings['random_selection'])
    request.node.api_activity = []
    instance.report_item = request.node
    return instance


















@pytest.mark.parametrize('scenario, requests', [('DEL_001', 6), ('DEL_003', 10)])
def test_success_requires_verified_case_disappearance_on_both_backends(suite, scenario, requests):
    """Delete the case and verify its disappearance from both backends."""
    from urllib.parse import urlsplit
    deleted = set()

    def request(method, url, **kwargs):
        case_id = int(urlsplit(url).path.split('/case/')[1].split('/')[0])
        response = Mock(status_code=200)
        if method == 'DELETE':
            deleted.add(case_id)
            body = {'response': {'error': 0}, 'content': []}
        elif case_id in deleted:
            body = {'response': {'error': 1}, 'content': []}
        else:
            body = {'response': {'error': 0}, 'content': [
                {'case_status': 'unassigned', 'status': 'Active'}]}
        response.json.return_value = body
        return response

    suite.session.request.side_effect = request
    suite.run(scenario)
    assert len(deleted) == 2
    assert suite.session.request.call_count == requests
    activity = suite.report_item.api_activity
    assert len(activity) == requests
    assert all(call['url'].startswith(('uat.docpanel.com/', 'analytics-uat.docpanel.com/'))
               for call in activity)
    assert all(call['http_status'] == 200 and call['response_body'] for call in activity)
    assert all(call['inputs']['headers']['Authorization'] == '[REDACTED]'
               for call in activity)


def test_success_message_without_deletion_fails_read_back(suite):
    suite.session.request.return_value = Mock(status_code=200)
    suite.session.request.return_value.json.return_value = {
        'response': {'error': 0},
        'content': [{'case_status': 'unassigned', 'status': 'Active'}],
    }
    with pytest.raises(AssertionError, match='Business field missing'):
        suite.run('DEL_001')


def test_failed_precondition_checks_both_cases_without_deleting(suite):
    suite.session.request.return_value = Mock(status_code=200)
    suite.session.request.return_value.json.return_value = {
        'response': {'error': 1, 'message': 'case not found'}, 'content': [],
    }
    with pytest.raises(AssertionError, match='Delete requests were not sent') as failure:
        suite.run('DEL_001')
    assert 'php precondition:' in str(failure.value)
    assert 'csharp precondition:' in str(failure.value)
    assert len(suite.report_item.api_activity) == 2
    assert all(call.args[0] == 'GET' for call in suite.session.request.call_args_list)


def test_invalid_identifier_success_is_a_failure(suite):
    suite.session.request.return_value = Mock(status_code=200)
    suite.session.request.return_value.json.return_value = {
        'response': {'error': 0},
        'content': [{'case_status': 'unassigned', 'status': 'Active'}],
    }
    with pytest.raises(AssertionError, match='Business field error'):
        suite.run('DEL_005')


def test_stale_worklist_entry_fails_post_delete_observation(suite):
    suite.session.get.return_value.status_code = 200
    suite.session.get.return_value.headers = {'Content-Type': 'application/json'}
    suite.session.get.return_value.json.return_value = {
        'response': {'error': 0},
        'content': [{'case_id': 101}],
    }
    with pytest.raises(AssertionError, match='Deleted cases remain'):
        suite.verify_deleted_from_worklist({
            'php': {'case_id': 101},
            'csharp': {'case_id': 102},
        })


def test_duplicate_detail_rows_do_not_qualify_as_multiple_studies():
    predicate = {'path': 'content', 'operator': 'distinct_gte', 'field': 'study_id', 'value': 2}
    assert not DeleteSuite.matches({'content': [{'study_id': 10}, {'study_id': 10}]}, predicate)
    assert DeleteSuite.matches({'content': [{'study_id': 10}, {'study_id': 11}]}, predicate)


def test_supported_php_put_and_rejected_csharp_put_preserve_case(suite):
    def request(method, url, **kwargs):
        response = Mock(status_code=200)
        response.json.return_value = {'response': {'error': 0}, 'content': [
            {'case_status': 'unassigned', 'status': 'Active'}]}
        if method == 'PUT' and 'analytics-uat' in url:
            response.status_code = 405
            response.json.side_effect = AssertionError('Empty rejection body must not be decoded')
        return response

    suite.session.request.side_effect = request
    suite.run('DEL_024', 'PUT')










def test_missing_id_sends_only_identifier_free_deletes(suite):
    suite.session.request.return_value = Mock(status_code=404)
    suite.run('DEL_004')
    suite.session.get.assert_not_called()
    assert suite.session.request.call_count == 2
    for call, backend in zip(suite.session.request.call_args_list, ('php', 'csharp')):
        assert call.args == ('DELETE', suite.url(
            backend, suite.contract['apis'][backend]['missing_id_path'], {}))
    assert suite.last_selection is None
    assert not suite.used


def test_missing_id_still_fails_when_api_reports_success(suite):
    suite.session.request.return_value = Mock(status_code=200)
    suite.session.request.return_value.json.return_value = {'response': {'error': 0}}
    with pytest.raises(AssertionError, match='Business field error'):
        suite.run('DEL_004')
    suite.session.get.assert_not_called()
    assert suite.session.request.call_count == 2


@pytest.mark.parametrize('backend, expected_url', [
    ('php', 'https://uat.docpanel.com/r4r-marketplace-api/public/index.php/api/v1/case/20251523'),
    ('csharp', 'https://analytics-uat.docpanel.com/docpanel-platformworkspace-api/api/v2/case/20251523/unassigned'),
])
def test_delete_uses_configured_endpoint(suite, backend, expected_url):
    api = suite.contract['apis'][backend]
    suite.send(backend, api['delete_path'], {'case_id': 20251523, 'type': 'unassigned'}, method='DELETE')
    suite.session.request.assert_called_once_with(
        'DELETE', expected_url,
        headers={'Accept': 'application/json', 'Authorization': 'Bearer test-token'},
        timeout=suite.timeout, allow_redirects=False,
    )


def test_environment_cannot_override_configured_host(suite, monkeypatch):
    monkeypatch.setenv('UAT_BASE_URL', 'https://example.test/')
    path = suite.contract['apis']['php']['delete_path']
    assert suite.url('php', path, {'case_id': 123}) == (
        'https://uat.docpanel.com/r4r-marketplace-api/public/index.php/api/v1/case/123'
    )


def test_invalid_auth_uses_token_from_config(suite, monkeypatch):
    suite.contract['authentication']['invalid_token'] = 'configured-invalid-token'
    monkeypatch.setenv('UAT_API_TOKEN', 'unused-old-value')
    api = suite.contract['apis']['php']
    suite.send('php', api['delete_path'], {'case_id': 123}, method='DELETE', auth='invalid')
    assert suite.session.request.call_args.kwargs['headers']['Authorization'] == 'Bearer configured-invalid-token'


if __name__ == '__main__':
    main()


def test_configured_cases_are_required(suite):
    suite.cases.clear()
    with pytest.raises(AssertionError, match='configure disposable PHP and C# case IDs'):
        suite.validate('DEL_001', 'DELETE')
    suite.session.request.assert_not_called()


def test_case_ids_cannot_be_shared_between_backends(suite):
    suite.validate('DEL_001', 'DELETE')
    suite.cases['DEL_003'][0] = {
        'disposable': True,
        'php': {'case_id': 101},
        'csharp': {'case_id': 102, 'type': 'unassigned'},
    }
    with pytest.raises(AssertionError, match='reused'):
        suite.validate('DEL_003', 'DELETE')
    suite.session.request.assert_not_called()


def test_backend_token_can_be_read_from_environment(suite, monkeypatch):
    monkeypatch.setenv('DELETE_TEST_BACKEND_TOKEN', 'backend-token')
    suite.contract['apis']['csharp']['token_env'] = 'DELETE_TEST_BACKEND_TOKEN'
    suite.send('csharp', suite.contract['apis']['csharp']['delete_path'],
               {'case_id': 102, 'type': 'Unassigned'}, method='DELETE')
    assert suite.session.request.call_args.kwargs['headers']['Authorization'] == 'Bearer backend-token'


def test_worklist_fetches_all_pages_with_configured_endpoint(suite):
    suite.worklists = copy.deepcopy(DELETE_CASE_WORKLISTS)
    def page(method, url, **kwargs):
        offset = kwargs['params']['offset']
        rows = {0: [{'case_id': 101}], 1: [{'case_id': 102}], 2: []}[offset]
        response = Mock(status_code=200)
        response.json.return_value = {'content': rows, 'response': {'error': 0}}
        return response
    suite.session.request.side_effect = page
    assert suite.worklist_ids('unassigned_csharp') == {'101', '102'}
    assert suite.session.request.call_count == 3
    first = suite.session.request.call_args_list[0]
    assert first.args == ('GET', DELETE_CASE_WORKLISTS['unassigned_csharp']['url'])
    assert first.kwargs['headers']['Authorization'] == 'Bearer test-token'


def test_worklist_repeated_page_cannot_prove_absence(suite):
    suite.worklists = copy.deepcopy(DELETE_CASE_WORKLISTS)
    suite.session.request.return_value = Mock(status_code=200)
    suite.session.request.return_value.json.return_value = {
        'content': [{'case_id': 101}], 'response': {'error': 0},
    }
    with pytest.raises(AssertionError, match='pagination repeated'):
        suite.worklist_ids('unassigned_csharp')


def test_configured_cases_do_not_trigger_worklist_requests(suite):
    suite.worklist_scenarios = {'DEL_001': ('unassigned_php', 'unassigned_csharp')}
    suite.worklist_ids = Mock(return_value={'101', '102'})
    deleted = set()
    def request(method, url, **kwargs):
        case_id = int(urlsplit(url).path.split('/case/')[1].split('/')[0])
        response = Mock(status_code=200)
        if method == 'DELETE':
            deleted.add(case_id)
            response.json.return_value = {'response': {'error': 0}, 'content': []}
        elif case_id in deleted:
            response.json.return_value = {'response': {'error': 1}, 'content': []}
        else:
            response.json.return_value = {'response': {'error': 0}, 'content': [
                {'case_status': 'unassigned', 'status': 'Active'}]}
        return response
    suite.session.request.side_effect = request
    suite.run('DEL_001')
    suite.worklist_ids.assert_not_called()


@pytest.mark.parametrize('backend', ['php', 'csharp'])
def test_worklist_uses_configured_backend_token(suite, monkeypatch, backend):
    suite.worklists = copy.deepcopy(DELETE_CASE_WORKLISTS)
    monkeypatch.setenv('DELETE_TEST_WORKLIST_TOKEN', f'{backend}-token')
    suite.contract['apis'][backend]['token_env'] = 'DELETE_TEST_WORKLIST_TOKEN'
    suite.session.request.return_value = Mock(status_code=200)
    suite.session.request.return_value.json.return_value = {
        'content': [], 'response': {'error': 0},
    }
    name = f'unassigned_{backend}'
    assert suite.worklist_ids(name) == set()
    call = suite.session.request.call_args
    assert call.args == ('GET', DELETE_CASE_WORKLISTS[name]['url'])
    assert call.kwargs['headers']['Authorization'] == f'Bearer {backend}-token'


def test_report_capture_includes_response_and_redacts_auth(suite, monkeypatch):
    from types import SimpleNamespace

    secret = 'report-test-secret'
    monkeypatch.setenv('UAT_API_TOKEN', secret)
    prepared = requests.Request(
        'GET',
        'https://uat.docpanel.com/api/cases',
        params={'token': secret, 'offset': 0},
        headers={'Authorization': f'Bearer {secret}'},
    ).prepare()
    response = requests.Response()
    response.status_code = 200
    response.url = prepared.url
    response.request = prepared
    response.headers['Content-Type'] = 'application/json'
    response._content = json.dumps({
        'response': {'error': 0, 'message': f'ok {secret}', 'token': secret},
        'content': [{'case_id': 101}],
    }).encode()
    suite.report_item = SimpleNamespace()

    suite.record_api_activity('php', response, {'case_id': 101})

    record = suite.report_item._api_responses[0]
    assert record['url'] == 'https://uat.docpanel.com/api/cases'
    assert record['status'] == 200
    assert record['backend'] == 'php'
    assert suite.report_item.api_activity[0]['inputs']['Case_id'] == 101
    assert record['inputs']['test_context'] == {'case_id': 101}
    assert 'report-test-secret' not in json.dumps(record)
    assert '[REDACTED]' in record['body']


def test_ready_to_assign_validation_excludes_worklist_probes(suite):
    suite.cases['DEL_002'] = copy.deepcopy(suite.cases['DEL_001'])
    spec, _ = suite.validate('DEL_002', 'DELETE')
    for backend in BACKENDS:
        assert 'worklist' not in spec[backend]['before']
        assert 'worklist' not in spec[backend]['after']
        assert 'case' in spec[backend]['before']
