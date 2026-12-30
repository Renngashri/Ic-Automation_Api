"""Offline report grouping checks; no product API calls."""
import json
import re
from copy import deepcopy

import pytest

from swagger_report import PROJECT_ROOT, report_module, write_report
from report_layout import SUITE_FOLDERS, prepare_layout, write_workflow_report


@pytest.mark.parametrize(('nodeid', 'path', 'label'), [
    ('Analytics_test/accession_checker.py::test_search[a]', 'Analytics_test/accession_checker.py', 'Accession Checker'),
    ('Analytics_test/export_worklist.py::test_export', 'Analytics_test/export_worklist.py', 'Export Worklist'),
    ('IC_modules_API_tests/test_login_api.py::test_PTC_001', 'IC_modules_API_tests/test_login_api.py', 'Login API'),
    ('IC_modules_API_tests/test_total_rows.py::test_WR_001', 'IC_modules_API_tests/test_total_rows.py', 'Total Rows'),
    ('ORM_ORU_test/orm_workflow.py::TestWorkflow::test_send', 'ORM_ORU_test/orm_workflow.py', 'ORM Workflow'),
    ('ORM_ORU_test/oru_workflow.py::test_send', 'ORM_ORU_test/oru_workflow.py', 'ORU Workflow'),
    (r'ORM_ORU_test\case_create.py::test_create', 'ORM_ORU_test/case_create.py', 'Case Create'),
    ('IC_modules_API_tests/test_new_module.py::test_new', 'IC_modules_API_tests/test_new_module.py', 'New Module'),
])
def test_source_file_determines_report_tab(nodeid, path, label):
    assert report_module(nodeid) == {'module_path': path, 'module_name': label}


def test_report_adds_file_tabs_without_changing_test_evidence(tmp_path):
    rows = {
        'first': {'nodeid': 'Analytics_test/accession_checker.py::test_search[a]', 'name': 'test_search', 'status': 'PASSED', 'calls': [], 'properties': {'search_value_count': 1}},
        'second': {'nodeid': 'Analytics_test/export_worklist.py::test_export', 'name': 'test_export', 'status': 'FAILED', 'details': '<script>untrusted</script>'},
    }
    original = deepcopy(rows)
    timing = {'duration_seconds': 4.2}
    path = tmp_path / 'report.html'
    write_report(path, rows, timing)
    html = path.read_text()
    payload = json.loads(re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S).group(1))
    assert rows == original
    assert payload['run_timing'] == timing
    assert [row['module_name'] for row in payload['tests']] == ['Accession Checker', 'Export Worklist']
    assert payload['tests'][0]['properties'] == original['first']['properties']
    assert payload['tests'][1]['details'] == '<script>untrusted</script>'
    assert '<script>untrusted</script>' not in html
    assert 'role="tablist"' in html and 'role="tabpanel"' in html
    assert 'select id="module"' not in html


def test_empty_report_remains_renderable(tmp_path):
    path = tmp_path / 'report.html'
    write_report(path, {})
    html = path.read_text()
    assert '"tests": []' in html
    assert 'All modules' in html


def test_single_ic_result_keeps_tabs_for_every_ic_test_file(tmp_path):
    rows = {'one': {'nodeid': 'IC_modules_API_tests/test_login_api.py::test_PTC_001',
                    'name': 'test_PTC_001', 'status': 'PASSED'}}
    path = tmp_path / 'report.html'
    write_report(path, rows)
    payload = json.loads(re.search(r'<script id="data" type="application/json">(.*?)</script>', path.read_text(), re.S).group(1))
    expected = {'IC_modules_API_tests/' + file.name
                for file in (PROJECT_ROOT / 'IC_modules_API_tests').glob('*.py')
                if file.name.startswith('test_') or file.name == 'assign_case.py'}
    assert {module['module_path'] for module in payload['modules']} == expected
    assert len(payload['tests']) == 1
    assert not any(module['module_path'].endswith(('input_data.py', 'ui_login.py'))
                   for module in payload['modules'])


