"""Standalone Swagger-style pytest report and redacted HTTP evidence capture."""
import json
import os
import shlex
import sys
import time
import re
import threading
from datetime import datetime, timedelta, timezone
from functools import wraps
from html import escape
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent
SUITE_DIRECTORIES = (
    PROJECT_ROOT / "IC_modules_API_tests",
    PROJECT_ROOT / "Analytics_test",
    PROJECT_ROOT / "ORM_ORU_test",
)
sys.path[:0] = [str(PROJECT_ROOT), *(str(path) for path in SUITE_DIRECTORIES)]
from report_layout import SUITE_FOLDERS, atomic_text, prepare_layout, write_workflow_report

if __package__:
    from .settings_loader import redact_sensitive_text
    from .settings_loader import (
        ARTIFACTS_DIR,
        HTML_REPORT,
        HTML_RESULT_COLUMNS,
        VIEWPORT,
    )
else:
    from settings_loader import redact_sensitive_text
    from settings_loader import (
        ARTIFACTS_DIR,
        HTML_REPORT,
        HTML_RESULT_COLUMNS,
        VIEWPORT,
    )

LIMIT = 20000
IST = timezone(timedelta(hours=5, minutes=30))


def pytest_collect_file(file_path, parent):
    """Include standalone suite modules that do not use pytest's test_ prefix."""
    collectable_modules = {
        "assign_case.py",
        "accession_checker.py",
        "export_worklist.py",
        "case_create.py",
        "orm_workflow.py",
        "oru_workflow.py",
    }
    # Pytest already collects explicitly requested Python files, regardless of
    # their name. Add our collector only during directory discovery.
    if file_path.name in collectable_modules and not parent.session.isinitpath(file_path):
        return pytest.Module.from_parent(parent, path=file_path)


def pytest_configure(config):
    config._swagger_results = {}
    config.option.htmlpath = None
    config.option.self_contained_html = True
    args = [str(arg).replace('\\', '/') for arg in config.args]
    suite = next((name for name in SUITE_FOLDERS if any(name in arg for arg in args)), None)
    config.option.output = str(
        Path(HTML_REPORT).parent / SUITE_FOLDERS[suite] / ('history/artifacts' if suite == 'ORM_ORU_test' else 'artifacts')
        if suite else PROJECT_ROOT / '.report-checks' / 'artifacts'
    )


def pytest_sessionstart(session):
    session.config._swagger_run_started = start_run_timing()


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    return {**browser_context_args, "viewport": VIEWPORT}


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    result = yield
    report = result.get_result()
    if report.failed:
        report.longrepr = redact_sensitive_text(report.longreprtext)
    collect_report(item.config, report, item)


def pytest_collection_finish(session):
    session.config._swagger_module_paths = [str(item.path) for item in session.items]


@pytest.hookimpl(optionalhook=True)
def pytest_html_report_title(report):
    report.title = "DocPanel IC API Comparison Report"


@pytest.hookimpl(optionalhook=True)
def pytest_html_results_summary(prefix, summary, postfix, session):
    started = getattr(session.config, "_swagger_run_started", None)
    if started is None:
        return
    run_timing = finish_run_timing(session, started)
    session.config._swagger_run_timing = run_timing
    rows = (
        ("Start (IST)", run_timing["start_ist"]),
        ("End (IST)", run_timing["end_ist"]),
        ("Total run duration", "{} seconds".format(run_timing["duration_seconds"])),
        (
            "Sum of request durations",
            "{} seconds".format(run_timing["request_duration_seconds"]),
        ),
    )
    cells = "".join(
        "<tr><th>{}</th><td>{}</td></tr>".format(escape(label), escape(value))
        for label, value in rows
    )
    prefix.append(
        "<h2>Overall Run Timing</h2><table><tbody>{}</tbody></table>".format(cells)
    )


@pytest.hookimpl(optionalhook=True)
def pytest_html_results_table_header(cells):
    for _, label in HTML_RESULT_COLUMNS:
        header = "<th>{}</th>".format(label)
        if header not in cells:
            cells.append(header)


@pytest.hookimpl(optionalhook=True)
def pytest_html_results_table_row(report, cells):
    properties = dict(getattr(report, "user_properties", ()))
    for key, _ in HTML_RESULT_COLUMNS:
        marker = 'class="col-{}"'.format(key)
        if not any(marker in str(cell) for cell in cells):
            cells.append(
                '<td {}>{}</td>'.format(
                    marker, escape(str(properties.get(key, "")))
                )
            )


def pytest_runtest_protocol(item):
    if item.name.split("[", 1)[0].startswith(("test_PTC_", "test_RTA_", "test_INS_", "test_DOC_")):
        if item.name.startswith("test_PTC_"):
            section = "Login API"
        elif item.name.startswith("test_INS_"):
            section = "Case instruction"
        elif item.name.startswith("test_DOC_"):
            section = "Attachments"
        else:
            section = "Move to RTA"
        if getattr(item.config, "_icmodules_section", None) != section:
            terminal = item.config.pluginmanager.getplugin("terminalreporter")
            if terminal:
                terminal.write_sep("=", section)
            item.config._icmodules_section = section


@pytest.fixture
def capture_swagger_http(request, monkeypatch):
    """Capture opt-in HTTP evidence; accession search builds its own response view."""
    from requests.sessions import Session

    calls = []
    request.node._swagger_calls = calls
    is_analytics = "Analytics_test" in request.node.path.parts
    is_export = is_analytics and request.node.path.name == 'export_worklist.py'
    capture = HttpCapture(calls, metadata_only=is_analytics and not is_export)
    if not is_analytics:
        from playwright.sync_api import APIRequestContext

        for method in ("fetch", "get", "post", "put", "patch", "delete", "head"):
            original = getattr(APIRequestContext, method)
            monkeypatch.setattr(
                APIRequestContext,
                method,
                capture.wrap(
                    original,
                    "GET" if method == "fetch" else method.upper(),
                ),
            )
    monkeypatch.setattr(
        Session,
        "request",
        capture.wrap(Session.request, "GET", requests_style=True),
    )


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    yield
    if not session.config.option.collectonly:
        run_timing = getattr(session.config, "_swagger_run_timing", None)
        if run_timing is None:
            run_timing = finish_run_timing(
                session, session.config._swagger_run_started
            )
        write_suite_reports(
            Path(HTML_REPORT).parent,
            session.config._swagger_results,
            run_timing,
            module_paths=getattr(session.config, "_swagger_module_paths", ()),
        )


