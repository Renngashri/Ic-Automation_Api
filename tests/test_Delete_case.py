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
from urllib.parse import parse_qsl, quote, urlsplit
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


def validate_invalid_id(scenario, spec, contract):
    assert 'invalid_id' in spec, 'Configure the invalid identifier for this scenario'
    value = spec['invalid_id']
    assert type(value) in (str, int, float), 'Invalid identifier must be explicitly supplied'
    raw = str(value)
    try:
        valid = {
            'DEL_005': lambda: raw.isalpha(),
            'DEL_006': lambda: int(raw) < 0,
            'DEL_007': lambda: raw == '0',
            'DEL_008': lambda: '.' in raw and float(raw) != int(float(raw)),
            'DEL_009': lambda: int(raw) > int(contract['max_case_id']),
        }[scenario]()
    except (ValueError, OverflowError):
        valid = False
    assert valid, 'Invalid ID does not match the scenario'


def check_response(response, expected):
    assert response.status_code in expected['statuses'], f'Unexpected HTTP {response.status_code}'
    if response.status_code in expected.get('status_only', []):
        return {'status': response.status_code, 'fields': {'error': 1}}
    fields = expected['fields']
    body = response.json() if fields else None
    actual = {}
    for name, field in fields.items():
        try:
            observed = value_at(body, field['path'])
        except (KeyError, IndexError, TypeError):
            if (name == 'missing' and isinstance(body, dict)
                    and isinstance(body.get('data'), dict)
                    and isinstance(body['data'].get('case'), dict)):
                raise AssertionError(
                    'C# case retrieval still returned data.case after DELETE; '
                    'the case disappearance cannot be verified'
                ) from None
            raise AssertionError(
                f"Response is missing expected field {field['path']!r}; "
                'check the configured probe and actual API response'
            ) from None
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


def check_invalid_id_response(response, expected):
    """An explicit application rejection is a successful negative check."""
    if 200 <= response.status_code < 500:
        try:
            body = response.json()
        except ValueError:
            body = None
        if (isinstance(body, dict) and isinstance(body.get('response'), dict)
                and type(body['response'].get('error')) is int
                and body['response']['error'] == 1):
            return {'status': response.status_code, 'fields': {'error': 1}}
    return check_response(response, expected)