def test_collected_file_without_results_still_has_suite_tabs(tmp_path):
    path = tmp_path / 'report.html'
    write_report(path, {}, module_paths=[str(PROJECT_ROOT / 'IC_modules_API_tests/test_login_api.py')])
    payload = json.loads(re.search(r'<script id="data" type="application/json">(.*?)</script>', path.read_text(), re.S).group(1))
    assert payload['tests'] == []
    assert 'IC_modules_API_tests/test_login_api.py' in {module['module_path'] for module in payload['modules']}
    assert len(payload['modules']) > 1
    assert all(not module['module_path'].startswith('/') for module in payload['modules'])


def test_suite_reports_preserve_other_suites_and_survive_offline_checks(tmp_path):
    from swagger_report import write_suite_reports
    root = tmp_path / 'reports'
    def run(suite, filename):
        row = {'nodeid': suite + '/' + filename + '::test_example',
               'name': 'test_example', 'status': 'PASSED'}
        write_suite_reports(root, {'one': row})
    run('IC_modules_API_tests', 'test_login_api.py')
    ic = root / 'ic_modules_API_results/report.html'
    before = ic.read_bytes()
    run('Analytics_test', 'accession_checker.py')
    assert ic.read_bytes() == before
    analytics = root / 'Analytics_result/report.html'
    analytics_before = analytics.read_bytes()
    run('ORM_ORU_test', 'orm_workflow.py')
    orm = root / 'ORM_oru_results/report.html'
    orm_before = orm.read_bytes()
    run('report_tests', 'test_module_tabs.py')
    assert ic.read_bytes() == before
    assert analytics.read_bytes() == analytics_before
    assert orm.read_bytes() == orm_before
    assert (root.parent / '.report-checks/report.html').exists()
    assert {path.name for path in root.iterdir() if path.is_dir()} == set(SUITE_FOLDERS.values())
    index = (root / 'report.html').read_text()
    for suite in ('IC_modules_API_tests', 'Analytics_test', 'ORM_ORU_test'):
        assert 'href="' + SUITE_FOLDERS[suite] + '/report.html"' in index


def test_mixed_run_writes_only_its_own_results_into_each_suite(tmp_path):
    from swagger_report import write_suite_reports
    rows = {suite: {'nodeid': suite + '/test_example.py::test_example',
                    'status': 'PASSED', 'name': 'test_example'}
            for suite in ('IC_modules_API_tests', 'Analytics_test', 'ORM_ORU_test')}
    write_suite_reports(tmp_path, rows)
    for suite in rows:
        destination = (tmp_path.parent / '.report-checks/orm_oru.html' if suite == 'ORM_ORU_test'
                       else tmp_path / SUITE_FOLDERS[suite] / 'report.html')
        html = destination.read_text()
        data = json.loads(re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S).group(1))
        assert len(data['tests']) == 1
        assert data['tests'][0]['nodeid'].startswith(suite + '/')


def test_workflow_tabs_preserve_other_runs_and_embed_complete_reports(tmp_path):
    from html.parser import HTMLParser
    class Frames(HTMLParser):
        def __init__(self):
            super().__init__()
            self.reports = {}
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'iframe':
                self.reports[attrs['title']] = attrs['srcdoc']
    first = '<html><script>const value="<unsafe>";</script><p>ORM evidence</p></html>'
    write_workflow_report(tmp_path, 'orm', first)
    report = write_workflow_report(tmp_path, 'oru', '<html>ORU evidence</html>')
    parser = Frames()
    parser.feed(report.read_text())
    assert parser.reports['ORM report'] == first
    assert parser.reports['ORU report'] == '<html>ORU evidence</html>'
    assert 'No execution results yet' in parser.reports['Case Create report']
    assert report.read_text().count('role="tab"') == 3
    write_workflow_report(tmp_path, 'case', '<html>Case evidence</html>')
    assert 'ORM evidence' in report.read_text() and 'Case evidence' in report.read_text()


