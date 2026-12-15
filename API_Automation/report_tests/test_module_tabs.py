"""Offline report grouping checks; no product API calls."""
import json
import re
from copy import deepcopy

import pytest

from swagger_report import report_module, write_report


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