def start_run_timing():
    return {
        'start': datetime.now(IST),
        'start_monotonic': monotonic(),
    }


def finish_run_timing(session, started):
    end_monotonic = monotonic()
    request_seconds = sum(
        call.get('seconds', 0)
        for item in session.items
        for call in getattr(item, '_swagger_calls', [])
        if isinstance(call.get('seconds'), (int, float)) and call.get('seconds') >= 0
    )
    return {
        'start_ist': started['start'].isoformat(timespec='milliseconds'),
        'end_ist': datetime.now(IST).isoformat(timespec='milliseconds'),
        'duration_seconds': round(end_monotonic - started['start_monotonic'], 3),
        'request_duration_seconds': round(request_seconds, 3),
    }

_ANALYTICS_REPORT_HIDDEN_TESTS = {
    'test_successful_auth_status_is_accepted',
    'test_analytics_report_keeps_search_and_response_values',
    'test_offline_tests_do_not_patch_clients',
    'test_explicit_capture_records_requests_without_importing_playwright',
    'test_live_analytics_test_requests_capture',
}


def secret_key(key):
    key = str(key).lower()
    return key in {'code', 'code_verifier', 'nonce', 'state', '_csrf', 'authorization', 'cookie', 'set-cookie'} or any(
        word in key for word in ('password', 'token', 'secret', 'accesskey', 'verifier'))


def clean(value):
    # Read the configured secrets once per captured body, not once per JSON field.
    text = redact_sensitive_text(json.dumps(value, ensure_ascii=False, default=str))
    return _clean(json.loads(text))


