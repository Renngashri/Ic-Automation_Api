"""IC-only pytest options, HTML reporting and terminal headings."""
from html import escape
from pathlib import Path

import pytest
from .ic_config import HTML_REPORT, ARTIFACTS_DIR, HTML_RESULT_COLUMNS, VIEWPORT, redact_sensitive_text
from .swagger_report import HttpCapture, collect_report, write_report


def pytest_addoption(parser):
    parser.addoption('--split-select-only', action='store_true',
                     help='Preview Split Case UI selections without issuing split POSTs.')


def pytest_configure(config):
    config._swagger_results = {}
    config.option.htmlpath = None if config.option.collectonly else str(HTML_REPORT)
    config.option.self_contained_html = True
    config.option.output = str(ARTIFACTS_DIR)


@pytest.fixture(scope='session')
def browser_context_args(browser_context_args):
    return {**browser_context_args, 'viewport': VIEWPORT}


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    result = yield
    report = result.get_result()
    if report.failed:
        report.longrepr = redact_sensitive_text(report.longreprtext)
    collect_report(item.config, report, item)


def pytest_collection_finish(session):
    analytics_tests = [
        item for item in session.items
        if 'Analytics' in item.path.parts
    ]
    if analytics_tests and len(analytics_tests) == len(session.items):
        session.config._swagger_report_path = (
            Path(HTML_REPORT).parent.parent / 'Analytics' / 'test-results' / 'report.html'
        )
        session.config.option.htmlpath = None


@pytest.hookimpl(optionalhook=True)
def pytest_html_report_title(report):
    report.title = 'DocPanel IC API Comparison Report'


@pytest.hookimpl(optionalhook=True)
def pytest_html_results_table_header(cells):
    for _, label in HTML_RESULT_COLUMNS:
        header = f'<th>{label}</th>'
        if header not in cells:
            cells.append(header)


@pytest.hookimpl(optionalhook=True)
def pytest_html_results_table_row(report, cells):
    properties = dict(report.user_properties)
    for key, _ in HTML_RESULT_COLUMNS:
        # The root reporting hook can also be active for project-root runs.
        marker = f'class="col-{key}"'
        if not any(marker in str(cell) for cell in cells):
            cells.append(f'<td {marker}>' + escape(str(properties.get(key, ''))) + '</td>')


def pytest_runtest_protocol(item):
    if item.path.name == 'test_ICmodules_API.py':
        if item.name.startswith('test_PTC_'):
            section = 'Login API'
        elif item.name.startswith('test_INS_'):
            section = 'Case instruction'
        elif item.name.startswith('test_SPLIT_'):
            section = 'Split case'
        elif item.name.startswith('test_DOC_'):
            section = 'Attachments'
        else:
            section = 'Move to RTA'
        if getattr(item.config, '_icmodules_section', None) != section:
            terminal = item.config.pluginmanager.getplugin('terminalreporter')
            if terminal:
                terminal.write_sep('=', section)
            item.config._icmodules_section = section


@pytest.fixture
def capture_swagger_http(request, monkeypatch):
    """Capture IC clients only when an integration test explicitly opts in."""
    from playwright.sync_api import APIRequestContext
    from requests.sessions import Session
    calls = []
    request.node._swagger_calls = calls
    capture = HttpCapture(calls)
    for method in ('fetch', 'get', 'post', 'put', 'patch', 'delete', 'head'):
        original = getattr(APIRequestContext, method)
        monkeypatch.setattr(APIRequestContext, method, capture.wrap(original, 'GET' if method == 'fetch' else method.upper()))
    monkeypatch.setattr(Session, 'request', capture.wrap(Session.request, 'GET', requests_style=True))


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    yield
    if not session.config.option.collectonly:
        write_report(
            getattr(session.config, '_swagger_report_path', HTML_REPORT),
            session.config._swagger_results,
        )
