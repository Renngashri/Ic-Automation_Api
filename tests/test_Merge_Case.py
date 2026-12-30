"""Configured C# merge tests. Live runs modify disposable UAT cases."""
import json
import os
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

import pytest
import requests
from dotenv import load_dotenv

# Configured C# merge scenarios.
ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / '.env')
with (ROOT / 'config.json').open(encoding='utf-8') as stream:
    CONFIG = json.load(stream)
SETTINGS = CONFIG['MERGE_CONFIGURED_CONFIG']
CASES = CONFIG['MERGE_TEST_CASES']
USED_IDS = set()


def decode_configured_merge(response, label):
    try:
        if 'text/event-stream' in response.headers.get('Content-Type', '').lower():
            result = []
            for block in response.text.replace('\r\n', '\n').split('\n\n'):
                data = '\n'.join(line[5:].lstrip() for line in block.splitlines() if line.startswith('data:'))
                if data and data != '[DONE]':
                    result.append(json.loads(data))
            return result
        return response.json()
    except (ValueError, TypeError):
        pytest.fail(f'{label}: response is not valid JSON.', pytrace=False)


def body_ok(body, label):
    for event in body if isinstance(body, list) else [body]:
        if isinstance(event, dict) and isinstance(event.get('response'), dict):
            status = event['response']
            assert status.get('error') in (0, False, '0'), f'{label}: API error: {status.get("message", "unknown error")}.'


def find_records(body, field):
    if isinstance(body, list):
        return [v for child in body for v in find_records(child, field)]
    if isinstance(body, dict):
        if field in body:
            return [body]
        return [v for child in body.values() for v in find_records(child, field)]
    return []


def identities(value, names):
    if isinstance(value, list):
        return set().union(*(identities(item, names) for item in value)) if value else set()
    if isinstance(value, dict):
        result = set()
        for key, item in value.items():
            if key.casefold() in names and isinstance(item, (str, int)) and str(item).strip():
                result.add(str(item))
            elif isinstance(item, (dict, list)):
                result.update(identities(item, names))
        return result
    return set()


def summarize_long_get_body(body, *, include_deletion_state=False):
    """Keep fetched case identifiers and dashboard fields, with their JSON paths."""
    fields = []

    def collect(value, path):
        if isinstance(value, dict):
            for key, item in value.items():
                item_path = f'{path}.{key}' if path else key
                normalized = re.sub(r'[^a-z0-9]', '', key.lower())
                deletion_field = include_deletion_state and normalized in {'status', 'casestatus', 'substatus', 'isdeleted', 'deleted', 'deletedat', 'deletedon'}
                if normalized in ('caseid', 'casenumber') or 'dashboard' in normalized or deletion_field:
                    fields.append({'path': item_path, 'value': item})
                else:
                    collect(item, item_path)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                collect(item, f'{path}[{index}]')

    collect(body, '')
    return {'summary': ('Long GET response: case identifiers, dashboard fields and deletion status' if include_deletion_state else 'Long GET response: case identifiers and dashboard fields only'),
            'fields': fields}