def test_migration_preserves_reports_and_imports_latest_workflow(tmp_path):
    root = tmp_path / 'test-results'
    for name in ('IC_modules_API_tests', 'Analytics_test', 'ORM_ORU_test', 'ORM_ORU', 'checks', 'artifacts'):
        (root / name).mkdir(parents=True)
        (root / name / 'evidence.txt').write_text(name)
    (root / 'ORM_ORU/orm_execution_results_old.html').write_text('<html>Previous live run</html>')
    prepare_layout(root)
    prepare_layout(root)
    write_workflow_report(root / 'ORM_oru_results')
    assert {path.name for path in root.iterdir()} == set(SUITE_FOLDERS.values())
    assert (root / 'ic_modules_API_results/evidence.txt').read_text() == 'IC_modules_API_tests'
    assert (root / 'Analytics_result/evidence.txt').read_text() == 'Analytics_test'
    assert 'Previous live run' in (root / 'ORM_oru_results/report.html').read_text()
    assert (root / 'ORM_oru_results/history/orm_execution_results_old.html').read_text() == '<html>Previous live run</html>'
    assert {p.name for p in (root / 'ORM_oru_results').glob('*.html')} == {'report.html'}
    assert len(list((root / 'ORM_oru_results').glob('evidence*.txt'))) == 2
    assert (tmp_path / '.report-checks/evidence.txt').read_text() == 'checks'


def test_combined_run_populates_each_tab_with_its_own_api_evidence(tmp_path):
    from case_create import write_results_html
    calls = [{'method': 'POST', 'url': 'https://example.test/' + endpoint,
              'status_code': 200, 'json_payload': {'stage_input': marker},
              'response_text': {'message': marker}, 'elapsed_seconds': 0.1}
             for endpoint, marker in [('case/create-case', 'CASE_EVIDENCE'),
                                      ('case/hl7_request', 'ORM_EVIDENCE'),
                                      ('api/v1/post_report', 'ORU_EVIDENCE')]]
    row = {'Case Number': 'TEST-1', 'Case Mode': 'Create', 'Order Type': 'Before',
           'ORU Type': 'After', 'Execution Status': 'PASS', '_api_calls': calls,
           '_stage_status': {'case': 'PASS', 'orm': 'ACCEPTED', 'oru': 'ACCEPTED'},
           'ORM Field Validation': 'Successfully updated', 'ORU Display Name Validation': 'Successfully updated'}
    write_results_html([row], str(tmp_path / 'history/orm_execution_results_test.html'))
    for stage, marker in [('case', 'CASE_EVIDENCE'), ('orm', 'ORM_EVIDENCE'), ('oru', 'ORU_EVIDENCE')]:
        html = (tmp_path / 'history' / (stage + '_latest.html')).read_text()
        assert marker in html
        assert all(other not in html for other in ('CASE_EVIDENCE', 'ORM_EVIDENCE', 'ORU_EVIDENCE') if other != marker)
        assert 'data-status="PASS"' in html
    assert (tmp_path / 'report.html').read_text().count('role="tab"') == 3


def test_stage_outcomes_preserve_success_when_another_stage_fails():
    from case_create import stage_results
    row = {'Case Mode': 'Create', 'Order Type': 'Before', 'ORU Type': 'After',
           'Execution Status': 'FAIL', 'Error Details': 'ORU failed',
           '_stage_status': {'case': 'PASS', 'orm': 'ACCEPTED', 'oru': 'FAIL'},
           '_stage_errors': {'oru': 'Report rejected'}, 'ORM Field Validation': 'Successfully updated',
           'Dashboard Validation': 'PASS', 'ORU Display Name Validation': 'Not checked'}
    assert stage_results([row], 'case')[0]['Execution Status'] == 'PASS'
    assert stage_results([row], 'orm')[0]['Execution Status'] == 'PASS'
    assert stage_results([row], 'orm')[0]['Error Details'] == ''
    assert stage_results([row], 'oru')[0]['Execution Status'] == 'FAIL'
    assert stage_results([row], 'oru')[0]['Error Details'] == 'Report rejected'


