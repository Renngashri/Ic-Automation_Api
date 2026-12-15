"""Offline checks for the shared IC HTML report generator."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

import swagger_report
import test_case_type

with (Path(__file__).resolve().parents[1] / 'config.json').open(encoding='utf-8') as config_file:
    CONFIG = json.load(config_file)


def _result(filename):
    return {
        'title': '<script>injection</script>',
        'method': 'GET',
        'outcome': 'passed',
        'duration': 0.1,
        'expected': 'Configured API assertions pass.',
        'actual': 'ic-token-check ic-password-check',
        'error': '',
        'responses': [],
        'properties': {},
        'nodeid': 'tests/' + filename + '::test_offline',
    }


def test_reports_redact_secrets_and_escape_html(monkeypatch):
    monkeypatch.setenv(CONFIG['DELETE_CASE_CONFIG']['token_env'], 'ic-token-check')
    monkeypatch.setenv(CONFIG['UNASSIGN_CONFIG']['ui']['password_env'], 'ic-password-check')
    output = swagger_report.render_report([_result('test_delete_case.py')])
    assert 'ic-token-check' not in output
    assert 'ic-password-check' not in output
    assert '&lt;script&gt;injection&lt;/script&gt;' in output


def test_case_type_report_captures_backend_inputs_and_responses():
    item = SimpleNamespace(_api_responses=[])
    responses = []
    for backend in ('php', 'csharp'):
        response = requests.Response()
        response.status_code = 400
        response.url = 'https://uat.example.test/api/case/123'
        response.headers['Content-Type'] = 'application/json'
        response._content = json.dumps({
            'response': {
                'error': 1,
                'message': 'Invalid case type',
                'content': [{'patient_name': 'private case detail'}],
            },
        }).encode()
        response.request = requests.Request(
            'PUT', response.url, json={'case_type': 'Urgent'}
        ).prepare()
        test_case_type.capture_case_type_response(item, response, backend)
        responses.append(item._api_responses[-1])

    output = swagger_report.render_report([{
        'title': 'CT_007 · Update with invalid case type',
        'method': 'PUT',
        'outcome': 'failed',
        'duration': 1,
        'expected': 'Reject unsupported case type.',
        'actual': 'PHP and C# response details captured.',
        'error': '',
        'executions': [],
        'responses': responses,
        'properties': {},
        'nodeid': 'tests/test_case_type.py::test_update[CT_007-php]',
    }])
    assert '&quot;case_type&quot;: &quot;Urgent&quot;' in output
    assert 'PHP · PUT' in output and 'C# · PUT' in output
    assert 'HTTP 400' in output and 'Invalid case type' in output
    assert 'private case detail' not in output


def test_feature_reports_are_separate_and_overwritten(tmp_path):
    unassign = tmp_path / CONFIG['UNASSIGN_CONFIG']['report_path']
    session = SimpleNamespace(items=[], config=SimpleNamespace(
        rootpath=tmp_path,
        option=SimpleNamespace(collectonly=False),
        _unassign_report_path=unassign,
        _unassign_items=[object()],
        _unassign_results={'unassign': _result('test_unassign_case.py')},
        _swagger_results={name: _result(name) for name in CONFIG['REPORT_CONFIG']['files']},
        getoption=lambda name: 'reports/combined.html' if name == '--swagger-html' else None,
    ))
    swagger_report.pytest_sessionfinish(session, 0)
    paths = set(session.config._written_report_paths)
    assert not (tmp_path / 'reports/combined.html').exists()
    for path in paths:
        path.write_text('old report marker')
    swagger_report.pytest_sessionfinish(session, 0)
    assert all('old report marker' not in path.read_text() for path in paths)


def test_collection_does_not_write_reports(tmp_path):
    session = SimpleNamespace(config=SimpleNamespace(option=SimpleNamespace(collectonly=True)))
    swagger_report.pytest_sessionfinish(session, 0)
    assert not list(tmp_path.iterdir())


def test_variant_failures_are_grouped_into_one_operation():
    first = _result('test_merge_case.py')
    first.update(title='POS-02 · Verify merge eligibility (eligible)', is_live=True,
                 nodeid='tests/test_merge_case.py::test_merge_eligibility[POS-02-eligible]')
    second = {**first, 'title': 'POS-02 · Verify merge eligibility (ineligible)',
              'nodeid': 'tests/test_merge_case.py::test_merge_eligibility[POS-02-ineligible]',
              'outcome': 'failed', 'error': 'Validation mismatch'}
    offline = {**first, 'title': 'Offline regression · example', 'is_live': False,
               'nodeid': 'tests/test_merge_case.py::test_internal', 'method': 'OFFLINE'}
    output = swagger_report.render_report([first, second, offline])
    assert '<b>1</b>Total' in output
    assert '<b>1</b>Failed' in output
    assert '<b>0</b>Passed' in output
    assert output.count('<article class="operation ') == 1
    assert 'Validation mismatch' in output
    assert 'Offline regression' not in output


def test_grouped_backend_skip_is_not_counted_as_pass():
    first = _result('test_case_type.py')
    first.update(title='CT_001 · Routine case type', is_live=True,
                 nodeid='tests/test_case_type.py::test_update[CT_001-php]')
    second = {**first, 'nodeid': 'tests/test_case_type.py::test_update[CT_001-csharp]',
              'outcome': 'skipped'}
    output = swagger_report.render_report([first, second])
    assert '<b>1</b>Total' in output
    assert '<b>1</b>Skipped' in output
    assert '<b>0</b>Passed' in output