def _clean(value):
    if isinstance(value, dict):
        return {str(key): '[REDACTED]' if secret_key(key) else _clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return re.sub(r'(?i)(["\'](?:[\w-]*token[\w-]*|password|code_verifier|authorization)["\']\s*:\s*["\'])[^"\']*', r'\1[REDACTED]', value)
        return _clean(parsed) if isinstance(parsed, (dict, list)) else value
    return value


def safe_url(url):
    parts = urlsplit(str(url))
    query = [(key, '[REDACTED]' if secret_key(key) else redact_sensitive_text(value))
             for key, value in parse_qsl(parts.query, keep_blank_values=True)]
    # Strip any userinfo in an explicitly supplied URL.
    host = parts.netloc.rsplit('@', 1)[-1]
    return urlunsplit((parts.scheme, host, parts.path, urlencode(query), ''))


def bounded(value):
    value = clean(value)
    rendered = json.dumps(value, ensure_ascii=False, default=str)
    return value if len(rendered) <= LIMIT else {'truncated': True, 'preview': rendered[:LIMIT], 'characters': len(rendered)}


def curl_command(call):
    """Render a redacted cURL reproduction command for a captured request."""
    method = call.get('method', 'GET')
    url = call.get('url', '')
    params = call.get('params')
    if isinstance(params, dict) and params and not params.get('truncated'):
        parts = urlsplit(url)
        query = parse_qsl(parts.query, keep_blank_values=True)
        query.extend(
            (key, value)
            for key, values in params.items()
            for value in (values if isinstance(values, (list, tuple)) else [values])
            if value is not None
        )
        url = urlunsplit(parts._replace(query=urlencode(query)))

    command = ['curl', '--request', str(method), '--url', url]
    command.extend((
        '--header',
        'Authorization: Bearer <YOUR_TOKEN>',
        '--header',
        'Accept: application/json',
    ))
    content_type = call.get('request_content_type')
    request = call.get('request')
    if content_type:
        command.extend(('--header', 'Content-Type: ' + str(content_type)))
    if request is not None:
        if isinstance(request, dict) and request.get('truncated'):
            return '[Request body omitted because it exceeded the report size limit]'
        if isinstance(request, (dict, list)):
            request = json.dumps(request, ensure_ascii=False, separators=(',', ':'))
            if not content_type:
                command.extend(('--header', 'Content-Type: application/json'))
        command.extend(('--data-raw', str(request)))
    return ' \\\n  '.join(shlex.quote(part) for part in command)


class HttpCapture:
    def __init__(self, calls, *, metadata_only=False):
        self.calls = calls
        self.metadata_only = metadata_only
        self.local = threading.local()
        self.lock = threading.Lock()

    def wrap(self, function, verb, requests_style=False):
        @wraps(function)
        def wrapped(instance, *args, **kwargs):
            if getattr(self.local, 'active', False):
                return function(instance, *args, **kwargs)
            method = (kwargs.get('method') or (args[0] if requests_style and args else verb)).upper()
            url = kwargs.get('url') or kwargs.get('url_or_request') or (args[1] if requests_style and len(args) > 1 else args[0] if args and not requests_style else '')
            if not isinstance(url, str):
                url = getattr(url, 'url', '')
            payload = kwargs.get('json', kwargs.get('data', kwargs.get('form', kwargs.get('multipart'))))
            headers = kwargs.get('headers') or {}
            request_content_type = next(
                (value for key, value in headers.items()
                 if str(key).lower() == 'content-type'),
                None,
            ) if hasattr(headers, 'items') else None
            record = {'method': method, 'url': safe_url(url), 'params': bounded(kwargs.get('params')),
                      'request': bounded(payload), 'request_content_type': request_content_type,
                      'status': None, 'response': None} if not self.metadata_only else {
                          'method': method if method in {'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'} else 'HTTP',
                          'url': '[Endpoint omitted]', 'params': None,
                          'request': '[Request body omitted]', 'request_content_type': None,
                          'status': None,
                          'response': '[Response body omitted]'}
            with self.lock:
                self.calls.append(record)
            started = monotonic()
            self.local.active = True
            try:
                response = function(instance, *args, **kwargs)
                status = getattr(response, 'status', getattr(response, 'status_code', None))
                record['status'] = status if type(status) is int and 100 <= status <= 599 else None
                if self.metadata_only:
                    return response
                try:
                    media = response.headers.get('content-type', '').lower()
                    record['content_type'] = media
                    if any(kind in media for kind in ('json', 'text', 'xml')) or not media:
                        text = response.text() if callable(response.text) else response.text
                        record['response'] = clean(text)
                    else:
                        record['response'] = '[Binary body omitted]'
                except Exception as exc:
                    record['response'] = '[Body capture unavailable: ' + type(exc).__name__ + ']'
                return response
            except BaseException as exc:
                # Do not retain exception URLs, which can contain query credentials.
                record['error'] = 'Request failed' if self.metadata_only else type(exc).__name__
                raise
            finally:
                record['seconds'] = round(monotonic() - started, 3)
                self.local.active = False
        return wrapped


def sanitize_analytics_report(report):
    """Exclude free text, captured output and identifiers before pytest renders them."""
    if report.failed:
        report.longrepr = 'Analytics validation failed; sensitive diagnostics omitted.'
    elif report.skipped:
        report.longrepr = ('analytics', 0, 'Skipped: Analytics test skipped; details omitted.')
    report.sections[:] = []
    allowed_counts = {'search_value_count', 'dashboard_total_case_count',
                      'domain_total_case_count', 'orm_fallback_result_count', 'no_dicom_result_count'}
    allowed_values = {
        'dashboard_case_counts',
        'dashboard_case_records',
        'search_values',
        'search_payload',
        'orm_fallback_values',
        'orm_fallback_payload',
        'no_dicom_records',
    }
    report.user_properties[:] = [(key, value) for key, value in report.user_properties
                                 if (key in allowed_counts and type(value) is int and value >= 0)
                                 or key in allowed_values]
    report.extras = []


def collect_report(config, report, item):
    private = 'Analytics_test' in item.path.parts
    is_export = private and item.path.name == 'export_worklist.py'
    if is_export and item.name.split('[', 1)[0] != 'test_export_worklist':
        return
    if private and item.name.split('[', 1)[0] in _ANALYTICS_REPORT_HIDDEN_TESTS:
        return
    if private:
        sanitize_analytics_report(report)
    rows = config._swagger_results
    row = rows.setdefault(report.nodeid, {'name': item.name, 'nodeid': report.nodeid,
                                         'status': 'SKIPPED', 'seconds': 0, 'properties': {},
                                         'calls': getattr(item, '_swagger_calls', []), 'images': [], 'details': ''})
    row['seconds'] += report.duration
    row['properties'].update({str(key): bounded(value) for key, value in report.user_properties})
    row['calls'] = getattr(item, '_swagger_calls', [])
    if private:
        row['name'] = item.name if is_export else item.name.split('[', 1)[0]
        row['properties'] = {
            str(key): clean(value)
            for key, value in report.user_properties
        }
        row['images'] = []
        properties = row['properties']
        dashboard_case_records = properties.get('dashboard_case_records', {})
        if isinstance(dashboard_case_records, dict) and dashboard_case_records:
            captured_calls = getattr(item, '_swagger_calls', [])
            calls = []
            for index, (dashboard, records) in enumerate(dashboard_case_records.items()):
                captured = captured_calls[index] if index < len(captured_calls) else {}
                calls.append({
                    'method': captured.get('method', 'POST'),
                    'url': '/analytics/' + str(dashboard),
                    'request': properties.get('search_payload'),
                    'status': captured.get('status'),
                    'response': {'case_count': len(records), 'cases': records},
                    'seconds': captured.get('seconds', 0),
                })
            no_dicom_records = properties.get('no_dicom_records', [])
            if no_dicom_records or properties.get('orm_fallback_payload'):
                captured_index = len(dashboard_case_records)
                captured = (
                    captured_calls[captured_index]
                    if captured_index < len(captured_calls) else {}
                )
                calls.append({
                    'method': captured.get('method', 'POST'),
                    'url': '/orm/messages/fallback',
                    'request': properties.get('orm_fallback_payload'),
                    'status': captured.get('status'),
                    'response': {
                        'no_dicom_count': len(no_dicom_records),
                        'cases': no_dicom_records,
                    },
                    'seconds': captured.get('seconds', 0),
                })
            row['calls'] = calls
        elif is_export:
            # The export API returns the worklist itself. Preserve redacted
            # request/response evidence instead of reducing it to timing data.
            row['calls'] = clean(row['calls'])
        else:
            row['calls'] = [
                {key: call[key] for key in ('method', 'status', 'seconds') if key in call}
                for call in row['calls']
            ]
    if report.failed:
        row['status'] = 'FAILED' if report.when == 'call' else 'ERROR'
        row['details'] = clean(report.longreprtext)
        if not private:
            commands = [
                curl_command(call)
                for call in row['calls']
                if call.get('url') and not str(call.get('url')).startswith('[')
            ]
            if commands:
                row['properties']['cURL reproduction (credentials redacted)'] = (
                    '\n\n'.join(commands)
                )
    elif row['status'] not in ('FAILED', 'ERROR'):
        if report.skipped:
            row['status'] = 'SKIPPED'
            reason = report.longrepr[2] if isinstance(report.longrepr, tuple) and len(report.longrepr) == 3 else str(report.longrepr)
            row['details'] = clean(reason)
            row['properties']['skip_reason'] = clean(reason)
        elif report.when == 'call':
            row['status'] = 'PASSED'
    for extra in getattr(report, 'extras', []):
        if extra.get('format_type') == 'html':
            content = extra.get('content', '')
            for image in re.findall(r'data:image/(?:png|jpeg);base64,[A-Za-z0-9+/=]+', content):
                if image not in row['images']:
                    row['images'].append(image)


def prepare_report_path(path, *, retention_days=None):
    """Restrict local report access; expire only this managed report at startup."""
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError('Report paths must not be symbolic links')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    if path.exists():
        path.chmod(0o600)
        if retention_days is not None and time.time() - path.stat().st_mtime > retention_days * 86400:
            path.unlink()


MODULE_LABELS = {
    'accession_checker': 'Accession Checker',
    'export_worklist': 'Export Worklist',
    'test_login_api': 'Login API',
    'test_move_to_rta': 'Move to RTA',
    'test_splitcase': 'Split Case',
    'test_case_instructions': 'Case Instructions',
    'test_documents': 'Documents',
    'test_downloadallreports': 'Download All Reports',
    'test_turnaroundtme': 'Turnaround Time',
    'test_total_rows': 'Total Rows',
    'test_viewreport': 'View Report',
    'test_statedropdown': 'State Dropdown',
    'test_setpriority': 'Set Priority',
    'case_create': 'Case Create',
    'orm_workflow': 'ORM Workflow',
    'oru_workflow': 'ORU Workflow',
}


def report_module(nodeid):
    """Group parametrized tests/classes by their source Python file."""
    source = str(nodeid).split('::', 1)[0].replace('\\', '/') or 'Unknown module'
    for directory in SUITE_DIRECTORIES:
        marker = directory.name + '/'
        if source.startswith(marker) or '/' + marker in source:
            source = marker + source.split(marker, 1)[1]
            break
    stem = source.rsplit('/', 1)[-1]
    if stem.endswith('.py'):
        stem = stem[:-3]
    label = MODULE_LABELS.get(stem, (stem[5:] if stem.startswith('test_') else stem).replace('_', ' ').title())
    return {'module_path': source, 'module_name': label}


def report_modules(rows, module_paths=()):
    """List every test file in each represented suite, including unexecuted files."""
    modules = {}
    for nodeid in [row.get('nodeid', '') for row in rows.values()] + list(module_paths):
        if nodeid:
            module = report_module(nodeid)
            if not module['module_path'].endswith('/__suite__.py'):
                modules[module['module_path']] = module
    for directory in SUITE_DIRECTORIES:
        if not any(report_module(source)['module_path'].startswith(directory.name + '/')
                   for source in list(module_paths) + [row.get('nodeid', '') for row in rows.values()]):
            continue
        for path in directory.glob('*.py'):
            if path.name.startswith('test_') or path.name in {
                'assign_case.py', 'accession_checker.py', 'export_worklist.py',
                'case_create.py', 'orm_workflow.py', 'oru_workflow.py',
            }:
                module = report_module(str(path))
                modules[module['module_path']] = module
    return [modules[key] for key in sorted(modules)]


SUITE_REPORT_LABELS = {
    'IC_modules_API_tests': 'IC Modules API',
    'Analytics_test': 'Analytics',
    'ORM_ORU_test': 'ORM / ORU',
}


def write_suite_reports(root, rows, run_timing=None, *, module_paths=()):
    """Keep suite reports independent; unrelated offline checks cannot overwrite them."""
    root = Path(root)
    prepare_layout(root)
    paths = list(module_paths)
    all_sources = paths + [row.get('nodeid', '') for row in rows.values()]
    recognized = False
    for suite in SUITE_REPORT_LABELS:
        prefix = suite + '/'
        selected_paths = [source for source in all_sources
                          if report_module(source)['module_path'].startswith(prefix)]
        selected_rows = {key: row for key, row in rows.items()
                         if report_module(row.get('nodeid', ''))['module_path'].startswith(prefix)}
        destination = root / SUITE_FOLDERS[suite] / 'report.html'
        if selected_paths:
            recognized = True
            if suite == 'ORM_ORU_test':
                # These modules contain offline regression checks. Keep their
                # evidence separate from the latest live workflow results.
                write_report(root.parent / '.report-checks' / 'orm_oru.html', selected_rows,
                             run_timing, module_paths=selected_paths)
                write_workflow_report(destination.parent)
            elif suite == 'IC_modules_API_tests':
                write_ic_module_reports(destination, selected_rows, run_timing,
                                        module_paths=selected_paths)
            else:
                write_report(destination, selected_rows, run_timing, module_paths=selected_paths)
        elif not destination.exists():
            # Show available file tabs without inventing past execution results.
            directory = next(path for path in SUITE_DIRECTORIES if path.name == suite)
            if suite == 'ORM_ORU_test':
                write_workflow_report(destination.parent)
            else:
                write_report(destination, {}, module_paths=[str(directory / '__suite__.py')])
    if rows and not recognized:
        write_report(root.parent / '.report-checks' / 'report.html', rows, run_timing, module_paths=paths)
    write_report_index(root)


def write_ic_module_reports(destination, rows, run_timing=None, *, module_paths=()):
    """Retain exact snapshots and show the latest result of each executed test."""
    prepare_report_path(destination)
    history = destination.parent / 'history'
    stamp = datetime.now(IST).strftime('%Y%m%d_%H%M%S_%f') + '_' + uuid4().hex
    previous_rows = {}
    if destination.exists():
        previous = destination.read_text(encoding='utf-8')
        archive = history / ('previous_' + stamp + '.html')
        prepare_report_path(archive)
        atomic_text(archive, previous)
        match = re.search(r'<script id="data" type="application/json">(.*?)</script>',
                          previous, re.S)
        if match:
            try:
                payload = json.loads(match.group(1))
                for row in payload.get('tests', []):
                    if isinstance(row, dict) and isinstance(row.get('nodeid'), str):
                        previous_rows[row['nodeid']] = row
            except (ValueError, AttributeError, TypeError):
                # Even an unreadable legacy report is retained verbatim above.
                previous_rows = {}
    current = {}
    for row in rows.values():
        properties = dict(row.get('properties', {}))
        if run_timing:
            properties['execution_started_ist'] = run_timing.get('start_ist', '')
            properties['execution_finished_ist'] = run_timing.get('end_ist', '')
        current[row['nodeid']] = {**row, 'properties': properties}
    write_report(history / ('run_' + stamp + '.html'), current, run_timing,
                 module_paths=module_paths)
    previous_rows.update(current)
    write_report(destination, previous_rows, run_timing, module_paths=module_paths)


def write_report_index(root):
    root = Path(root)
    path = root / 'report.html'
    links = ''.join('<li><a href="{0}/report.html">{1}</a></li>'.format(SUITE_FOLDERS[suite], escape(label))
                    for suite, label in SUITE_REPORT_LABELS.items())
    html = ('<!doctype html><html lang="en"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>DocPanel API Reports</title><style>'
            'body{font:16px system-ui;margin:40px;color:#334155;background:#f8fafc}'
            'ul{list-style:none;padding:0;max-width:650px}li{margin:16px 0}'
            'a{display:block;padding:24px;border:1px solid #cbd5e1;border-radius:8px;'
            'background:white;color:#1769bb;text-decoration:none;font-weight:600}'
            '</style><h1>DocPanel API Reports</h1>'
            '<p>Open a suite to view its latest execution and Python file tabs.</p><ul>'
            + links + '</ul></html>')
    prepare_report_path(path)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
        stream.write(html)


def export_dashboard_summary(rows):
    """Consolidate actual export counts without treating failed requests as zero."""
    dashboards = []
    for row in rows.values():
        nodeid = row.get('nodeid', '')
        if not report_module(nodeid)['module_path'].endswith('Analytics_test/export_worklist.py'):
            continue
        if nodeid.split('::')[-1].split('[', 1)[0] != 'test_export_worklist':
            continue
        counts = row.get('properties', {}).get('dashboard_case_counts', {})
        counts = counts if isinstance(counts, dict) else {}
        if not counts:
            match = re.search(r'\[([^\]]+)\]$', nodeid)
            counts = {match.group(1) if match else 'Export worklist': None}
        for dashboard, count in counts.items():
            valid = row.get('status') == 'PASSED' and type(count) is int and count >= 0
            dashboards.append({'dashboard': str(dashboard), 'case_count': count if valid else None,
                               'status': row.get('status', 'UNKNOWN')})
    return {'dashboards': dashboards,
            'total_exported_rows': sum(item['case_count'] for item in dashboards if item['case_count'] is not None)}


def write_report(path, rows, run_timing=None, *, module_paths=()):
    payload = {'generated': datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime('%d %b %Y, %I:%M %p IST'),
               'run_timing': run_timing or {},
               'export_summary': export_dashboard_summary(rows),
               'modules': report_modules(rows, module_paths),
               'tests': [{**row, **report_module(row.get('nodeid', ''))} for row in rows.values()]}
    data = json.dumps(payload, ensure_ascii=False, default=str).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    prepare_report_path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0)
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(TEMPLATE.replace('__REPORT_DATA__', data))