def test_disabled_stage_clears_old_evidence_in_latest_report(tmp_path):
    from case_create import write_results_html
    write_workflow_report(tmp_path, 'oru', '<html>STALE_ORU_EVIDENCE</html>')
    row = {'Case Mode': 'Existing', 'Order Type': 'Before', 'ORU Type': 'No ORU',
           'Execution Status': 'FAIL', '_stage_status': {'case': 'SKIPPED', 'orm': 'FAIL', 'oru': 'SKIPPED'}}
    write_results_html([row], str(tmp_path / 'history/orm_execution_results_test.html'))
    html = (tmp_path / 'history/oru_latest.html').read_text()
    assert 'data-status="SKIPPED"' in html
    assert 'STALE_ORU_EVIDENCE' not in (tmp_path / 'report.html').read_text()


def test_unvalidated_submission_and_unreached_stage_are_not_marked_passed():
    from case_create import stage_results
    row = {'Case Mode': 'Create', 'Order Type': 'Before', 'ORU Type': 'After',
           'Execution Status': 'FAIL', '_stage_status': {'case': 'FAIL', 'orm': 'ACCEPTED', 'oru': 'NOT RUN'},
           'ORM Field Validation': 'Not checked (workflow failed earlier)'}
    assert stage_results([row], 'orm')[0]['Execution Status'] == 'ACCEPTED'
    assert stage_results([row], 'oru')[0]['Execution Status'] == 'NOT RUN'


@pytest.mark.parametrize('status', [200, 500])
def test_export_response_survives_capture_and_report_collection(tmp_path, monkeypatch, status):
    from pathlib import Path
    from types import SimpleNamespace
    import requests
    from requests.sessions import Session
    from swagger_report import capture_swagger_http, collect_report

    monkeypatch.setenv('REPORT_TEST_TOKEN', 'TEST_SECRET_TO_REDACT')
    response = SimpleNamespace(status_code=status, headers={'content-type': 'application/json'},
                               text=json.dumps({'content': [{'case_number': 'CASE-TEST'}],
                                                'token': 'TEST_SECRET_TO_REDACT'}))
    monkeypatch.setattr(Session, 'request', lambda *args, **kwargs: response)
    name = 'test_export_worklist[completed]'
    nodeid = 'Analytics_test/export_worklist.py::' + name
    item = SimpleNamespace(path=Path('Analytics_test/export_worklist.py'), name=name)
    capture_swagger_http.__wrapped__(SimpleNamespace(node=item), monkeypatch)
    assert requests.get('https://example.invalid/imaging_center/completed/1',
                        params={'from_date': '12/16/2026'}, headers={'Authorization': 'Bearer TEST_SECRET_TO_REDACT'}) is response
    report = SimpleNamespace(nodeid=nodeid, failed=status != 200, skipped=False, when='call',
                             duration=0.1, sections=[], longrepr='failure', longreprtext='failure',
                             extras=[], user_properties=[('dashboard_total_case_count', 1)])
    config = SimpleNamespace(_swagger_results={})
    collect_report(config, report, item)
    row = config._swagger_results[nodeid]
    assert row['name'] == name
    call = row['calls'][0]
    assert call['status'] == status
    assert call['params'] == {'from_date': '12/16/2026'}
    assert call['response']['content'] == [{'case_number': 'CASE-TEST'}]
    assert call['response']['token'] == '[REDACTED]'
    assert row['status'] == ('PASSED' if status == 200 else 'FAILED')
    path = tmp_path / 'report.html'
    write_report(path, config._swagger_results)
    html = path.read_text()
    assert 'CASE-TEST' in html and 'TEST_SECRET_TO_REDACT' not in html


def test_export_helper_checks_do_not_clutter_live_report():
    from pathlib import Path
    from types import SimpleNamespace
    from swagger_report import collect_report
    config = SimpleNamespace(_swagger_results={})
    item = SimpleNamespace(path=Path('Analytics_test/export_worklist.py'),
                           name='test_worklist_records_count_empty_and_populated_responses')
    collect_report(config, SimpleNamespace(), item)
    assert config._swagger_results == {}