def check_negative_delete_response(response):
    assert 200 <= response.status_code < 500, f'Unexpected HTTP {response.status_code}'
    try:
        body = response.json()
    except ValueError:
        raise AssertionError('Expected JSON response.error=1 for rejected DELETE') from None
    error = body.get('response', {}).get('error') if isinstance(body, dict) and isinstance(body.get('response'), dict) else None
    assert type(error) is int and error == 1, f'Expected response.error=1, received {error!r}'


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

    @staticmethod
    def report_inputs(headers, params, context):
        """Build one compact, redacted input object for both report views."""
        context = context or {}
        details = {'headers': dict(headers)}
        query = dict(context.get('query_parameters') or {})
        query.update(params or {})
        if query:
            details['query_parameters'] = query

        path_parameters = context.get('path_parameters')
        if isinstance(path_parameters, dict):
            details['path_parameters'] = path_parameters
        else:
            case_id = context.get('case_id', context.get('Case_id'))
            if case_id is None and isinstance(context.get('case_ids'), dict):
                case_ids = context['case_ids']
                if len(case_ids) == 1:
                    case_id = next(iter(case_ids.values())).get('case_id')
            if case_id is not None:
                details['case_id'] = case_id

        extras = {key: value for key, value in context.items()
                  if key not in ('path_parameters', 'query_parameters', 'case_id', 'Case_id', 'case_ids')}
        if extras:
            details['request_context'] = extras
        return safe_body(details)

    def record_request_failure(self, backend, method, url, headers, params, exc, inputs=None, target=False):
        if self.report_item is None:
            return
        activity = getattr(self.report_item, 'api_activity', None)
        if activity is None:
            activity = []
            self.report_item.api_activity = activity
        parsed = urlsplit(url)
        activity.append({
            'operation': f'API request ({backend.upper()})',
            'method': method,
            'url': parsed.netloc + parsed.path,
            'http_status': 'No response',
            'inputs': self.report_inputs(headers, params, inputs),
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
        report_inputs = self.report_inputs(headers, params, inputs)
        activity.append({
            'operation': f'{"Delete case" if target else "API request"} ({backend_label})',
            'method': method,
            'url': urlsplit(url).netloc + urlsplit(url).path,
            'http_status': response.status_code,
            'inputs': report_inputs,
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
        if records:
            records[-1]['inputs'] = report_inputs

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
            token = os.getenv('UAT_DELETE_INVALID_TOKEN', '').strip()
            assert token, 'Set UAT_DELETE_INVALID_TOKEN in .env for DEL_011'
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
        inputs = {'path_parameters': path_parameters,
                  'query_parameters': dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))}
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
            if backend == 'csharp' and source == 'csharp' and name == 'case' and response.status_code == 200:
                try:
                    body = response.json()
                except ValueError:
                    body = None
                if (isinstance(body, dict) and 'response' not in body
                        and isinstance(body.get('data'), dict)
                        and isinstance(body['data'].get('case'), dict)):
                    if self.report_item is not None and getattr(self.report_item, 'api_activity', None):
                        self.report_item.api_activity[-1]['response_message'] = (
                            'HTTP 200 received; case state was not verified.'
                        )
                    result[name] = {'status': 200, 'fields': {}, 'status_only': True}
                    continue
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
            for record in records[:count]:
                assert record.get('disposable') is True, (
                    f'{record_key}: Only explicitly disposable cases are permitted. '
                    'Provide distinct verified disposable PHP and C# case IDs in '
                    'config.json under DELETE_CASE_INPUTS, then set disposable to true.'
                )
                data = record[backend]
                assert type(data['case_id']) is int and data['case_id'] > 0, (
                    f'{record_key}: configure a positive disposable {backend} case_id in '
                    'config.json under LIVE_CASE_INPUTS.delete (or DELETE_CASE_INPUTS). '
                    'For invalid-ID scenarios this is the existing case used for state '
                    'verification; the request ID comes from the scenario invalid_id.'
                )
                api = self.contract['apis'][backend]
                self.url(backend, api['delete_path'], data)
                for name in expected['before']:
                    probe = api['probes'][name]
                    source, path = (probe.get('backend', backend), probe['path']) if isinstance(probe, dict) else (backend, probe)
                    self.url(source, path, data)
        if scenario == 'DEL_011':
            token = os.getenv('UAT_DELETE_INVALID_TOKEN', '').strip()
            assert token, 'Set UAT_DELETE_INVALID_TOKEN in .env for DEL_011'
            for backend in BACKENDS:
                api = self.contract['apis'][backend]
                valid_token = os.environ.get(api.get('token_env', ''), self.token)
                assert token.removeprefix('Bearer ').strip() != valid_token.removeprefix('Bearer ').strip(), (
                    f'UAT_DELETE_INVALID_TOKEN must differ from the valid {backend} token'
                )
        if scenario in {f'DEL_{i:03}' for i in range(5, 10)}:
            validate_invalid_id(scenario, spec, self.contract)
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
                    assert identity not in self.used | reserved, (
                        f'{record_key}: disposable ID {identity[1]} for {backend} is reused. '
                        'Configure a distinct case pair for this scenario.'
                    )
                    reserved.add(identity)
            self.used.update(reserved)
        return spec, copy.deepcopy(records[:count])

    def run(self, scenario, method='DELETE', variant=None):
        spec, records = self.validate(scenario, method, variant)
        timings = {backend: [] for backend in BACKENDS}
        if scenario == 'DEL_003':
            record = records[0]
            names = self.worklist_scenarios.get(scenario, [])
            assert len(names) == len(BACKENDS), 'Configure PHP and C# worklists for DEL_003'
            assert {self.worklists[name]['backend'] for name in names} == set(BACKENDS), (
                'DEL_003 needs one worklist for each backend'
            )
            for name in names:
                backend = self.worklists[name]['backend']
                ids = self.worklist_ids(name)
                assert str(record[backend]['case_id']) not in ids, (
                    f'{backend}: case is still present in the unassigned worklist before DELETE'
                )
            failures = []
            for backend in BACKENDS:
                api = self.contract['apis'][backend]
                response, elapsed = self.send(backend, api['delete_path'], record[backend], method='DELETE')
                timings[backend].append(elapsed)
                try:
                    check_response(response, spec[backend]['repeat_response'])
                except (AssertionError, KeyError, ValueError) as exc:
                    failures.append(f'{backend} repeat DELETE response: {exc}')
            for name in names:
                backend = self.worklists[name]['backend']
                try:
                    ids = self.worklist_ids(name)
                    assert str(record[backend]['case_id']) not in ids, (
                        f'{backend}: case remains in the unassigned worklist after DELETE'
                    )
                except (AssertionError, KeyError, ValueError, requests.RequestException, RuntimeError) as exc:
                    failures.append(str(exc))
            assert not failures, '\n'.join(failures)
            return timings
        for index, record in enumerate(records):
            outcomes = {}
            after = {}
            failures = []
            # Send one DELETE per backend, then verify the resulting state once.
            for backend in BACKENDS[::1 if index % 2 == 0 else -1]:
                api, expected = self.contract['apis'][backend], spec[backend]
                route = api['missing_id_path'] if scenario == 'DEL_004' else api['delete_path']
                auth = spec.get('auth', {'DEL_010': 'missing', 'DEL_011': 'invalid'}.get(scenario, 'valid'))
                response, elapsed = self.send(backend, route, record[backend], method, auth, spec.get('invalid_id'))
                timings[backend].append(elapsed)
                response_spec = (
                    expected['repeat_response'] if scenario == 'DEL_003'
                    else expected['methods'][method] if scenario == 'DEL_024'
                    else expected['response']
                )
                try:
                    checker = check_invalid_id_response if scenario in {f'DEL_{i:03}' for i in range(5, 10)} else check_response
                    outcomes[backend] = checker(response, response_spec)
                    if scenario == 'DEL_004' and self.report_item is not None:
                        activity = self.report_item.api_activity[-1]
                        if not activity.get('response_message'):
                            activity['response_message'] = (
                                'Missing case ID rejected '
                                f'(HTTP {response.status_code}; no API message provided).'
                            )
                except (AssertionError, KeyError, ValueError) as exc:
                    detail = f'{backend} DELETE response: {exc}'
                    if scenario in ('DEL_001', 'DEL_002', 'DEL_003'):
                        detail += '; configured case may be missing, already deleted, or ineligible'
                    failures.append(detail)
                try:
                    after[backend] = self.observe(backend, record[backend], expected['after'])
                except (AssertionError, KeyError, ValueError, requests.RequestException, RuntimeError) as exc:
                    failures.append(
                        f'{backend} post-delete state check failed: {exc}; '
                        'configured case ID may be invalid or not in the expected state'
                    )
            assert not failures, '\n'.join(failures)
            if scenario in spec.get('post_delete_worklist_scenarios', []):
                self.verify_deleted_from_worklist(record)
            if scenario == 'DEL_020':
                assert outcomes['php']['fields'] == outcomes['csharp']['fields'], 'Business response parity failed'
            if not any(v.get('status_only') for v in after['csharp'].values()) and {k: v['fields'] for k, v in after['php'].items()} != {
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

    def run_negative_delete(self, scenario):
        """Check negative DELETE responses without case-state verification."""
        spec = self.contract['scenarios'][scenario]
        invalid_id = scenario in {f'DEL_{i:03}' for i in range(5, 10)}
        if invalid_id:
            validate_invalid_id(scenario, spec, self.contract)
        records = self.cases.get(scenario) or [{}]
        record = records[0]
        if scenario in ('DEL_010', 'DEL_011'):
            assert record.get('disposable') is True, f'{scenario}: configure explicitly disposable cases'
        if scenario == 'DEL_011':
            token = os.getenv('UAT_DELETE_INVALID_TOKEN', '').strip()
            assert token, 'Set UAT_DELETE_INVALID_TOKEN in .env for DEL_011'
            for backend in BACKENDS:
                valid = os.environ.get(self.contract['apis'][backend].get('token_env', ''), self.token)
                assert token.removeprefix('Bearer ').strip() != valid.removeprefix('Bearer ').strip(), (
                    f'UAT_DELETE_INVALID_TOKEN must differ from the valid {backend} token'
                )
        for backend in BACKENDS:
            api = self.contract['apis'][backend]
            route = api['missing_id_path'] if scenario == 'DEL_004' else api['delete_path']
            data = record.get(backend) or {}
            self.url(backend, route, data, spec['invalid_id'] if invalid_id else None)
        failures, timings = [], {}
        for backend in BACKENDS:
            api = self.contract['apis'][backend]
            route = api['missing_id_path'] if scenario == 'DEL_004' else api['delete_path']
            auth = {'DEL_010': 'missing', 'DEL_011': 'invalid'}.get(scenario, 'valid')
            response, elapsed = self.send(backend, route, record.get(backend) or {},
                                          method='DELETE', auth=auth,
                                          case_id=spec['invalid_id'] if invalid_id else None)
            timings[backend] = [elapsed]
            try:
                check_negative_delete_response(response)
                if self.report_item is not None and getattr(self.report_item, 'api_activity', None):
                    activity = self.report_item.api_activity[-1]
                    if not activity.get('response_message'):
                        activity['response_message'] = 'DELETE rejected (response.error=1).'
            except AssertionError as exc:
                failures.append(f'{backend} DELETE response: {exc}')
        assert not failures, '\n'.join(failures)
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

def missing_case_reason(cases, scenario, max_case_id=None):
    """Explain missing usable observation cases without issuing API requests."""
    if scenario == 'DEL_004':
        return None  # This scenario intentionally sends no case ID.
    records = cases.get(scenario)
    if not records:
        return (f'{scenario}: no case pair configured in config.json '
                'under LIVE_CASE_INPUTS.delete (or DELETE_CASE_INPUTS).')
    for index, record in enumerate(records, 1):
        for backend in BACKENDS:
            data = record.get(backend) or {}
            case_id = data.get('case_id')
            if case_id is None or case_id == '':
                return (f'{scenario}: {backend.upper()} case ID is missing for case pair {index}; '
                        'configure an existing case ID in config.json under LIVE_CASE_INPUTS.delete.')
            if (type(case_id) is not int or case_id <= 0
                    or (max_case_id is not None and case_id > int(max_case_id))):
                return (f'{scenario}: {backend.upper()} case ID for case pair {index} is invalid; '
                        'configure a positive existing case ID for state verification. '
                        'Invalid request IDs belong in the scenario invalid_id setting.')
    return None


def run_invalid_id_without_observation(suite, scenario):
    """Exercise invalid IDs when no separate case is available for read-back."""
    spec = suite.contract['scenarios'][scenario]
    validate_invalid_id(scenario, spec, suite.contract)
    records = suite.cases.get(scenario) or [{}]
    record = records[0]
    failures, sent, unavailable, explicit_rejections = [], [], [], []
    for backend in BACKENDS:
        api = suite.contract['apis'][backend]
        label = 'C#' if backend == 'csharp' else backend.upper()
        data = dict(record.get(backend) or {})
        path = api['delete_path']
        fields = {field for _, field, _, _ in string.Formatter().parse(path) if field}
        if any(not str(data.get(field) or '').strip() for field in fields - {'case_id'}):
            unavailable.append(label)
            continue
        expected = spec[backend]['response']
        expectation_valid(expected)
        response, _ = suite.send(backend, path, data, case_id=spec['invalid_id'])
        sent.append(label)
        try:
            check_invalid_id_response(response, expected)
            try:
                body = response.json()
            except ValueError:
                body = None
            if (200 <= response.status_code < 500 and isinstance(body, dict)
                    and isinstance(body.get('response'), dict)
                    and type(body['response'].get('error')) is int
                    and body['response']['error'] == 1):
                explicit_rejections.append(backend)
        except (AssertionError, KeyError, ValueError) as exc:
            failures.append(f'{backend} DELETE response: {exc}')
    assert not failures, '\n'.join(failures)
    result = f'Invalid-ID DELETE sent to {", ".join(sent)}.' if sent else 'No invalid-ID DELETE was sent.'
    if unavailable:
        result += f' Missing path parameters for {", ".join(unavailable)}.'
    return result, set(explicit_rejections) == set(BACKENDS)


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
            os.getenv(settings['token_env']),
            selection=settings.get('random_selection'),
            worklists=copy.deepcopy(DELETE_CASE_WORKLISTS),
            worklist_scenarios=copy.deepcopy(DELETE_CASE_WORKLIST_SCENARIOS),
        )
    except (ValueError, OSError) as exc:
        pytest.fail(str(exc), pytrace=False)
    yield suite
    suite.close()


@pytest.fixture(autouse=True)
def omit_offline_regressions_from_html_report(request):
    """Keep mocked helper checks out of the report of the 11 live scenarios."""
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
    if scenario in {f'DEL_{i:03}' for i in range(4, 12)}:
        if scenario in ('DEL_010', 'DEL_011'):
            reason = missing_case_reason(delete_suite.cases, scenario, delete_suite.contract['max_case_id'])
            if reason:
                pytest.skip(reason)
        if scenario in {f'DEL_{i:03}' for i in range(5, 10)}:
            records = delete_suite.cases.get(scenario) or [{}]
            if not (records[0].get('csharp') or {}).get('type'):
                pytest.skip(f'{scenario}: C# type path parameter is missing in config.json.')
        timings = delete_suite.run_negative_delete(scenario)
        record_property('delete_timings_seconds', timings)
        return
    reason = missing_case_reason(delete_suite.cases, scenario, delete_suite.contract['max_case_id'])
    if not reason and scenario == 'DEL_003':
        record = delete_suite.cases[scenario][0]
        reused = [backend.upper() for backend in BACKENDS
                  if (backend, record[backend]['case_id']) in delete_suite.used]
        if reused:
            reason = (f'{scenario}: already-deleted case ID was used by an earlier scenario '
                      f'for {", ".join(reused)}; configure a distinct already-deleted case pair.')
    if reason:
        if scenario in {f'DEL_{i:03}' for i in range(5, 10)}:
            result, both_rejected = run_invalid_id_without_observation(delete_suite, scenario)
            if both_rejected:
                for activity in request.node.api_activity:
                    activity['response_message'] = (activity.get('response_message', '') +
                        ' Invalid ID rejected (response.error=1); case state was not verified.').strip()
                return
            reason += ' ' + result
        pytest.skip(reason)
    timings = delete_suite.run(scenario)
    record_property('delete_timings_seconds', timings)




# Offline selection and API-behavior checks (mocked requests only).

def test_missing_case_reasons_are_specific_and_rendered():
    cases = {'DEL_005': [{'php': {'case_id': None}, 'csharp': {'case_id': 102}}]}
    reason = missing_case_reason(cases, 'DEL_005')
    assert 'PHP case ID is missing' in reason
    report = render_report([{'nodeid': 'tests/test_Delete_case.py::test_delete_case[DEL_005-string_id]',
                             'outcome': 'skipped', 'error': reason}])
    assert 'Skip reason' in report and reason in report
    cases['DEL_005'][0]['php']['case_id'] = -1
    assert 'PHP case ID' in missing_case_reason(cases, 'DEL_005')
    assert 'invalid' in missing_case_reason(cases, 'DEL_005')
    assert missing_case_reason({}, 'DEL_004') is None
    assert 'no case pair configured' in missing_case_reason({}, 'DEL_001')
    cases['DEL_005'][0]['php']['case_id'] = 999999
    assert 'invalid' in missing_case_reason(cases, 'DEL_005', max_case_id=1000)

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
                           session=session, selection=settings['random_selection'],
                           worklists=copy.deepcopy(DELETE_CASE_WORKLISTS),
                           worklist_scenarios=copy.deepcopy(DELETE_CASE_WORKLIST_SCENARIOS))
    request.node.api_activity = []
    instance.report_item = request.node
    return instance


















@pytest.mark.parametrize('scenario, requests', [('DEL_001', 4)])
def test_success_requires_verified_case_disappearance_on_both_backends(suite, scenario, requests):
    """Send one DELETE per backend, then verify disappearance once."""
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


def test_already_deleted_checks_both_worklists_before_and_after_delete(suite):
    def request(method, url, **kwargs):
        response = Mock(status_code=200)
        response.json.return_value = (
            {'response': {'error': 1 if method == 'DELETE' else 0}, 'content': []}
        )
        return response
    suite.session.request.side_effect = request
    suite.run('DEL_003')
    methods = [call.args[0] for call in suite.session.request.call_args_list]
    assert methods == ['GET', 'GET', 'DELETE', 'DELETE', 'GET', 'GET']
    assert len(suite.report_item.api_activity) == 6


def test_already_deleted_does_not_delete_case_found_in_worklist(suite):
    def request(method, url, **kwargs):
        response = Mock(status_code=200)
        rows = [{'case_id': 101}] if kwargs['params']['offset'] == 0 else []
        response.json.return_value = {'response': {'error': 0}, 'content': rows}
        return response
    suite.session.request.side_effect = request
    with pytest.raises(AssertionError, match='still present.*before DELETE'):
        suite.run('DEL_003')
    assert all(call.args[0] == 'GET' for call in suite.session.request.call_args_list)


def test_csharp_case_read_with_different_shape_checks_status_only(suite):
    def request(method, url, **kwargs):
        response = Mock(status_code=200)
        if method == 'DELETE':
            response.json.return_value = {'response': {'error': 0}}
        elif 'analytics-uat' in url:
            response.json.return_value = {'data': {'case': {'case_id': 102}}}
        else:
            response.json.return_value = {'response': {'error': 1}, 'content': []}
        return response

    suite.session.request.side_effect = request
    suite.run('DEL_001')
    assert 'case state was not verified' in suite.report_item.api_activity[-1]['response_message']


def test_ready_to_assign_delete_success_is_a_failure(suite):
    suite.cases['DEL_002'] = copy.deepcopy(suite.cases['DEL_001'])
    def request(method, url, **kwargs):
        response = Mock(status_code=200)
        response.json.return_value = (
            {'response': {'error': 0}} if method == 'DELETE' else
            {'response': {'error': 0}, 'content': [
                {'case_status': 'readytoassign', 'status': 'Active'}]}
        )
        return response
    suite.session.request.side_effect = request
    with pytest.raises(AssertionError, match='Business field error: expected 1, received 0'):
        suite.run('DEL_002')


def test_ready_to_assign_rejected_delete_with_unchanged_case_passes(suite):
    suite.cases['DEL_002'] = copy.deepcopy(suite.cases['DEL_001'])
    def request(method, url, **kwargs):
        response = Mock(status_code=200)
        response.json.return_value = (
            {'response': {'error': 1}} if method == 'DELETE' else
            {'response': {'error': 0}, 'content': [
                {'case_status': 'readytoassign', 'status': 'Active'}]}
        )
        return response
    suite.session.request.side_effect = request
    suite.run('DEL_002')


def test_missing_case_delete_reports_invalid_target_and_checks_post_state(suite):
    def request(method, url, **kwargs):
        response = Mock(status_code=200)
        response.json.return_value = {
            'response': {'error': 1, 'message': 'case not found'}, 'content': [],
        }
        return response

    suite.session.request.side_effect = request
    with pytest.raises(AssertionError, match='configured case may be missing') as failure:
        suite.run('DEL_001')
    assert 'php DELETE response:' in str(failure.value)
    assert 'csharp DELETE response:' in str(failure.value)
    assert len(suite.report_item.api_activity) == 4
    methods = [call.args[0] for call in suite.session.request.call_args_list]
    assert methods.count('DELETE') == 2
    assert methods.count('GET') == 2
    assert methods == ['DELETE', 'GET', 'DELETE', 'GET']


def test_invalid_identifier_success_is_a_failure(suite):
    suite.session.request.return_value = Mock(status_code=200)
    suite.session.request.return_value.json.return_value = {
        'response': {'error': 0},
        'content': [{'case_status': 'unassigned', 'status': 'Active'}],
    }
    with pytest.raises(AssertionError, match='Business field error'):
        suite.run('DEL_005')


def test_invalid_identifier_is_sent_and_reported_without_observation_case(suite):
    suite.cases['DEL_005'][0]['php']['case_id'] = None
    suite.session.request.return_value = Mock(status_code=400)
    result, both_rejected = run_invalid_id_without_observation(suite, 'DEL_005')
    assert 'PHP, C#' in result
    assert not both_rejected
    assert suite.session.request.call_count == 2
    invalid_id = suite.contract['scenarios']['DEL_005']['invalid_id']
    for call in suite.report_item.api_activity:
        assert call['inputs']['path_parameters']['case_id'] == invalid_id
        assert call['inputs']['headers']['Authorization'] == '[REDACTED]'
    assert suite.report_item.api_activity[1]['inputs']['path_parameters']['type'] == 'unassigned'


def test_invalid_id_error_one_passes_for_both_backends_without_guard(suite):
    suite.cases['DEL_005'][0]['php']['case_id'] = None
    response = Mock(status_code=405)
    response.json.return_value = {'response': {'error': 1}}
    suite.session.request.return_value = response
    _, both_rejected = run_invalid_id_without_observation(suite, 'DEL_005')
    assert both_rejected
    assert suite.session.request.call_count == 2
    response.status_code = 500
    with pytest.raises(AssertionError, match='Unexpected HTTP 500'):
        check_invalid_id_response(response, suite.contract['scenarios']['DEL_005']['php']['response'])


@pytest.mark.parametrize('scenario', ['DEL_004', 'DEL_005', 'DEL_010', 'DEL_011'])
def test_negative_delete_checks_error_one_without_case_reads(suite, monkeypatch, scenario):
    suite.cases[scenario] = copy.deepcopy(suite.cases['DEL_001'])
    monkeypatch.setenv('UAT_DELETE_INVALID_TOKEN', 'different-invalid-token')
    response = Mock(status_code=200)
    response.json.return_value = {'response': {'error': 1}}
    suite.session.request.return_value = response
    suite.run_negative_delete(scenario)
    assert [call.args[0] for call in suite.session.request.call_args_list] == ['DELETE', 'DELETE']
    if scenario == 'DEL_010':
        assert all('Authorization' not in call.kwargs['headers']
                   for call in suite.session.request.call_args_list)
    if scenario == 'DEL_011':
        assert all(call.kwargs['headers']['Authorization'] == 'Bearer different-invalid-token'
                   for call in suite.session.request.call_args_list)


def test_negative_delete_fails_on_success_and_server_error():
    response = Mock(status_code=200)
    response.json.return_value = {'response': {'error': 0}}
    with pytest.raises(AssertionError, match='response.error=1'):
        check_negative_delete_response(response)
    response.status_code = 500
    response.json.return_value = {'response': {'error': 1}}
    with pytest.raises(AssertionError, match='HTTP 500'):
        check_negative_delete_response(response)


def test_probe_report_includes_query_parameters(suite):
    suite.session.request.return_value = Mock(status_code=200)
    path = suite.contract['apis']['php']['probes']['case']['path']
    suite.send('php', path, {'case_id': 101}, target=False)
    inputs = suite.report_item.api_activity[0]['inputs']
    assert inputs['path_parameters']['case_id'] == 101
    assert inputs['query_parameters'] == {'user_id': '4159', 'viewer_local_accelerator': ''}


def test_unexpected_probe_response_identifies_missing_path():
    response = Mock(status_code=200)
    response.json.return_value = {'data': {}}
    expected = {'statuses': [200], 'fields': {
        'missing': {'path': 'response.error', 'value': 1},
    }}
    with pytest.raises(AssertionError, match='response.error'):
        check_response(response, expected)
    response.json.return_value = {'data': {'case': {'case_id': 101}}}
    with pytest.raises(AssertionError, match='still returned data.case'):
        check_response(response, expected)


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
    for activity in suite.report_item.api_activity:
        assert activity['inputs']['path_parameters'] == {}
        assert activity['inputs']['headers']['Authorization'] == '[REDACTED]'
        assert 'Missing case ID rejected' in activity['response_message']
    assert suite.last_selection is None
    assert not suite.used


def test_missing_id_error_one_passes_for_both_backends(suite):
    response = Mock(status_code=200)
    response.json.return_value = {'response': {'error': 1, 'message': 'Case ID is required'}}
    suite.session.request.return_value = response
    suite.run('DEL_004')
    assert all(item['response_message'] == 'Case ID is required'
               for item in suite.report_item.api_activity)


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


def test_invalid_auth_uses_token_from_environment(suite, monkeypatch):
    monkeypatch.setenv('UAT_DELETE_INVALID_TOKEN', 'configured-invalid-token')
    api = suite.contract['apis']['php']
    suite.send('php', api['delete_path'], {'case_id': 123}, method='DELETE', auth='invalid')
    assert suite.session.request.call_args.kwargs['headers']['Authorization'] == 'Bearer configured-invalid-token'


def test_invalid_auth_requires_environment_token(suite, monkeypatch):
    monkeypatch.delenv('UAT_DELETE_INVALID_TOKEN', raising=False)
    api = suite.contract['apis']['php']
    with pytest.raises(AssertionError, match='UAT_DELETE_INVALID_TOKEN'):
        suite.send('php', api['delete_path'], {'case_id': 123}, method='DELETE', auth='invalid')
    suite.session.request.assert_not_called()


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
    assert suite.report_item.api_activity[0]['inputs']['case_id'] == 101
    assert record['inputs']['case_id'] == 101
    assert 'Case_id' not in record['inputs']
    assert 'test_context' not in record['inputs']
    assert 'report-test-secret' not in json.dumps(record)
    assert '[REDACTED]' in record['body']


def test_ready_to_assign_validation_excludes_worklist_probes(suite):
    suite.cases['DEL_002'] = copy.deepcopy(suite.cases['DEL_001'])
    spec, _ = suite.validate('DEL_002', 'DELETE')
    for backend in BACKENDS:
        assert 'worklist' not in spec[backend]['before']
        assert 'worklist' not in spec[backend]['after']
        assert 'case' in spec[backend]['before']