TEMPLATE = '''<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DocPanel API Test Report</title>
<style>
*{box-sizing:border-box}body{margin:0;color:#263238;background:#fafafa;font:14px system-ui,sans-serif}header{background:#17212b;color:white;padding:22px max(24px,5vw)}header strong{font-size:23px}header p{color:#c5d2dc;margin-bottom:0}main{max-width:1400px;margin:24px auto;padding:0 24px}.stats{display:flex;gap:12px;flex-wrap:wrap;margin:20px 0}.stat{background:white;border:1px solid #dce1e5;padding:15px 24px;border-radius:6px;min-width:130px}.stat b{font-size:25px;display:block}.run-timing{background:white;border:1px solid #dce1e5;border-radius:6px;padding:16px 20px;margin:18px 0}.run-timing h2{margin:0 0 10px}.run-timing>div{display:grid;grid-template-columns:minmax(210px,1fr) 2fr;padding:7px 0;border-top:1px solid #e7ecf0}.run-timing span{color:#627584}nav{display:flex;gap:10px;flex-wrap:wrap;margin:24px 0}input,select,button{font:inherit;border:1px solid #b8c4cd;border-radius:4px;padding:10px;background:white}input{flex:1;min-width:220px}button{cursor:pointer}.operation{border:1px solid #8acaba;border-left:5px solid #49a68b;border-radius:5px;margin:12px 0;background:#eff9f5}.operation.failed,.operation.error{border-color:#e6a09d;border-left-color:#e05757;background:#fff4f3}.operation.skipped{border-color:#d7c58c;background:#fffbee}.operation>summary{padding:15px;display:flex;gap:12px;align-items:center;cursor:pointer;list-style:none}.operation>summary:after{content:'⌄';margin-left:auto}.name{font-weight:650;overflow-wrap:anywhere}.badge{padding:5px 9px;border-radius:4px;font-size:12px;white-space:nowrap;background:#e6ede9;font-weight:bold}.passed .result{color:#217254}.failed .result,.error .result{color:#b32b31}.skipped .result{color:#8b6808}.method{color:white;background:#64748b;min-width:64px;text-align:center}.GET{background:#4388c9}.POST{background:#32a577}.PUT{background:#dd9136}.DELETE{background:#d85a5a}.content{padding:0 18px 18px}.endpoint{font-family:monospace;overflow-wrap:anywhere;margin:12px 0}.call,.evidence{background:white;border:1px solid #d4dde3;border-radius:4px;margin:10px 0}.call summary,.evidence summary{padding:12px;cursor:pointer}.call>div,.evidence>div{padding:0 14px 14px}.columns{display:grid;grid-template-columns:1fr 1fr;gap:14px}.swagger-test{margin:14px 0}.swagger-test>summary{cursor:pointer;padding:14px;background:#fff;border:1px solid #d5dbe0;border-radius:4px;font-weight:650}.swagger-operation{margin:10px 0;border:1px solid #89c399;border-radius:4px;background:#fff}.swagger-operation>summary{display:flex;align-items:center;gap:12px;padding:12px;cursor:pointer;list-style:none}.swagger-operation>summary::-webkit-details-marker,.swagger-test>summary::-webkit-details-marker{display:none}.swagger-operation>summary:after{content:'⌄';margin-left:auto;color:#536471}.swagger-operation .method{border-radius:3px;min-width:72px;font-size:13px}.swagger-operation .path{font:14px ui-monospace,monospace;font-weight:650;overflow-wrap:anywhere;color:#28323c}.swagger-operation .op-description{color:#627584;overflow-wrap:anywhere}.swagger-operation .http-status{margin-left:auto;font-weight:650;color:#267944}.swagger-operation .http-status.bad{color:#bd3030}.swagger-operation-body{border-top:1px solid #d5dbe0;padding:16px;background:#fff}.swagger-operation-body h3{margin:12px 0 6px;padding-bottom:7px;border-bottom:1px solid #e5e9ec}.swagger-operation-body pre{margin-top:0}.swagger-response-code{display:inline-block;padding:5px 9px;background:#e7f4e9;color:#287a3e;border-radius:3px;font-weight:700}pre{background:#17212b;color:#e7edf3;padding:15px;border-radius:4px;white-space:pre-wrap;overflow-wrap:anywhere;max-height:500px;overflow:auto;font:12px/1.6 ui-monospace,monospace}h2{font-size:18px;margin-top:30px}h3{font-size:14px}small{color:#627584}.shots img{display:block;max-width:100%;height:auto;margin:12px 0;border:1px solid #d4dde3}.empty{padding:24px;color:#627584}footer{text-align:center;padding:24px;color:#627584}@media(max-width:750px){.columns{grid-template-columns:1fr}.operation>summary{flex-wrap:wrap}.swagger-operation>summary{flex-wrap:wrap}main{padding:0 12px}}
.module-tabs{display:flex;flex-wrap:wrap;gap:8px;padding:4px 2px 12px;border-bottom:1px solid #d8e2ef;}.module-tab{display:flex;align-items:center;gap:12px;flex:0 1 auto;max-width:100%;min-height:48px;white-space:normal;text-align:left;border:1px solid #cedaeb;border-bottom:4px solid transparent;border-radius:5px 5px 0 0;padding:12px 18px;color:#425873;font-weight:650;background:#fff}.module-tab[aria-selected="true"]{color:#0068d9;border-color:#8dbbff;border-bottom-color:#3b82f6;background:#edf5ff}.module-tab:focus-visible{outline:3px solid #3b82f6;outline-offset:2px}.module-tab>span:first-child{min-width:0;overflow-wrap:anywhere}.module-tab .tab-count{flex-shrink:0;font-size:12px;background:#e8edf5;color:#435774;padding:2px 7px;border-radius:20px}.module-tab[aria-selected="true"] .tab-count{background:#cee5ff;color:#0068d9}.stat{flex:1;border-top:4px solid #8c99a5}.stat[data-status="PASSED"]{border-top-color:#2dc891}.stat[data-status="FAILED"],.stat[data-status="ERROR"]{border-top-color:#ff4b65}.stat[data-status="SKIPPED"]{border-top-color:#eaa52b}#scope-title{border-bottom:1px solid #d8e2ef;padding-bottom:12px}#visible-count{color:#627584;font-size:13px}.analytics-summary table{border-collapse:collapse;width:100%;max-width:650px}.analytics-summary th,.analytics-summary td{text-align:left;padding:8px;border-bottom:1px solid #dce1e5}@media print{.module-tabs,nav{display:none}}
</style>
<header><strong>DocPanel <span style="color:#78d7ad">API Test Report</span></strong><p id="generated"></p></header>
<main><div class="module-tabs" id="module-tabs" role="tablist" aria-label="Python file reports"></div><div class="stats" id="stats" aria-live="polite"></div><section class="run-timing" id="run-timing"></section><section id="export-summary" class="analytics-summary" aria-label="Export Worklist dashboard counts" hidden></section><nav><input id="search" placeholder="Search test, endpoint, or case ID" aria-label="Search report"><select id="status" aria-label="Result"><option value="">All results</option><option>PASSED</option><option>FAILED</option><option>ERROR</option><option>SKIPPED</option></select><button id="expand">Expand all</button><button id="collapse">Collapse all</button></nav><h2 id="scope-title">All modules</h2><p id="visible-count" aria-live="polite"></p><div id="tests" role="tabpanel" aria-labelledby="module-tab-0"></div></main><footer>Captured test execution · Credentials redacted · No API requests are sent from this report</footer>
<script id="data" type="application/json">__REPORT_DATA__</script>
<script>
const data=JSON.parse(document.getElementById('data').textContent),tests=data.tests;
const el=(tag,text,cls)=>{const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e};
const sourceOf=t=>String(t.nodeid||'Unknown module').split('::')[0].replaceAll(String.fromCharCode(92),'/');
const moduleOf=t=>t.module_path||sourceOf(t);
const labelAliases={'accession_checker':'Accession Checker','export_worklist':'Export Worklist','test_login_api':'Login API','test_move_to_rta':'Move to RTA','test_splitcase':'Split Case','test_case_instructions':'Case Instructions','case_create':'Case Create','orm_workflow':'ORM Workflow','oru_workflow':'ORU Workflow'};
const moduleLabel=t=>{if(t.module_name)return t.module_name;const stem=sourceOf(t).split('/').pop().replace(/\.py$/,'');return labelAliases[stem]||stem.replace(/^test_/,'').replace(/_/g,' ').split(' ').map(word=>word.charAt(0).toUpperCase()+word.slice(1)).join(' ')};
const isAnalyticsSearch=t=>/accession_checker\.py$/.test(sourceOf(t));
let selectedModule='';
const moduleCatalog=new Map((data.modules||[]).map(module=>[module.module_path,module]));
for(const test of tests)if(!moduleCatalog.has(moduleOf(test)))moduleCatalog.set(moduleOf(test),test);
const modules=[...moduleCatalog.keys()],tabButtons=[];
function scopedTests(){return selectedModule?tests.filter(t=>moduleOf(t)===selectedModule):tests}
function renderStats(){const stats=document.getElementById('stats');stats.replaceChildren();const scoped=scopedTests();for(const label of ['TOTAL','PASSED','FAILED','ERROR','SKIPPED']){const n=label==='TOTAL'?scoped.length:scoped.filter(t=>t.status===label).length,card=el('div',undefined,'stat');card.dataset.status=label;card.append(el('b',n),el('small',label));stats.append(card)}}
function renderExportSummary(){
const box=document.getElementById('export-summary');box.replaceChildren();
const summary=data.export_summary||{},rows=summary.dashboards||[];
box.hidden=!rows.length||!!selectedModule&&!/export_worklist\.py$/.test(selectedModule);
if(box.hidden)return;
box.append(el('h2','Consolidated dashboard case counts'));
box.append(el('p','Export Worklist · Total exported rows: '+summary.total_exported_rows+' (sum across dashboards). Counts use the export request date filters.'));
const table=el('table'),head=el('tr');for(const name of ['Dashboard','Cases','Result'])head.append(el('th',name));table.append(head);
for(const item of rows){const row=el('tr');row.append(el('td',item.dashboard),el('td',item.case_count??'Not available'),el('td',item.status));table.append(row)}box.append(table);
if(rows.some(row=>row.case_count===null))box.append(el('p','Counts are unavailable for requests that failed or were skipped. The total includes only available counts.'));
}
function selectModule(key){selectedModule=key;for(const button of tabButtons){const active=button.dataset.module===key;button.setAttribute('aria-selected',String(active));button.tabIndex=active?0:-1;if(active)document.getElementById('tests').setAttribute('aria-labelledby',button.id)}const sample=moduleCatalog.get(key);document.getElementById('scope-title').textContent=sample?moduleLabel(sample):'All modules';renderStats();renderExportSummary();render()}
for(const[key,index]of ['',...modules].map((key,index)=>[key,index])){const matching=key?tests.filter(t=>moduleOf(t)===key):tests,button=el('button',undefined,'module-tab');button.type='button';button.id='module-tab-'+index;button.dataset.module=key;button.setAttribute('role','tab');button.setAttribute('aria-controls','tests');button.setAttribute('aria-selected',String(!key));button.tabIndex=key?-1:0;button.title=key||'Every Python file in this report';button.append(el('span',key?moduleLabel(moduleCatalog.get(key)):'All modules'),el('span',matching.length,'tab-count'));button.onclick=()=>selectModule(key);button.onkeydown=event=>{let next=index;if(event.key==='ArrowRight')next=(index+1)%tabButtons.length;else if(event.key==='ArrowLeft')next=(index-1+tabButtons.length)%tabButtons.length;else if(event.key==='Home')next=0;else if(event.key==='End')next=tabButtons.length-1;else return;event.preventDefault();tabButtons[next].focus();selectModule(tabButtons[next].dataset.module);tabButtons[next].scrollIntoView({block:'nearest',inline:'nearest'})};tabButtons.push(button);document.getElementById('module-tabs').append(button)}
const pretty=v=>{if(typeof v==='string'){try{v=JSON.parse(v)}catch{return v}}if(v&&v.truncated===true&&typeof v.preview==='string'){try{return JSON.stringify(JSON.parse(v.preview),null,2)}catch{return v.preview}}return JSON.stringify(v,null,2)};
const responseMessage=c=>{let b=c&&c.response;if(typeof b==='string'){try{b=JSON.parse(b)}catch{return ''}}if(!b||typeof b!=='object')return '';return [...new Set([b.response?.message,b.message,b.response?.sys_msg,b.sys_msg].filter(v=>typeof v==='string'&&v.trim()))].join(' · ')};
const panel=(parent,title,value)=>{const truncated=value&&value.truncated===true&&typeof value.preview==='string';parent.append(el('h3',title+(truncated?' (truncated preview)':'')));parent.append(el('pre',pretty(value)))};
document.getElementById('generated').textContent='Swagger-style execution report · '+data.generated;

const timing=data.run_timing||{},timingBox=document.getElementById('run-timing');timingBox.append(el('h2','Overall Run Timing'));for(const[label,value]of [['Start (IST)',timing.start_ist||'Not captured'],['End (IST)',timing.end_ist||'Not captured'],['Total run duration',(timing.duration_seconds??'—')+' seconds'],['Sum of request durations',(timing.request_duration_seconds??'—')+' seconds']]){const item=el('div'),name=el('span',label),result=el('b',value);item.append(name,result);timingBox.append(item)}

function render(){const target=document.getElementById('tests');target.replaceChildren();const q=document.getElementById('search').value.toLowerCase(),mod=selectedModule,status=document.getElementById('status').value;let count=0;
for(const t of tests){if(mod&&moduleOf(t)!==mod||status&&t.status!==status||q&&!JSON.stringify([t.name,t.calls,t.properties]).toLowerCase().includes(q))continue;count++;
if(isAnalyticsSearch(t)){const group=el('details',undefined,'swagger-test');group.open=true;const groupSummary=el('summary',t.name.replace(/^test_/, '')+' · '+t.status+' · '+t.calls.length+' API calls');group.append(groupSummary);const groupBody=el('div',undefined,'content');if(t.details)panel(groupBody,t.status==='SKIPPED'?'Skip reason':'Failure details',t.details);const props=t.properties||{};if(props.dashboard_case_counts){const summary=el('section',undefined,'analytics-summary');summary.append(el('h2','Consolidated dashboard case counts'));const total=el('div','Domain total (including No DICOM): '+(props.domain_total_case_count??props.dashboard_total_case_count??0)+' unique case(s)','analytics-total');summary.append(total);const dashboardTotal=el('p','Dashboard cases: '+(props.dashboard_total_case_count??0));summary.append(dashboardTotal);const table=el('table'),head=el('tr');for(const label of ['Dashboard','Cases'])head.append(el('th',label));table.append(head);for(const[name,value]of Object.entries(props.dashboard_case_counts)){const row=el('tr');row.append(el('td',name),el('td',value));table.append(row)}summary.append(table);groupBody.append(summary)}if(props.orm_fallback_values)groupBody.append(el('p','ORM fallback inputs: '+pretty(props.orm_fallback_values)+(props.orm_fallback_result_count!==undefined?' · '+props.orm_fallback_result_count+' result(s)':'')));for(const c of t.calls){const url=new URL(c.url,location.href),path=url.pathname,parts=path.split('/').filter(Boolean),statusCode=c.status===null?'No response':'HTTP '+c.status;let operationName=parts[parts.length-1]||path;if(operationName==='get_ORM_Messages_from_accession_numbers')operationName='ORM messages fallback';else operationName='Search in '+operationName+' dashboard';const payload=c.request&&typeof c.request==='object'?c.request:{};const searchValue=payload.case_number??payload.assession_number??(Array.isArray(payload.accession_numbers)?payload.accession_numbers.join(', '):'');let op=el('details',undefined,'swagger-operation'),opSummary=el('summary');opSummary.append(el('span',c.method,'badge method '+c.method),el('span',path,'path'),el('span',operationName+' · '+searchValue,'op-description'),el('span',statusCode,'http-status'+(c.status!==null&&c.status>=400?' bad':'')));op.append(opSummary);const opBody=el('div',undefined,'swagger-operation-body');opBody.append(el('div',c.method+' '+path,'endpoint'));opBody.append(el('h3','Request body'));panel(opBody,'Payload',c.request===null?'No request body':c.request);opBody.append(el('h3','Responses'));const responseHeading=el('span',statusCode,'swagger-response-code');opBody.append(responseHeading);opBody.append(el('small',' · '+(c.seconds||0)+'s'+(c.content_type?' · '+c.content_type:'')));panel(opBody,'Response body',c.response===null?(c.error||'No response received'):c.response);op.append(opBody);groupBody.append(op)}group.append(groupBody);target.append(group);continue}
let box=el('details',undefined,'operation '+t.status.toLowerCase()),summary=el('summary'),main=t.calls.find(c=>['PUT','POST','DELETE','PATCH'].includes(c.method))||t.calls[0];
summary.append(el('span',main?main.method:'TEST','badge method '+(main?main.method:'')),el('span',t.name.replace(/^test_/,''),'name'),el('span',t.status,'badge result'),el('small',t.seconds.toFixed(2)+'s'));box.append(summary);let body=el('div',undefined,'content');body.append(el('small',moduleLabel(t)+' · '+t.nodeid));
if(main){body.append(el('div',main.method+' '+main.url,'endpoint'));const message=responseMessage(main);if(message)panel(body,'Response message',message);}
if(t.properties.expected_result)panel(body,'Expected behavior',t.properties.expected_result);
if(scopedTests().length===1)box.open=true;
body.append(el('h3','Requests and responses ('+t.calls.length+')'));
if(!t.calls.length)body.append(el('p','No HTTP request captured for this test. Setup/skip details appear below.','empty'));
for(const c of t.calls){let call=el('details',undefined,'call'),head=el('summary');call.open=c===main;head.append(el('span',c.method,'badge method '+c.method),el('span',' '+c.url+' '),el('b',c.status===null?(c.error||'No response'):'HTTP '+c.status),el('small',' · '+c.seconds+'s'));const message=responseMessage(c);if(message)head.append(el('span',' · '+message,'response-message'));call.append(head);let content=el('div');if(c.params)panel(content,'Query parameters',c.params);let cols=el('div',undefined,'columns'),request=el('div'),response=el('div');panel(request,'Input payload',c.request===null?'No request body':c.request);panel(response,'Response body',c.response===null?(c.error||'No response received'):c.response);cols.append(request,response);content.append(cols);call.append(content);body.append(call)}
let props=Object.entries(t.properties).filter(([key])=>key!=='expected_result');if(props.length){let evidence=el('details',undefined,'evidence');evidence.append(el('summary','Saved data and test evidence ('+props.length+')'));let content=el('div');for(const[key,value]of props)panel(content,key.replaceAll('_',' '),value);evidence.append(content);body.append(evidence)}
if(t.details)panel(body,t.status==='SKIPPED'?'Skip reason':'Failure details',t.details);
if(t.images.length){let shots=el('details',undefined,'evidence shots');shots.append(el('summary','Screenshots ('+t.images.length+')'));let inside=el('div');for(const src of t.images){let img=el('img');img.src=src;img.alt=t.name+' execution screenshot';img.loading='lazy';inside.append(img)}shots.append(inside);body.append(shots)}box.append(body);target.append(box)}if(!count)target.append(el('p',selectedModule&&!scopedTests().length?'No tests were run for this file in this execution.':'No tests match these filters.','empty'));document.getElementById('visible-count').textContent='Showing '+count+' of '+scopedTests().length+' tests'}
for(const id of ['search','status'])document.getElementById(id).addEventListener('input',render);
for(const[id,open]of [['expand',true],['collapse',false]])document.getElementById(id).onclick=()=>document.querySelectorAll('#tests details').forEach(d=>d.open=open);selectModule('');
</script></html>'''
