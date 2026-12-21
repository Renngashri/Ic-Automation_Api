"""Offline checks for the configured C# merge runner."""
import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

spec = importlib.util.spec_from_file_location('configured_merge', Path(__file__).resolve().parents[1] / 'test_merge_case.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
pytestmark = pytest.mark.omit_from_html_report


def response(status, body):
    result = requests.Response()
    result.status_code = status
    result.headers['Content-Type'] = 'application/json'
    result._content = json.dumps(body).encode()
    return result


def test_lookup_uses_case_number_from_worklist_and_id_from_detail(monkeypatch):
    monkeypatch.setenv('UAT_API_TOKEN', 'offline-token')
    monkeypatch.setenv('UAT_DELETE_CSHARP_BASE_URL', 'https://analytics.example')
    api = module.MergeClient(SimpleNamespace(), 'MERGE_001')
    rows = [{'case_id': 11, 'case_number': 101}, {'case_id': 22, 'case_number': 202}]
    details = [{'data': {'case': {'case_id': row['case_id'], 'case_number': row['case_number'], 'img_center_id': 4110, 'case_status': 'unassigned'}}} for row in rows]
    api.session.request = Mock(side_effect=[response(200, {'content': rows, 'response': {'error': 0}}), *(response(200, body) for body in details)])
    result = api.resolve_numbers([{'parent_case_number': '101', 'child_case_number': '202'}])
    assert result['101']['id'] == '11' and result['202']['id'] == '22'
    assert result['101']['center_id'] == '4110'
    assert api.session.request.call_args_list[1].args[1].endswith('/case/11')
    assert api.node.api_activity == []
    assert 'offline-token' not in str(api.node.api_activity)


def test_missing_case_skips_and_php_backend_is_rejected(monkeypatch):
    monkeypatch.setenv('UAT_API_TOKEN', 'offline-token')
    monkeypatch.setenv('UAT_DELETE_CSHARP_BASE_URL', 'https://php.example/r4r-marketplace-api/public')
    with pytest.raises(AssertionError, match='PHP API'):
        module.MergeClient(SimpleNamespace(), 'MERGE_001')
    monkeypatch.setenv('UAT_DELETE_CSHARP_BASE_URL', 'https://analytics.example')
    api = module.MergeClient(SimpleNamespace(), 'MERGE_001')
    api.session.request = Mock(return_value=response(200, {'content': [], 'response': {'error': 0}}))
    with pytest.raises(pytest.skip.Exception, match=r'101, 202.*not found among 0'):
        api.resolve_numbers([{'parent_case_number': '101', 'child_case_number': '202'}])
    assert api.session.request.call_count == 1
    assert api.node.api_activity == []


def test_exact_payload_and_actual_response_are_reported(monkeypatch):
    monkeypatch.setenv('UAT_API_TOKEN', 'offline-token')
    monkeypatch.setenv('UAT_DELETE_CSHARP_BASE_URL', 'https://analytics.example')
    node = SimpleNamespace()
    api = module.MergeClient(node, 'MERGE_002')
    api.session.request = Mock(return_value=response(200, {'response': {'error': 0, 'message': 'Success'}}))
    parent, child = {'number': '101', 'id': '11'}, {'number': '202', 'id': '22'}
    api.merge(parent, child, module.options())
    request = api.session.request.call_args
    assert request.args[1].endswith('/case/merge/11')
    assert request.kwargs['json'] == {'MergeCaseInfo': [{'CaseId': '22', 'Scan': True, 'Attachment': True, 'Collaboration': False, 'Report': True, 'Delete': False}]}
    assert 'Success' in node.api_activity[0]['response_message']
    assert node.api_activity[0]['inputs']['child_case_id'] == '22'


@pytest.mark.parametrize('scenario', ['MERGE_001', 'MERGE_002'])
def test_search_reports_only_message_for_merge_001(monkeypatch, scenario):
    monkeypatch.setenv('UAT_API_TOKEN', 'offline-token')
    monkeypatch.setenv('UAT_DELETE_CSHARP_BASE_URL', 'https://analytics.example')
    node = SimpleNamespace()
    api = module.MergeClient(node, scenario)
    api.session.request = Mock(return_value=response(200, {'response': {'error': 0, 'message': 'Success'}, 'Casedetail': [{'CaseId': 22, 'CaseNumber': 202}]}))
    api.search({'id': '11', 'number': '101', 'center_id': '4110'}, {'id': '22', 'number': '202', 'center_id': '4110'})
    if scenario == 'MERGE_001':
        assert node.api_activity[0]['message_only'] is True
        assert node.api_activity[0]['response_message'] == 'Success'
        assert 'response_body' not in node.api_activity[0]
    else:
        assert node.api_activity == []


def test_http_200_success_cannot_pass_as_rejection():
    with pytest.raises(AssertionError, match='did not contain a C# application error'):
        module.rejected(response(200, {'response': {'error': 0}}), 'MERGE_004')
    module.rejected(response(200, {'response': {'error': 1}}), 'MERGE_004')


def test_artifact_verification_catches_missing_and_disabled_data():
    before = {'scan': {'p'}, 'attachment': {'a'}, 'report': {'r'}}
    child = {'scan': {'c'}, 'attachment': {'b'}, 'report': {'s'}}
    selected = module.options(report=False)
    after = {'scan': {'p', 'c'}, 'attachment': {'a', 'b'}, 'report': {'r'}}
    module.verify_artifacts(before, child, after, selected, 'MERGE_003')
    after['report'].add('s')
    with pytest.raises(AssertionError, match='report artifacts'):
        module.verify_artifacts(before, child, after, selected, 'MERGE_003')


def test_missing_artifact_skips_before_mutation():
    before = {'scan': set(), 'attachment': set(), 'report': set()}
    with pytest.raises(pytest.skip.Exception, match='no merge was sent'):
        module.require_verifiable(before, before, module.options(), 'MERGE_002')


def test_configured_scenarios_are_sequential():
    assert list(module.CASES) == [f'MERGE_{i:03}' for i in range(1, 6)]
    for key, case in module.CASES.items():
        assert case['description'].startswith(key) and case['notes'].startswith(key)


@pytest.mark.parametrize('scenario', ['MERGE_004', 'MERGE_005'])
def test_negative_cases_check_original_parent_and_child(monkeypatch, scenario):
    module.USED_IDS.clear()
    monkeypatch.setitem(module.CASES[scenario], 'pairs', [{'parent_case_number': '101', 'child_case_number': '202'}])
    parent, child = {'number': '101', 'id': '11'}, {'number': '202', 'id': '22'}
    original = {'scan': {'s'}, 'attachment': set(), 'report': set(), 'status': {'case_status': 'unassigned'}}
    api = Mock()
    api.resolve_numbers.return_value = {'101': parent, '202': child}
    api.snapshot.side_effect = lambda *a, **k: copy.deepcopy(original)
    api.merge.return_value = response(400, {'response': {'error': 1}})
    monkeypatch.setattr(module, 'MergeClient', lambda *a: api)
    module.test_configured_merge(scenario, SimpleNamespace(node=SimpleNamespace(user_properties=[])))
    assert api.merge.call_count == (3 if scenario == 'MERGE_004' else 1)
    assert api.snapshot.call_count == 2 + 2 * api.merge.call_count
    if scenario == 'MERGE_004':
        assert all(call.kwargs['show'] is False for call in api.snapshot.call_args_list)
    if scenario == 'MERGE_005':
        assert api.merge.call_args.kwargs['payload'] == {}


@pytest.mark.parametrize('scenario', ['MERGE_002', 'MERGE_003'])
def test_positive_scenarios_use_one_csharp_merge_and_verify_categories(monkeypatch, scenario):
    module.USED_IDS.clear()
    monkeypatch.setitem(module.CASES[scenario], 'pairs', [{'parent_case_number': '101', 'child_case_number': '202'}])
    parent, child = {'number': '101', 'id': '11'}, {'number': '202', 'id': '22'}
    p = {'scan': {'p'}, 'attachment': {'a'}, 'report': {'r'}, 'status': {'case_status': 'unassigned'}}
    c = {'scan': {'c'}, 'attachment': {'b'}, 'report': {'s'}, 'status': {'case_status': 'unassigned'}}
    after = {'scan': {'p', 'c'}, 'attachment': {'a', 'b'}, 'report': {'r', 's'} if scenario == 'MERGE_002' else {'r'}, 'status': p['status']}
    api = Mock()
    api.resolve_numbers.return_value = {'101': parent, '202': child}
    api.snapshot.side_effect = [p, c, after] + ([c] if scenario == 'MERGE_003' else [])
    api.merge.return_value = response(200, {'response': {'error': 0}})
    monkeypatch.setattr(module, 'MergeClient', lambda *a: api)
    module.test_configured_merge(scenario, SimpleNamespace(node=SimpleNamespace(user_properties=[])))
    assert api.merge.call_count == 1
    assert api.merge.call_args.args[2]['report'] is (scenario == 'MERGE_002')
    assert api.merge.call_args.args[2]['collaboration'] is False