def test_export_summary_includes_zero_counts_and_does_not_invent_failed_counts(tmp_path):
    from swagger_report import export_dashboard_summary
    rows = {}
    for dashboard, status, counts in [('completed', 'PASSED', {'completed': 12}),
                                       ('onhold', 'PASSED', {'onhold': 0}),
                                       ('unassigned', 'FAILED', {})]:
        rows[dashboard] = {'nodeid': 'Analytics_test/export_worklist.py::test_export_worklist[' + dashboard + ']',
                           'status': status, 'properties': {'dashboard_case_counts': counts}}
    rows['helper'] = {'nodeid': 'Analytics_test/export_worklist.py::test_export_worklist_date_presets[today]',
                      'status': 'PASSED', 'properties': {}}
    rows['search'] = {'nodeid': 'Analytics_test/accession_checker.py::test_search', 'status': 'PASSED',
                      'properties': {'dashboard_case_counts': {'completed': 999}}}
    summary = export_dashboard_summary(rows)
    assert summary['total_exported_rows'] == 12
    assert summary['dashboards'] == [
        {'dashboard': 'completed', 'case_count': 12, 'status': 'PASSED'},
        {'dashboard': 'onhold', 'case_count': 0, 'status': 'PASSED'},
        {'dashboard': 'unassigned', 'case_count': None, 'status': 'FAILED'},
    ]
    path = tmp_path / 'report.html'
    write_report(path, rows)
    html = path.read_text()
    payload = json.loads(re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S).group(1))
    assert payload['export_summary'] == summary
    assert 'id="export-summary"' in html


def test_sequential_ic_runs_keep_previous_modules_and_exact_history(tmp_path):
    from swagger_report import write_suite_reports
    root = tmp_path / 'results'
    def run(filename, status):
        nodeid = 'IC_modules_API_tests/' + filename + '::test_example'
        row = {'nodeid': nodeid, 'name': 'test_example', 'status': status,
               'properties': {'case_number': '123'}}
        write_suite_reports(root, {'current': row}, {'start_ist': status})
        return row
    first = run('assign_case.py', 'FAILED')
    destination = root / 'ic_modules_API_results/report.html'
    original = destination.read_bytes()
    second = run('test_addtime.py', 'SKIPPED')
    def payload():
        return json.loads(re.search(r'<script id="data" type="application/json">(.*?)</script>', destination.read_text(), re.S).group(1))
    tests = {row['nodeid']: row for row in payload()['tests']}
    assert tests[first['nodeid']]['status'] == 'FAILED'
    assert tests[second['nodeid']]['status'] == 'SKIPPED'
    history = destination.parent / 'history'
    assert original in [path.read_bytes() for path in history.glob('previous_*.html')]
    assert len(list(history.glob('run_*.html'))) == 2
    run('assign_case.py', 'PASSED')
    tests = {row['nodeid']: row for row in payload()['tests']}
    assert len(tests) == 2
    assert tests[first['nodeid']]['status'] == 'PASSED'
    assert tests[second['nodeid']]['status'] == 'SKIPPED'
    assert len(list(history.glob('run_*.html'))) == 3
    assert tests[first['nodeid']]['properties']['execution_started_ist'] == 'PASSED'
    assert tests[second['nodeid']]['properties']['execution_started_ist'] == 'SKIPPED'


def test_legacy_ic_report_preserved_even_without_embedded_results(tmp_path):
    from swagger_report import write_suite_reports
    destination = tmp_path / 'ic_modules_API_results/report.html'
    destination.parent.mkdir()
    original = '<html>Old report without embedded data</html>'
    destination.write_text(original)
    row = {'nodeid': 'IC_modules_API_tests/assign_case.py::test_example',
           'name': 'test_example', 'status': 'PASSED'}
    write_suite_reports(tmp_path, {'current': row})
    assert original in [path.read_text() for path in (destination.parent / 'history').glob('previous_*.html')]