def report_identities(data):
    """Collect report links from named report fields and report-specific collections."""
    result = identities(data, {'pdf_link', 'report_link', 'report_publish_queue_link'})

    def collect(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key.casefold() in {'reports', 'case_documents'}:
                    result.update(identities(item, {'url', 'pdf_link', 'report_link', 'report_publish_queue_link'}))
                else:
                    collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    collect(data)
    return result


class MergeClient:
    def __init__(self, node, scenario):
        self.node = node
        self.scenario = scenario
        self.node.api_activity = []
        self.token = os.getenv(SETTINGS['token_env'], '').removeprefix('Bearer ').strip()
        self.base = os.getenv(SETTINGS['base_url_env'], '').strip().rstrip('/')
        assert self.token, f'{scenario}: Set {SETTINGS["token_env"]} in .env.'
        assert self.base, f'{scenario}: Set {SETTINGS["base_url_env"]} in .env.'
        parsed_base = urlsplit(self.base)
        assert parsed_base.scheme in ('http', 'https') and parsed_base.hostname and not parsed_base.path.strip('/') and not parsed_base.query and not parsed_base.fragment and 'r4r-marketplace-api' not in self.base.lower(), (f'{scenario}: {SETTINGS["base_url_env"]} must be the C# host only, for example https://analytics-uat.docpanel.com; no API request was sent.')
        self.session = requests.Session()

    def request(self, method, path, *, params=None, payload=None, show=False, inputs=None, operation='C# Merge API', summary_only=False):
        url = self.base + path
        try:
            response = self.session.request(method, url, params=params, json=payload,
                headers={'Authorization': 'Bearer ' + self.token, 'Accept': 'application/json'},
                timeout=SETTINGS['timeout_seconds'], allow_redirects=False)
        except requests.RequestException as exc:
            if show:
                self.node.api_activity.append({'method': method, 'url': url, 'operation': operation,
                    'inputs': inputs or {}, 'response_message': f'Transport failed: {type(exc).__name__}'})
            raise pytest.fail.Exception(f'{self.scenario}: {operation} transport failed ({type(exc).__name__}); inspect case state before retrying.', pytrace=False) from None
        if show:
            parsed = None
            if summary_only:
                text = f'HTTP {response.status_code}; setup response body omitted.'
            else:
                try:
                    parsed = response.json()
                    text = json.dumps(parsed, ensure_ascii=False)
                except ValueError:
                    text = response.text
                    if 'text/event-stream' in response.headers.get('Content-Type', '').lower():
                        try:
                            events = []
                            for block in text.replace('\r\n', '\n').split('\n\n'):
                                event = '\n'.join(line[5:].lstrip() for line in block.splitlines()
                                                  if line.startswith('data:'))
                                if event and event != '[DONE]':
                                    events.append(json.loads(event))
                            parsed = events
                        except (ValueError, TypeError):
                            parsed = None
                if (method.upper() == 'GET'
                        and len(text) > SETTINGS['report_get_body_max_chars']):
                    summary = summarize_long_get_body(parsed, include_deletion_state=operation == 'C# child detail after delete=true merge') if parsed is not None else {
                        'summary': 'Long non-JSON GET response; case identifiers and dashboard fields could not be extracted.',
                        'fields': [],
                    }
                    text = json.dumps(summary, ensure_ascii=False)
            envelope = parsed.get('response') if isinstance(parsed, dict) else None
            message = envelope.get('message') if isinstance(envelope, dict) else None
            self.node.api_activity.append({'method': method, 'url': url, 'operation': operation,
                'backend': 'csharp', 'http_status': response.status_code, 'inputs': inputs or {},
                'response_message': str(message or response.reason or ''), 'response_body': text})
        return response

    def resolve_numbers(self, pairs):
        numbers = [str(pair.get(k) or '').strip() for pair in pairs
                   for k in ('parent_case_number', 'child_case_number')]
        if any(not number for number in numbers):
            pytest.skip(f'{self.scenario}: Configure parent_case_number and child_case_number for every pair; no merge request was sent.')
        assert all(number.isdigit() and int(number) > 0 for number in numbers), (
            f'{self.scenario}: Case numbers must be positive integers; no merge request was sent.')
        assert len(numbers) == len(set(numbers)), (
            f'{self.scenario}: Each parent and child case number must be distinct; no merge request was sent.')
        params = {'limit': SETTINGS['worklist_limit'], 'offset': 0,
                  'fetch_sequence': 'true', 'token': self.token}
        path = SETTINGS['worklist_path'].format(center_id=quote(str(SETTINGS['center_id']), safe=''))
        response = self.request('GET', path, params=params, show=True,
                                operation='C# Unassigned worklist lookup',
                                inputs={'center_id': SETTINGS['center_id'], 'case_numbers': numbers,
                                        'query_parameters': {'limit': SETTINGS['worklist_limit'], 'offset': 0, 'fetch_sequence': 'true'}})
        worklist_activity = self.node.api_activity[-1]
        assert response.status_code == 200, (f'{self.scenario}: C# Unassigned worklist returned HTTP '
                                             f'{response.status_code}; expected HTTP 200. No merge request was sent.')
        body = decode_configured_merge(response, f'{self.scenario}: C# Unassigned worklist')
        body_ok(body, f'{self.scenario}: C# Unassigned worklist')
        events = body if isinstance(body, list) else [body]
        assert any(isinstance(event, dict) and isinstance(event.get('content'), list) for event in events), (
            f'{self.scenario}: C# Unassigned worklist response has no content list; no merge request was sent.')
        rows = find_records(body, 'case_number')
        assert len(rows) < SETTINGS['worklist_limit'], (
            f'{self.scenario}: C# Unassigned worklist may be truncated at {SETTINGS["worklist_limit"]} rows; '
            'cannot safely resolve case numbers. No merge request was sent.')
        result = {}
        seen_ids = set()
        for number in numbers:
            matches = [row for row in rows if str(row.get('case_number', '')).strip() == number]
            if not matches:
                worklist_activity['skip_evidence'] = True
                pytest.skip(f'{self.scenario}: Case number {number} was not found in the C# Unassigned worklist '
                            f'for center {SETTINGS["center_id"]}; check its status and center. '
                            'The case may exist elsewhere in UAT. No merge request was sent.')
            ids = {str(row.get('case_id') or '').strip() for row in matches}
            assert len(ids) == 1, (f'{self.scenario}: Case number {number} has ambiguous case IDs in the '
                                   'C# worklist; no merge request was sent.')
            case_id = ids.pop()
            assert case_id.isdigit() and int(case_id) > 0, (
                f'{self.scenario}: C# worklist returned invalid case_id {case_id!r} for case number {number}; no merge request was sent.')
            assert case_id not in seen_ids, f'{self.scenario}: Multiple case numbers resolved to case_id {case_id}; no merge request was sent.'
            seen_ids.add(case_id)
            path = SETTINGS['detail_path'].format(case_id=quote(case_id, safe=''))
            response = self.request('GET', path, show=True, operation='C# case detail lookup',
                                    inputs={'case_number': number, 'case_id': case_id})
            assert response.status_code == 200, (f'{self.scenario}: C# detail for case number {number} '
                f'(case_id {case_id}) returned HTTP {response.status_code}; expected HTTP 200. No merge request was sent.')
            body = decode_configured_merge(response, f'{self.scenario}: C# detail for case number {number} (case_id {case_id})')
            assert isinstance(body, dict), f'{self.scenario}: C# case detail did not return a JSON object for case_id {case_id}.'
            body_ok(body, f'{self.scenario}: C# case detail for case_id {case_id}')
            data = body.get('data')
            case = data.get('case') if isinstance(data, dict) else None
            assert isinstance(case, dict), f'{self.scenario}: C# detail for case_id {case_id} is missing data.case.'
            assert str(case.get('case_number')).strip() == number, (f'{self.scenario}: C# detail mismatch: '
                f'case_id {case_id} requested for case number {number} returned case number {case.get("case_number")!r}; no merge request was sent.')
            assert str(case.get('case_id')).strip() == case_id, (f'{self.scenario}: C# detail for case number {number} '
                f'returned case_id {case.get("case_id")!r}; expected {case_id}; no merge request was sent.')
            if case_id in USED_IDS:
                pytest.skip(f'{self.scenario}: Case number {number} (case_id {case_id}) was already used in a merge during this run; configure a fresh case.')
            center_id = str(case.get('img_center_id') or '').strip()
            assert center_id.isdigit() and int(center_id) > 0, f'{self.scenario}: Case number {number} (case_id {case_id}) has no valid imaging center ID.'
            if str(case.get('case_status') or '').casefold() != 'unassigned':
                pytest.skip(f'{self.scenario}: Case number {number} (case_id {case_id}) has status {case.get("case_status")!r}; expected Unassigned. No merge request was sent.')
            result[number] = {'number': number, 'id': case_id, 'center_id': center_id, 'detail': data}
        return result

    def detail(self, case_id, number, *, show, missing_ok=False, operation=None):
        path = SETTINGS['detail_path'].format(case_id=quote(str(case_id), safe=''))
        response = self.request('GET', path, show=show, summary_only=missing_ok, operation=operation or ('C# case detail lookup' if missing_ok else 'C# case detail after action'), inputs={'case_id': case_id, 'case_number': number})
        if missing_ok and response.status_code == 404:
            return None
        assert response.status_code == 200, f'{self.scenario}: Case {case_id} detail returned HTTP {response.status_code}.'
        body = decode_configured_merge(response, 'C# case detail')
        data = body.get('data') if isinstance(body, dict) else None
        if missing_ok and isinstance(body, dict) and not (isinstance(data, dict) and isinstance(data.get('case'), dict)):
            meta = body.get('response', {})
            if isinstance(meta, dict) and meta.get('error') in (1, True, '1'):
                message = str(meta.get('message') or '')
                if re.search(r'\bcase\b.*\bnot\s+found\b|\bcase\b.*\bdoes\s+not\s+exist\b', message, re.I):
                    return None
                pytest.fail(f'{self.scenario}: Case detail returned an application error: {message or "no message"}.', pytrace=False)
        assert isinstance(body, dict) and isinstance(body.get('data'), dict) and isinstance(body['data'].get('case'), dict), f'{self.scenario}: C# detail is missing data.case for case {case_id}.'
        body_ok(body, f'{self.scenario}: C# detail for case_id {case_id}')
        case = body['data']['case']
        assert str(case.get('case_id')) == str(case_id) and str(case.get('case_number')) == str(number), (
            f'{self.scenario}: C# detail returned case_id {case.get("case_id")!r} and case number {case.get("case_number")!r}; expected case_id {case_id} and case number {number}.')
        return body['data']

    def search(self, parent, child):
        parent_center, child_center = str(parent['center_id']), str(child['center_id'])
        equivalent = any({parent_center, child_center} <= {str(value) for value in group}
                         for group in SETTINGS.get('equivalent_center_groups', []))
        if parent_center != child_center and not equivalent:
            for entry in self.node.api_activity:
                if entry.get('operation') == 'C# case detail lookup' and entry.get('inputs', {}).get('case_id') in (parent['id'], child['id']):
                    entry['skip_evidence'] = True
            pytest.skip(f'{self.scenario}: Parent center {parent_center} and child center {child_center} are not configured as equivalent; no merge request was sent.')
        search_center = str(SETTINGS['center_id']).strip()
        assert search_center.isdigit() and int(search_center) > 0, f'{self.scenario}: Configure a positive center_id for C# merge search.'
        path = SETTINGS['search_path'].format(search_context=quote(str(SETTINGS['search_context']), safe=''), child_number=quote(child['number'], safe=''), center_id=quote(search_center, safe=''), mode=SETTINGS['mode'])
        response = self.request('GET', path, show=True, operation='C# merge candidate search', inputs={'search_context': SETTINGS['search_context'], 'parent_case_number': parent['number'], 'parent_case_id': parent['id'], 'child_case_number': child['number'], 'child_case_id': child['id'], 'center_id': search_center, 'parent_case_center_id': parent['center_id']})
        assert response.status_code == 200, f'{self.scenario}: C# merge search returned HTTP {response.status_code}.'
        body = decode_configured_merge(response, 'C# merge search')
        assert isinstance(body, dict) and isinstance(body.get('response'), dict), f'{self.scenario}: C# merge search is missing its application result.'
        body_ok(body, 'C# merge search')
        assert isinstance(body, dict) and isinstance(body.get('Casedetail'), list), f'{self.scenario}: C# merge search is missing Casedetail.'
        rows = [row for row in body['Casedetail'] if isinstance(row, dict)]
        matched = any(str(row.get('CaseId')) == child['id'] and str(row.get('CaseNumber')) == child['number'] for row in rows)
        if not matched:
            self.node.api_activity[-1]['skip_evidence'] = True
            pytest.skip(f'{self.scenario}: C# merge search did not return child case number {child["number"]} (case_id {child["id"]}); {len(rows)} candidate(s) returned. See the C# search response in the report. No merge request was sent.')
        # Successful candidate search is a setup GET; keep failures and skips for diagnosis.
        self.node.api_activity.pop()

    def snapshot(self, case, *, show, after_action=True):
        phase = 'after action' if after_action else 'before action'
        data = self.detail(case['id'], case['number'], show=show, operation=f'C# case detail {phase}')
        prior_path = SETTINGS['priors_path'].format(case_id=case['id'])
        response = self.request('GET', prior_path, show=show, operation=f'C# prior studies {phase}', inputs={'case_id': case['id'], 'case_number': case['number']})
        assert response.status_code == 200, f'{self.scenario}: Prior studies returned HTTP {response.status_code}.'
        priors = decode_configured_merge(response, 'C# prior studies')
        body_ok(priors, 'C# prior studies')
        return {'scan': identities(data.get('study', {}), {'study_instance_id'}) | identities(priors, {'study_instance_id'}),
                'attachment': identities(data.get('documents', {}), {'url', 'file_url', 'fileurl', 'attachment_url'}),
                'report': report_identities(data),
                'status': {k: data['case'].get(k) for k in ('case_status', 'status', 'sub_status')}}

    def merge(self, parent, child, options, payload=None):
        data = payload if payload is not None else {'MergeCaseInfo': [{
            'CaseId': str(child['id']),
            'Scan': options['scan'],
            'Attachment': options['attachment'],
            'Collaboration': options['collaboration'],
            'Report': options['report'],
            'Delete': options['delete'],
        }]}
        path = SETTINGS['merge_path'].format(parent_case_id=quote(parent['id'], safe=''))
        return self.request('POST', path, payload=data, show=True, inputs={'parent_case_id': parent['id'], 'parent_case_number': parent['number'], 'child_case_id': child['id'], 'child_case_number': child['number'], 'body': data})


def succeeded(response, label):
    assert response.status_code == 200, f'{label}: C# merge returned HTTP {response.status_code}; expected 200.'
    body = decode_configured_merge(response, label)
    assert isinstance(body, dict) and isinstance(body.get('response'), dict), f'{label}: C# response is missing its application result.'
    body_ok(body, label)


def rejected(response, label, *, expected_error=None):
    assert response.status_code in (200, 400, 404, 422), (f'{label}: expected validation rejection (HTTP 200 with an application error, 400, 404 or 422); '
        f'got HTTP {response.status_code}. API message: {response.reason or "not provided"}.')
    body = decode_configured_merge(response, label)
    if response.status_code == 200:
        assert isinstance(body, dict) and isinstance(body.get('response'), dict) and body['response'].get('error') not in (None, 0, False, '0', ''), f'{label}: HTTP 200 did not contain a C# application error.'

    if expected_error is not None:
        envelope = body.get('response') if isinstance(body, dict) else None
        actual = envelope.get('error') if isinstance(envelope, dict) else None
        assert type(actual) is type(expected_error) and actual == expected_error, (
            f'{label}: expected response.error={expected_error!r}; received {actual!r} (HTTP {response.status_code}).')


def verify_deleted_child(response, scenario):
    """Check whether the detail API still returns the child; do not infer backend deletion state."""
    try:
        body = response.json()
    except (ValueError, TypeError):
        body = None
    data = body.get('data') if isinstance(body, dict) else None
    case = data.get('case') if isinstance(data, dict) else None
    if isinstance(case, dict):
        pytest.fail(f'{scenario}: Child case {case.get("case_id")!r} is still present in the C# detail API after delete=true (HTTP {response.status_code}); case_status={case.get("case_status")!r}.', pytrace=False)
    if response.status_code == 404:
        return
    envelope = body.get('response') if isinstance(body, dict) else None
    message = str(envelope.get('message') or '') if isinstance(envelope, dict) else ''
    message = message + ' ' + str(response.reason or '')
    not_found = re.search(r'\bcase\b.*\bnot\s+found\b|\bcase\b.*\bdoes\s+not\s+exist\b', message, re.I)
    if (response.status_code in (200, 500) and isinstance(envelope, dict)
            and envelope.get('error') in (1, True, '1') and body.get('content') == [] and not_found):
        return
    pytest.fail(f'{scenario}: Cannot confirm child case is unavailable after delete=true: C# detail returned HTTP {response.status_code} without a recognizable case-not-found response. See the actual response in the report.', pytrace=False)


def options(*, report=True, delete=False):
    return {'scan': True, 'attachment': True, 'report': report, 'collaboration': False, 'delete': delete}


def assert_unchanged(before, after, label):
    for key in ('scan', 'attachment', 'report', 'status'):
        assert before[key] == after[key], f'{label}: {key} changed after the rejected request.'


def require_verifiable(parent_snapshot, child_snapshot, selected, scenario):
    for category in ('scan', 'attachment', 'report'):
        if not child_snapshot[category] - parent_snapshot[category]:
            pytest.skip(f'{scenario}: Cannot verify {category}: the child has no identifiable {category} that differs from the parent in the C# responses. Configure a pair with distinct {category} data; no merge request was sent.')


def verify_artifacts(before, child, after, selected, scenario):
    for category in ('scan', 'attachment', 'report'):
        expected = before[category] | child[category] if selected[category] else before[category]
        assert after[category] == expected, f'{scenario}: {category} artifacts do not match the selected merge options (missing {len(expected - after[category])}, unexpected {len(after[category] - expected)}).'



@pytest.mark.live
@pytest.mark.parametrize('scenario', sorted(CASES))
def test_merge_case(scenario, request):
    spec = CASES[scenario]
    request.node.user_properties.extend([
        ('report_case_id', scenario), ('report_description', spec['description']),
        ('Test Scenario', spec['description']), ('Expected Result', spec['expected']),
    ])
    pairs = spec['pairs']
    assert len(pairs) == (2 if scenario == 'MERGE_003' else 1), f'{scenario}: Configure the required number of pairs.'
    for pair in pairs:
        missing = [field for field in ('parent_case_number', 'child_case_number') if not str(pair.get(field) or '').strip()]
        if missing:
            pytest.skip(f'{scenario}: Configure {", ".join(missing)} in MERGE_TEST_CASES.{scenario}; no merge was sent.')
    selected = spec['options']
    assert set(selected) == {'scan', 'attachment', 'collaboration', 'report', 'delete'} and all(type(v) is bool for v in selected.values()), f'{scenario}: Configure all five boolean merge options.'
    if scenario in ('MERGE_001', 'MERGE_002', 'MERGE_003', 'MERGE_006') and selected['delete']:
        pytest.fail(f'{scenario}: Set options.delete to false; MERGE_003 controls its two delete variants.', pytrace=False)
    if scenario in ('MERGE_001', 'MERGE_002', 'MERGE_003', 'MERGE_006') and selected['collaboration']:
        pytest.skip(f'{scenario}: Collaboration verification is not configured; no merge was sent.')
    api = MergeClient(request.node, scenario)
    found = api.resolve_numbers(pairs)
    prepared = [(found[str(pair['parent_case_number']).strip()], found[str(pair['child_case_number']).strip()]) for pair in pairs]
    for parent, child in prepared:
        api.search(parent, child)
    if scenario in ('MERGE_001', 'MERGE_002', 'MERGE_003', 'MERGE_006'):
        # Only MERGE_006 requires distinct artifacts for category verification.
        snapshots = []
        if scenario == 'MERGE_006':
            snapshots = [(api.snapshot(parent, show=True, after_action=False), api.snapshot(child, show=True, after_action=False)) for parent, child in prepared]
            for (parent, child), (before, child_before) in zip(prepared, snapshots):
                try:
                    require_verifiable(before, child_before, selected, scenario)
                except pytest.skip.Exception:
                    for entry in request.node.api_activity:
                        if entry.get('inputs', {}).get('case_id') == child['id'] and entry.get('operation') in ('C# case detail before action', 'C# prior studies before action'):
                            entry['skip_evidence'] = True
                    raise
        for index, (parent, child) in enumerate(prepared):
            chosen = dict(selected)
            chosen['delete'] = scenario == 'MERGE_003' and index == 1
            USED_IDS.update((parent['id'], child['id']))
            succeeded(api.merge(parent, child, chosen), scenario)
            deleted_response = None
            if scenario == 'MERGE_003' and chosen['delete']:
                deleted_response = api.request(
                    'GET', SETTINGS['detail_path'].format(case_id=quote(child['id'], safe='')),
                    show=True, operation='C# child detail after delete=true merge',
                    inputs={'case_id': child['id'], 'case_number': child['number']})
            if scenario == 'MERGE_006':
                after = api.snapshot(parent, show=True)
                verify_artifacts(snapshots[index][0], snapshots[index][1], after, chosen, scenario)
            elif scenario in ('MERGE_001', 'MERGE_002'):
                api.detail(parent['id'], parent['number'], show=True)
                request.node.user_properties.append(('category_verification', 'Not checked in this scenario; use MERGE_006.'))
            if scenario == 'MERGE_003':
                if not chosen['delete']:
                    api.detail(child['id'], child['number'], show=True)
                else:
                    verify_deleted_child(deleted_response, scenario)
        return
    parent, child = prepared[0]
    before_parent = api.snapshot(parent, show=False)
    before_child = api.snapshot(child, show=False)
    variants = [('invalid parent', {'parent': {**parent, 'id': str(SETTINGS['invalid_case_id'])}}), ('invalid child', {'child': {**child, 'id': str(SETTINGS['invalid_case_id'])}}), ('identical IDs', {'child': parent})] if scenario == 'MERGE_004' else [('missing MergeCaseInfo', {'payload': {}})]
    for label, changes in variants:
        # Even rejected requests may have unintended effects; do not reuse these cases later in this run.
        USED_IDS.update((parent['id'], child['id']))
        response = api.merge(changes.get('parent', parent), changes.get('child', child), selected, payload=changes.get('payload'))
        try:
            rejected(response, f'{scenario} {label}', expected_error=spec['expected_error'] if scenario == 'MERGE_005' else None)
        finally:
            after_parent = api.snapshot(parent, show=True)
            after_child = api.snapshot(child, show=True)
            assert_unchanged(before_parent, after_parent, f'{scenario} {label} parent')
            assert_unchanged(before_child, after_child, f'{scenario} {label} child')

# Offline contract checks for this module.
import sys as _contract_sys
from types import SimpleNamespace
from unittest.mock import Mock
import swagger_report
module = _contract_sys.modules[__name__]

@pytest.mark.omit_from_html_report
def test_payload_uses_configured_options_and_child_id(monkeypatch):
    monkeypatch.setenv(module.SETTINGS['token_env'], 'offline-token')
    monkeypatch.setenv(module.SETTINGS['base_url_env'], 'https://example.test')
    api = module.MergeClient(SimpleNamespace(), 'MERGE_001')
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps({'response': {'error': 0, 'message': 'Success'}}).encode()
    api.session.request = Mock(return_value=response)
    options = {'scan': True, 'attachment': True, 'collaboration': False, 'report': True, 'delete': False}
    api.merge({'id': '11', 'number': '101'}, {'id': '22', 'number': '202'}, options)
    call = api.session.request.call_args
    assert call.args == ('POST', 'https://example.test/docpanel-platformworkspace-api/api/v2/case/merge/11')
    assert call.kwargs['json'] == {'MergeCaseInfo': [{'CaseId': '22', 'Scan': True, 'Attachment': True, 'Collaboration': False, 'Report': True, 'Delete': False}]}
    assert 'Success' in api.node.api_activity[0]['response_body']
    assert 'offline-token' not in str(api.node.api_activity)


@pytest.mark.omit_from_html_report
def test_missing_inputs_skip_before_any_request(monkeypatch):
    monkeypatch.setitem(module.CASES['MERGE_001'], 'pairs', [{'parent_case_number': '', 'child_case_number': ''}])
    client = Mock()
    monkeypatch.setattr(module, 'MergeClient', client)
    with pytest.raises(pytest.skip.Exception, match='no merge was sent'):
        module.test_merge_case('MERGE_001', SimpleNamespace(node=SimpleNamespace(user_properties=[])))
    client.assert_not_called()


@pytest.mark.omit_from_html_report
def test_artifact_verification_detects_unexpected_disabled_category():
    before = {'scan': {'a'}, 'attachment': {'b'}, 'report': {'c'}}
    child = {'scan': {'d'}, 'attachment': {'e'}, 'report': {'f'}}
    after = {'scan': {'a', 'd'}, 'attachment': {'b', 'e'}, 'report': {'c', 'f'}}
    with pytest.raises(AssertionError, match='report artifacts'):
        module.verify_artifacts(before, child, after, {'scan': True, 'attachment': True, 'report': False}, 'MERGE_002')


def make_response(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    response.headers['Content-Type'] = 'application/json'
    return response


def lookup_case(number, case_id):
    return {'response': {'error': 0, 'message': 'Success'},
            'data': {'case': {'case_number': number, 'case_id': case_id,
                              'img_center_id': 10, 'case_status': 'unassigned'}}}


def make_client(monkeypatch):
    monkeypatch.setenv(module.SETTINGS['token_env'], 'offline-token')
    monkeypatch.setenv(module.SETTINGS['base_url_env'], 'https://example.test')
    monkeypatch.setattr(module, 'USED_IDS', set())
    return module.MergeClient(SimpleNamespace(), 'MERGE_001')


def worklist(*rows):
    return make_response(200, {'response': {'error': 0}, 'content': list(rows)})


@pytest.mark.omit_from_html_report
def test_worklist_maps_numbers_to_ids_before_detail_calls(monkeypatch):
    api = make_client(monkeypatch)
    api.session.request = Mock(side_effect=[worklist({'case_number': 101, 'case_id': 11},
                                                     {'case_number': 202, 'case_id': 22}),
                                           make_response(200, lookup_case(101, 11)),
                                           make_response(200, lookup_case(202, 22))])
    cases = api.resolve_numbers([{'parent_case_number': 101, 'child_case_number': 202}])
    assert cases['101']['id'] == '11' and cases['202']['id'] == '22'
    assert '/case/imaging_center/unassigned/' in api.session.request.call_args_list[0].args[1]
    assert api.session.request.call_args_list[1].args[1].endswith('/case/11')
    assert api.session.request.call_args_list[2].args[1].endswith('/case/22')
    assert api.node.api_activity[1]['inputs'] == {'case_number': '101', 'case_id': '11'}
    assert '"case_id": 11' in api.node.api_activity[1]['response_body']
    assert 'offline-token' not in str(api.node.api_activity)


@pytest.mark.omit_from_html_report
def test_case_absent_from_unassigned_worklist_skips_without_claiming_absence_from_uat(monkeypatch):
    api = make_client(monkeypatch)
    api.session.request = Mock(return_value=worklist())
    with pytest.raises(pytest.skip.Exception, match='may exist elsewhere in UAT'):
        api.resolve_numbers([{'parent_case_number': 101, 'child_case_number': 202}])
    assert api.session.request.call_count == 1


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize('worklist_rows,detail,reason', [
    ([{'case_number': 101, 'case_id': 11}, {'case_number': 101, 'case_id': 12}], None, 'ambiguous'),
    ([{'case_number': 101, 'case_id': None}], None, 'invalid case_id'),
    ([{'case_number': 101, 'case_id': 11}], make_response(200, lookup_case(999, 11)), 'detail mismatch'),
    ([{'case_number': 101, 'case_id': 11}], make_response(200, lookup_case(101, 12)), 'expected 11'),
    ([{'case_number': 101, 'case_id': 11}], make_response(500, {}), 'HTTP 500'),
])
def test_unsafe_worklist_or_detail_fails_before_merge(monkeypatch, worklist_rows, detail, reason):
    api = make_client(monkeypatch)
    responses = [worklist(*worklist_rows)]
    if detail is not None:
        responses.append(detail)
    api.session.request = Mock(side_effect=responses)
    with pytest.raises(AssertionError, match=reason):
        api.resolve_numbers([{'parent_case_number': 101, 'child_case_number': 202}])
    assert all(call.args[0] == 'GET' for call in api.session.request.call_args_list)


@pytest.mark.omit_from_html_report
def test_worklist_server_error_is_failure_not_missing_case(monkeypatch):
    api = make_client(monkeypatch)
    api.session.request = Mock(return_value=make_response(500, {}))
    with pytest.raises(AssertionError, match='worklist returned HTTP 500'):
        api.resolve_numbers([{'parent_case_number': 101, 'child_case_number': 202}])


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize('scenario', ['MERGE_001', 'MERGE_002', 'MERGE_003', 'MERGE_004', 'MERGE_005'])
def test_long_get_report_keeps_identifiers_and_dashboard(monkeypatch, scenario):
    api = make_client(monkeypatch)
    api.scenario = scenario
    body = {'data': {'case': {'case_id': 11, 'case_number': 101,
                              'dashboard_status': 'unassigned', 'private_note': 'x' * 5000},
                     'rows': [{'CaseId': 22, 'CaseNumber': 202}]},
            'response': {'error': 0, 'message': 'Success'}}
    response = make_response(200, body)
    api.session.request = Mock(return_value=response)
    actual = api.request('GET', '/example', show=True)
    captured = api.node.api_activity[0]
    summary = json.loads(captured['response_body'])
    assert actual.json() == body
    assert [(field['path'], field['value']) for field in summary['fields']] == [
        ('data.case.case_id', 11), ('data.case.case_number', 101),
        ('data.case.dashboard_status', 'unassigned'), ('data.rows[0].CaseId', 22),
        ('data.rows[0].CaseNumber', 202),
    ]
    assert 'private_note' not in captured['response_body']
    assert captured['response_message'] == 'Success'


@pytest.mark.omit_from_html_report
def test_short_get_report_preserves_actual_body(monkeypatch):
    api = make_client(monkeypatch)
    api.scenario = 'MERGE_001'
    body = lookup_case(101, 11)
    api.session.request = Mock(return_value=make_response(200, body))
    api.request('GET', '/example', show=True)
    assert json.loads(api.node.api_activity[0]['response_body']) == body


@pytest.mark.omit_from_html_report
def test_php_base_url_is_rejected_with_configuration_guidance(monkeypatch):
    monkeypatch.setenv(module.SETTINGS['token_env'], 'offline-token')
    monkeypatch.setenv(module.SETTINGS['base_url_env'], 'https://uat.example/r4r-marketplace-api/public/index.php/api/v1')
    with pytest.raises(AssertionError, match=r'UAT_MERGE_CSHARP_BASE_URL.*C# host only'):
        module.MergeClient(SimpleNamespace(), 'MERGE_001')


@pytest.mark.omit_from_html_report
def test_transport_error_does_not_expose_token_in_failure(monkeypatch):
    api = make_client(monkeypatch)
    api.session.request = Mock(side_effect=requests.ConnectionError('url?token=offline-token'))
    with pytest.raises(pytest.fail.Exception) as caught:
        api.resolve_numbers([{'parent_case_number': 101, 'child_case_number': 202}])
    assert 'offline-token' not in str(caught.value)
    assert caught.value.__suppress_context__


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize('scenario', ['MERGE_001', 'MERGE_002', 'MERGE_003', 'MERGE_004', 'MERGE_005'])
def test_all_scenarios_resolve_internal_ids_before_merge(monkeypatch, scenario):
    monkeypatch.setenv(module.SETTINGS['token_env'], 'offline-token')
    monkeypatch.setenv(module.SETTINGS['base_url_env'], 'https://example.test')
    monkeypatch.setattr(module, 'USED_IDS', set())
    pairs = [{'parent_case_number': '101', 'child_case_number': '202'}]
    if scenario == 'MERGE_003':
        pairs.append({'parent_case_number': '303', 'child_case_number': '404'})
    test_case = {'description': f'{scenario} - example', 'expected': 'example', 'pairs': pairs,
                 'options': {'scan': True, 'attachment': True, 'collaboration': False,
                             'report': True, 'delete': False}}
    monkeypatch.setitem(module.CASES, scenario, test_case)
    values = [(101, 11), (202, 22)] + ([(303, 33), (404, 44)] if scenario == 'MERGE_003' else [])
    responses = [worklist(*[{'case_number': number, 'case_id': case_id} for number, case_id in values])]
    responses.extend(make_response(200, lookup_case(number, case_id)) for number, case_id in values)
    responses.append(make_response(200, {'response': {'error': 0}, 'Casedetail': []}))
    session = Mock()
    session.request.side_effect = responses
    monkeypatch.setattr(module.requests, 'Session', lambda: session)
    with pytest.raises(pytest.skip.Exception, match='C# merge search did not return child'):
        module.test_merge_case(scenario, SimpleNamespace(node=SimpleNamespace(user_properties=[])))
    assert all(call.args[0] == 'GET' for call in session.request.call_args_list)
    assert [call.args[1].rsplit('/', 1)[-1] for call in session.request.call_args_list[1:1 + len(values)]] == [str(case_id) for _, case_id in values]


@pytest.mark.omit_from_html_report
def test_detail_verification_rejects_mismatched_case(monkeypatch):
    api = make_client(monkeypatch)
    api.session.request = Mock(return_value=make_response(200, lookup_case(999, 11)))
    with pytest.raises(AssertionError, match='expected case_id 11 and case number 101'):
        api.detail('11', '101', show=True)


@pytest.mark.omit_from_html_report
def test_long_event_stream_get_report_preserves_case_fields(monkeypatch):
    api = make_client(monkeypatch)
    response = requests.Response()
    response.status_code = 200
    response.headers['Content-Type'] = 'text/event-stream'
    response._content = ('data: ' + json.dumps({'case_id': 11, 'case_number': 101,
                            'dashboard_status': 'unassigned', 'extra': 'x' * 5000}) + '\n\ndata: [DONE]\n\n').encode()
    api.session.request = Mock(return_value=response)
    api.request('GET', '/priors/11', show=True)
    fields = json.loads(api.node.api_activity[0]['response_body'])['fields']
    assert [field['value'] for field in fields] == [11, 101, 'unassigned']


@pytest.mark.omit_from_html_report
def test_long_post_response_is_not_summarized(monkeypatch):
    api = make_client(monkeypatch)
    body = {'response': {'error': 0, 'message': 'Success'}, 'details': 'x' * 5000}
    api.session.request = Mock(return_value=make_response(200, body))
    api.request('POST', '/merge/11', show=True)
    assert json.loads(api.node.api_activity[0]['response_body']) == body


@pytest.mark.omit_from_html_report
def test_report_identities_include_case_links_and_case_documents_without_attachment_urls():
    detail = {'case': {'report_link': 'report-a', 'report_publish_queue_link': 'report-b',
                       'case_documents': [{'pdf_link': 'report-c'}, {'url': 'report-d'}],
                       'other_attachments': [{'url': 'attachment'}]},
              'reports': [{'url': 'report-e'}]}
    assert module.report_identities(detail) == {'report-a', 'report-b', 'report-c', 'report-d', 'report-e'}


@pytest.mark.omit_from_html_report
def test_unverifiable_report_skips_without_claiming_merge_was_tested():
    before = {'scan': {'a'}, 'attachment': {'b'}, 'report': set()}
    child = {'scan': {'c'}, 'attachment': {'d'}, 'report': set()}
    with pytest.raises(pytest.skip.Exception, match='Cannot verify report.*no merge request was sent'):
        module.require_verifiable(before, child, {'scan': True, 'attachment': True, 'report': True}, 'MERGE_001')


@pytest.mark.omit_from_html_report
def test_deleted_child_404_is_unavailable():
    module.verify_deleted_child(make_response(404, {}), 'MERGE_003')


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize('status', [200, 500])
def test_explicit_case_not_found_response_is_unavailable(status):
    response = make_response(status, {'response': {'error': 1, 'message': 'Case not found'}, 'content': []})
    module.verify_deleted_child(response, 'MERGE_003')


@pytest.mark.omit_from_html_report
def test_observed_500_reason_with_empty_case_not_found_body_is_unavailable():
    response = make_response(500, {'response': {'error': 1, 'sys_msg': ''}, 'content': []})
    response.reason = 'Invalid Request - case not found'
    module.verify_deleted_child(response, 'MERGE_003')


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize('status,body', [
    (200, lookup_case(101, 11)),
    (500, {'response': {'error': 1, 'message': 'Database unavailable'}, 'content': []}),
    (200, {'response': {'error': 0}, 'content': []}),
    (403, {'response': {'error': 1, 'message': 'Case not found'}, 'content': []}),
])
def test_present_or_ambiguous_child_does_not_pass(status, body):
    with pytest.raises(pytest.fail.Exception, match='still present|Cannot confirm'):
        module.verify_deleted_child(make_response(status, body), 'MERGE_003')


@pytest.mark.omit_from_html_report
def test_long_deleted_child_response_shows_status_for_review(monkeypatch):
    api = make_client(monkeypatch)
    body = {'data': {'case': {'case_id': 11, 'case_number': 101,
                              'case_status': 'unassigned', 'notes': 'x' * 5000}}}
    api.session.request = Mock(return_value=make_response(200, body))
    api.request('GET', '/case/11', show=True, operation='C# child detail after delete=true merge')
    fields = json.loads(api.node.api_activity[0]['response_body'])['fields']
    assert {field['path']: field['value'] for field in fields}['data.case.case_status'] == 'unassigned'


@pytest.mark.omit_from_html_report
def test_missing_merge_candidate_is_reported_with_search_response(monkeypatch):
    api = make_client(monkeypatch)
    body = {'response': {'error': 0, 'message': 'Success'}, 'Casedetail': []}
    api.session.request = Mock(return_value=make_response(200, body))
    parent = {'number': '101', 'id': '11', 'center_id': '10'}
    child = {'number': '202', 'id': '22', 'center_id': '10'}
    with pytest.raises(pytest.skip.Exception, match=r'202.*22.*0 candidate'):
        api.search(parent, child)
    activity = api.node.api_activity[-1]
    assert activity['operation'] == 'C# merge candidate search'
    assert json.loads(activity['response_body']) == body
    assert activity['inputs']['child_case_id'] == '22'


@pytest.mark.omit_from_html_report
def test_candidate_search_uses_configured_zero_context_and_returned_case(monkeypatch):
    api = make_client(monkeypatch)
    monkeypatch.setitem(module.SETTINGS, 'search_context', '0')
    monkeypatch.setitem(module.SETTINGS, 'center_id', 4159)
    body = {'response': {'error': 0, 'message': 'Success'},
            'Casedetail': [{'CaseNumber': 2072768, 'CaseId': 20263802}]}
    api.session.request = Mock(return_value=make_response(200, body))
    parent = {'number': '2072787', 'id': '11', 'center_id': '4110'}
    child = {'number': '2072768', 'id': '20263802', 'center_id': '4110'}
    api.search(parent, child)
    assert api.session.request.call_args.args[1].endswith('/ost/merge_case_from_backend/2072768/0/5/4159')
    assert not api.node.api_activity


@pytest.mark.omit_from_html_report
def test_configured_equivalent_centers_are_allowed(monkeypatch):
    api = make_client(monkeypatch)
    monkeypatch.setitem(module.SETTINGS, 'center_id', 4159)
    monkeypatch.setitem(module.SETTINGS, 'equivalent_center_groups', [[4159, 4110]])
    body = {'response': {'error': 0}, 'Casedetail': [{'CaseNumber': 202, 'CaseId': 22}]}
    api.session.request = Mock(return_value=make_response(200, body))
    api.search({'number': '101', 'id': '11', 'center_id': '4110'},
               {'number': '202', 'id': '22', 'center_id': '4159'})
    assert api.session.request.call_args.args[1].endswith('/202/0/5/4159')


@pytest.mark.omit_from_html_report
def test_unrelated_centers_are_rejected_before_search(monkeypatch):
    api = make_client(monkeypatch)
    monkeypatch.setitem(module.SETTINGS, 'equivalent_center_groups', [[4159, 4110]])
    api.session.request = Mock()
    with pytest.raises(pytest.skip.Exception, match='not configured as equivalent'):
        api.search({'number': '101', 'id': '11', 'center_id': '4110'},
                   {'number': '202', 'id': '22', 'center_id': '9999'})
    api.session.request.assert_not_called()


@pytest.mark.omit_from_html_report
def test_child_behavior_does_not_require_unrelated_report_artifacts(monkeypatch):
    spec = {'description': 'MERGE_003 - child behavior', 'expected': 'child state',
            'pairs': [{'parent_case_number': '101', 'child_case_number': '202'},
                      {'parent_case_number': '303', 'child_case_number': '404'}],
            'options': {'scan': True, 'attachment': True, 'collaboration': False,
                        'report': True, 'delete': False}}
    monkeypatch.setitem(module.CASES, 'MERGE_003', spec)
    monkeypatch.setattr(module, 'USED_IDS', set())
    client = Mock()
    client.resolve_numbers.return_value = {
        str(number): {'number': str(number), 'id': str(case_id)}
        for number, case_id in [(101, 11), (202, 22), (303, 33), (404, 44)]}
    client.merge.return_value = make_response(200, {'response': {'error': 0}})
    client.request.return_value = make_response(404, {})
    monkeypatch.setattr(module, 'MergeClient', lambda *args: client)
    module.test_merge_case('MERGE_003', SimpleNamespace(node=SimpleNamespace(user_properties=[])))
    client.snapshot.assert_not_called()
    assert [call.args[2]['delete'] for call in client.merge.call_args_list] == [False, True]
    assert client.detail.call_args.args[:2] == ('22', '202')


@pytest.mark.omit_from_html_report
def test_server_error_is_not_accepted_as_validation_rejection():
    response = make_response(500, {'response': {'error': 1}})
    response.reason = 'Skipping merge because child is the same as parent'
    with pytest.raises(AssertionError, match='HTTP 500.*same as parent'):
        module.rejected(response, 'MERGE_004 identical IDs')


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize('status', [200, 400, 404, 422])
def test_missing_merge_info_requires_error_one(status):
    module.rejected(make_response(status, {'response': {'error': 1}}), 'MERGE_005', expected_error=1)


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize('body', [
    {'response': {'error': 0}}, {'response': {'error': 2}},
    {'response': {'error': '1'}}, {'response': {'error': True}}, {},
])
def test_missing_merge_info_rejects_any_error_other_than_numeric_one(body):
    with pytest.raises(AssertionError):
        module.rejected(make_response(400, body), 'MERGE_005', expected_error=1)


@pytest.mark.omit_from_html_report
def test_missing_merge_info_error_one_does_not_hide_server_error():
    with pytest.raises(AssertionError, match='HTTP 500'):
        module.rejected(make_response(500, {'response': {'error': 1}}), 'MERGE_005', expected_error=1)


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize('scenario', ['MERGE_001', 'MERGE_002'])
def test_regular_merge_sends_post_without_requiring_artifacts(monkeypatch, scenario):
    spec = {'description': scenario, 'expected': 'merge accepted',
            'pairs': [{'parent_case_number': '101', 'child_case_number': '202'}],
            'options': {'scan': True, 'attachment': True, 'collaboration': False,
                        'report': False, 'delete': False}}
    monkeypatch.setitem(module.CASES, scenario, spec)
    monkeypatch.setattr(module, 'USED_IDS', set())
    client = Mock()
    client.resolve_numbers.return_value = {
        '101': {'number': '101', 'id': '11'}, '202': {'number': '202', 'id': '22'}}
    client.merge.return_value = make_response(200, {'response': {'error': 0}})
    monkeypatch.setattr(module, 'MergeClient', lambda *args: client)
    request = SimpleNamespace(node=SimpleNamespace(user_properties=[]))
    module.test_merge_case(scenario, request)
    client.merge.assert_called_once()
    client.snapshot.assert_not_called()
    client.detail.assert_called_once_with('11', '101', show=True)
    assert ('category_verification', 'Not checked in this scenario; use MERGE_006.') in request.node.user_properties


@pytest.mark.omit_from_html_report
def test_artifact_verification_test_skips_before_merge_when_data_missing(monkeypatch):
    spec = {'description': 'MERGE_006', 'expected': 'verify artifacts',
            'pairs': [{'parent_case_number': '101', 'child_case_number': '202'}],
            'options': {'scan': True, 'attachment': True, 'collaboration': False,
                        'report': False, 'delete': False}}
    monkeypatch.setitem(module.CASES, 'MERGE_006', spec)
    monkeypatch.setattr(module, 'USED_IDS', set())
    client = Mock()
    client.resolve_numbers.return_value = {
        '101': {'number': '101', 'id': '11'}, '202': {'number': '202', 'id': '22'}}
    client.snapshot.side_effect = [{'scan': {'a'}, 'attachment': {'b'}, 'report': set()},
                                   {'scan': {'c'}, 'attachment': {'d'}, 'report': set()}]
    monkeypatch.setattr(module, 'MergeClient', lambda *args: client)
    with pytest.raises(pytest.skip.Exception, match='Cannot verify report'):
        module.test_merge_case('MERGE_006', SimpleNamespace(node=SimpleNamespace(user_properties=[], api_activity=[])))
    client.merge.assert_not_called()


@pytest.mark.omit_from_html_report
def test_missing_second_case_marks_worklist_as_skip_evidence(monkeypatch):
    api = make_client(monkeypatch)
    api.session.request = Mock(side_effect=[worklist({'case_number': 101, 'case_id': 11}),
                                            make_response(200, lookup_case(101, 11))])
    with pytest.raises(pytest.skip.Exception, match='202'):
        api.resolve_numbers([{'parent_case_number': 101, 'child_case_number': 202}])
    assert api.node.api_activity[0]['operation'] == 'C# Unassigned worklist lookup'
    assert api.node.api_activity[0]['skip_evidence'] is True
    assert 'skip_evidence' not in api.node.api_activity[1]


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize('outcome,expected', [
    ('passed', ['POST']), ('failed', ['POST']), ('skipped', ['POST', 'GET']),
])
def test_merge_report_shows_posts_and_unique_skip_evidence(outcome, expected):
    import swagger_report
    activity = [
        {'method': 'GET', 'url': '/setup', 'inputs': {}},
        {'method': 'POST', 'url': '/merge', 'inputs': {}},
        {'method': 'GET', 'url': '/search', 'inputs': {'case_id': 22}, 'skip_evidence': True},
        {'method': 'GET', 'url': '/search', 'inputs': {'case_id': 22}, 'skip_evidence': True},
    ]
    nodeid = f'tests/test_Merge_Case.py::test_merge_case[CHECK_{outcome}]'
    item = SimpleNamespace(path=Path('/tmp/test_Merge_Case.py'), nodeid=nodeid,
        name='test_merge_case[CHECK]', function=SimpleNamespace(__doc__=''),
        callspec=SimpleNamespace(params={}, id='CHECK'), user_properties=[], api_activity=activity,
        config=SimpleNamespace(_all_test_results=[]), get_closest_marker=lambda name: None)
    for when in ('setup', 'call', 'teardown'):
        phase = outcome if when == 'call' else 'passed'
        swagger_report._collect_all_test_result(item, SimpleNamespace(when=when, outcome=phase,
            duration=0.1, longreprtext='skip reason' if phase == 'skipped' else 'AssertionError: error' if phase == 'failed' else '',
            longrepr=('file', 1, 'Skipped: skip reason') if phase == 'skipped' else None))
    result = item.config._all_test_results[0]
    assert [entry['method'] for entry in result['api_activity']] == expected
    if outcome == 'skipped':
        assert result['api_activity'][-1]['url'] == '/search'
