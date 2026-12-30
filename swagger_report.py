import json
import os
import re
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env', override=False)
_TEST_REPORT_PHASES = {}
_ALL_TEST_REPORT_PHASES = {}


def _assertion_error_text(details):
    details = str(details or '')
    for line in reversed(details.splitlines()):
        for marker in ('AssertionError:', 'Failed:'):
            position = line.find(marker)
            if position >= 0:
                return line[position:].strip()
    return ''


def _assertion_error_summary(report):
    if report is None:
        return ''
    return _assertion_error_text(getattr(report, 'longreprtext', ''))


def _skip_reason_summary(report):
    if report is None:
        return ''
    detail = str(
        getattr(report, 'longreprtext', '')
        or getattr(report, 'longrepr', '')
        or ''
    )
    for line in reversed(detail.splitlines()):
        for marker in ('Skipped:', 'Skipped: '):
            position = line.find(marker)
            if position >= 0:
                return line[position:].strip()
    return detail.strip()


def _omit_response_content_lists(value):
    """Remove potentially large content arrays from report response bodies."""
    if isinstance(value, dict):
        return {
            key: _omit_response_content_lists(child)
            for key, child in value.items()
            if not (key.casefold() == 'content' and isinstance(child, list))
        }
    if isinstance(value, list):
        return [_omit_response_content_lists(child) for child in value]
    return value


def pytest_configure(config):
    config._swagger_results = getattr(config, '_swagger_results', {})
    config._all_test_results = []
    _TEST_REPORT_PHASES.clear()
    _ALL_TEST_REPORT_PHASES.clear()


def _collect_all_test_result(item, report):
    """Capture a completed pytest item for the consolidated report."""
    if Path(str(item.path)).resolve() == Path(__file__).resolve():
        return
    if item.get_closest_marker('omit_from_html_report'):
        return
    # These offline Resolve Case contract checks validate the harness itself;
    # keep them runnable without presenting them as business test cases.
    if (
        Path(str(item.path)).name == 'test_resolve_case.py'
        and item.name.split('[', 1)[0] in {
            'test_resolve_case_config_and_worklist_matching',
            'test_resolve_case_rta_worklist_verification',
            'test_resolve_case_details_verification',
        }
    ):
        return
    # Unassign's non-live tests are internal regression checks for the test
    # harness, not user-facing test cases. Keep them in pytest execution while
    # excluding them from the consolidated functional report.
    if (
        Path(str(item.path)).name == 'test_unassign_case.py'
        and not item.get_closest_marker('live')
    ):
        return

    phases = _ALL_TEST_REPORT_PHASES.setdefault(item.nodeid, {})
    phases[report.when] = report
    if report.when != 'teardown':
        return

    phase_reports = list(phases.values())
    failed = next((phase for phase in phase_reports if phase.outcome == 'failed'), None)
    skipped_report = next((phase for phase in phase_reports if phase.outcome == 'skipped'), None)
    skipped = skipped_report is not None
    result = 'failed' if failed else 'skipped' if skipped else 'passed'
    properties = dict(getattr(item, 'user_properties', []))
    callspec = getattr(item, 'callspec', None)
    params = getattr(callspec, 'params', {}) if callspec else {}
    function_name = item.name.split('[', 1)[0]
    parameter_id = getattr(callspec, 'id', '') if callspec else ''
    case_id = (
        properties.get('report_case_id') or properties.get('case_number')
        or properties.get('case_id') or properties.get('test_id')
        or params.get('test_id') or params.get('case_id') or parameter_id
        or function_name.removeprefix('test_')
    )
    supplied_scenario = properties.get('Test Scenario')
    title = properties.get('Scenario') or supplied_scenario or getattr(item.function, '__doc__', '')
    if not title:
        title = re.sub(r'_+', ' ', function_name.removeprefix('test_')).strip().capitalize()
        if parameter_id:
            title = f'{title} · {parameter_id}'
    activity = []
    is_flag_case = Path(str(item.path)).name == 'test_flag_case.py'
    is_revoke_case = Path(str(item.path)).name == 'test_revoke_case.py'
    is_resolve_case = Path(str(item.path)).name == 'test_resolve_case.py'
    show_flag_gets = properties.get('show_get_calls', False)
    recorded_activity = getattr(item, 'api_activity', []) or []
    if Path(str(item.path)).name == 'test_Account.py' and not recorded_activity:
        recorded_activity = getattr(item, 'api_calls', []) or []
    for call_data in recorded_activity:
        if not isinstance(call_data, dict):
            continue
        if call_data.get('omit_from_report'):
            continue
        backend = call_data.get('backend')
        backend_label = {'php': 'PHP', 'csharp': 'C#'}.get(str(backend).lower())
        raw_body = call_data.get('response_body') or call_data.get('body')
        if isinstance(raw_body, str):
            raw_body = redact(raw_body)
        else:
            raw_body = safe_body(raw_body)
        activity.append({
            **call_data,
            'operation': call_data.get('operation') or backend_label or 'API',
            'method': call_data.get('method', 'TEST'),
            'url': redact(str(call_data.get('url') or '')),
            'http_status': call_data.get('http_status', call_data.get('status')),
            'response_message': redact(str(
                call_data.get('response_message') or call_data.get('summary_message')
                or '; '.join(call_data.get('messages', []))
            )),
            'response_body': raw_body,
            'inputs': safe_body(call_data.get('inputs', {})),
        })
    if is_flag_case and not activity:
        for response in getattr(item, '_api_responses', []) or []:
            if not isinstance(response, dict):
                continue
            method = str(response.get('method', 'GET')).upper()
            if method == 'GET' and not show_flag_gets:
                continue
            raw_body = response.get('response_body') or response.get('body') or ''
            try:
                parsed_body = json.loads(raw_body) if isinstance(raw_body, str) else raw_body
            except (TypeError, ValueError):
                parsed_body = None
            if parsed_body is not None:
                parsed_body = _omit_response_content_lists(parsed_body)
                raw_body = json.dumps(parsed_body, ensure_ascii=False, indent=2)
            backend_label = {'php': 'PHP', 'csharp': 'C#'}.get(
                str(response.get('backend', '')).lower()
            )
            activity.append({
                'operation': (
                    f'Flag Case API ({backend_label}) · {method}'
                    if backend_label else f'Flag Case API · {method}'
                ),
                'method': method,
                'url': redact(str(response.get('url') or '')),
                'http_status': response.get('status'),
                'response_message': redact(str(
                    response.get('summary_message') or response.get('response_message') or ''
                )),
                'response_body': redact(str(raw_body)),
                'inputs': safe_body(response.get('inputs', {})),
            })
    if not activity and not is_flag_case:
        for response in getattr(item, '_api_responses', []) or []:
            if not isinstance(response, dict):
                continue
            backend = str(response.get('backend', '')).lower()
            backend_label = {'php': 'PHP', 'csharp': 'C#'}.get(backend, 'API')
            response_body = response.get('response_body') or response.get('body') or ''
            if is_revoke_case:
                try:
                    parsed_body = json.loads(response_body) if isinstance(response_body, str) else response_body
                except (TypeError, ValueError):
                    parsed_body = None
                if parsed_body is not None:
                    parsed_body = _omit_response_content_lists(parsed_body)
                    response_body = json.dumps(parsed_body, ensure_ascii=False, indent=2)
            activity.append({
                'operation': (
                    (
                        f'Resolve Case Verification ({backend_label})'
                        if str(response.get('method', 'GET')).upper() == 'GET'
                        else f'Resolve Case API ({backend_label})'
                    ) if is_resolve_case else (
                    (
                        f'Revoke Case Verification ({backend_label})'
                        if str(response.get('method', 'GET')).upper() == 'GET'
                        else f'Revoke Case API ({backend_label})'
                    ) if is_revoke_case
                    else f'Case Type API ({backend_label})'
                    )
                ),
                'method': response.get('method', 'PUT'),
                'url': redact(str(response.get('url') or '')),
                'http_status': response.get('status'),
                'response_message': redact(str(
                    response.get('summary_message') or response.get('response_message') or ''
                )),
                'response_body': redact(str(response_body)),
                'inputs': safe_body(response.get('inputs', {})),
                # Keep case-detail/worklist GET bodies out of reports because they
                # can contain patient details; still show the endpoint and status.
                'omit_response_content': (
                    is_revoke_case
                    and str(response.get('method', 'GET')).upper() == 'GET'
                ) or (
                    is_resolve_case
                    and str(response.get('method', 'GET')).upper() == 'GET'
                ),
            })
    # Case Type reports should show only update calls, across the consolidated
    # report and every case type scenario. Reads are test setup/verification.
    if Path(str(item.path)).name == 'test_case_type.py':
        activity = [
            entry for entry in activity
            if str(entry.get('method', '')).upper() == 'PUT'
        ]
    # Resolve Case report cards focus on the state-changing request. The GET
    # worklist/detail calls are verification evidence and are intentionally
    # omitted from every card.
    if is_resolve_case:
        activity = [
            entry for entry in activity
            if str(entry.get('method', '')).upper() != 'GET'
        ]
    if Path(str(item.path)).name.casefold() == 'test_merge_case.py':
        posts = [entry for entry in activity if str(entry.get('method', '')).upper() == 'POST']
        evidence = []
        if result == 'skipped':
            gets = [entry for entry in activity if str(entry.get('method', '')).upper() == 'GET']
            evidence = [entry for entry in gets if entry.get('skip_evidence')]
            if not evidence and gets:
                evidence = gets[-1:]
            seen = set()
            evidence = [entry for entry in evidence if not (
                (key := (entry.get('method'), entry.get('url'), json.dumps(entry.get('inputs', {}), sort_keys=True, default=str))) in seen
                or seen.add(key))]
        activity = posts + evidence
    status_values = [entry.get('http_status') for entry in activity
                     if entry.get('http_status') not in (None, '')]
    actual = ', '.join(f'HTTP {status}' for status in status_values)
    report_name = properties.get('report_description') or supplied_scenario or item.name
    report_description = properties.get('report_description') or supplied_scenario or properties.get('Scenario') or title
    if Path(str(item.path)).name == 'test_unassign_case.py' and supplied_scenario:
        report_name = (
            f"Preconditions: {properties.get('Preconditions', 'Not specified')} "
            f"Test steps: {properties.get('Test Steps', 'Not specified')} "
            f"Expected result: {properties.get('Expected Result', 'Not specified')}"
        )
        if properties.get('auth_variant_skipped'):
            report_name += f" Note: {properties['auth_variant_skipped']}"
        report_description = supplied_scenario
    item.config._all_test_results.append({
        'nodeid': item.nodeid,
        'case_id': case_id,
        'title': str(title),
        'name': str(report_name),
        'description': str(report_description),
        'section': _module_label(item.path),
        'method': activity[-1].get('method', 'TEST') if activity else 'TEST',
        'expected': str(properties.get('expected') or properties.get('Expected Result') or ''),
        'actual': actual,
        'result': result,
        'duration': sum(phase.duration for phase in phase_reports),
        'error': _assertion_error_summary(failed) or _skip_reason_summary(skipped_report),
        'properties': properties,
        'api_activity': activity,
    })
    _ALL_TEST_REPORT_PHASES.pop(item.nodeid, None)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    _collect_all_test_result(item, report)
    test_file = Path(str(item.path)).name
    report_key = {
        'test_Analytics.py': 'test_Analytics.py',
        'test_Assign_cases.py': 'test_Assign_cases.py',
        'test_case_type.py': 'test_case_type.py',
    }.get(test_file)
    if report_key is None:
        return

    phases = _TEST_REPORT_PHASES.setdefault(item.nodeid, {})
    phases[report.when] = report
    if report.when != 'teardown':
        return

    phase_reports = list(phases.values())
    failed = next((phase for phase in phase_reports if phase.outcome == 'failed'), None)
    skipped = any(phase.outcome == 'skipped' for phase in phase_reports)
    result = 'failed' if failed else 'skipped' if skipped else 'passed'
    properties = dict(getattr(item, 'user_properties', []))
    params = getattr(getattr(item, 'callspec', None), 'params', {})
    api_activity = getattr(item, 'api_activity', [])
    if report_key == 'test_case_type.py':
        scenario = params.get('scenario', '')
        case_id = properties.get('case_id', scenario or 'TEST')
        title = properties.get('Scenario', f'{scenario} - Case Type API')
        description = scenario
        expected = 'Case type request matches the configured API behavior'
        captured = getattr(item, '_api_responses', [])
        api_activity = []
        for response in captured:
            # Keep setup/verification GETs out of all Case Type report cards.
            if response.get('method', '').upper() != 'PUT':
                continue
            backend = str(response.get('backend', '')).lower()
            backend_label = {'php': 'PHP', 'csharp': 'C#'}.get(backend, backend.upper())
            activity = {
                'operation': f"Case Type API ({backend_label})",
                'method': response.get('method', 'PUT'),
                'url': response.get('url', ''),
                'http_status': response.get('status'),
                'response_message': response.get('summary_message', ''),
                'response_body': response.get('body', ''),
                'inputs': response.get('inputs', {}),
            }
            api_activity.append(activity)
        method = 'PUT'
        statuses = [str(call['http_status']) for call in api_activity
                    if call.get('http_status') is not None]
        actual = ', '.join(f'HTTP {status}' for status in statuses)
        report_name = 'test_case_type.py'
    elif report_key == 'test_Analytics.py':
        case_id = params.get('case_id', item.nodeid.rsplit('[', 1)[-1].rstrip(']'))
        endpoint = params.get('endpoint', '')
        title = properties.get('Scenario', f'{case_id} - {endpoint}')
        description = endpoint
        expected = 'HTTP 200 with a JSON response'
        method = 'POST'
        response_activity = next((
            activity for activity in reversed(api_activity)
            if activity.get('http_status') is not None
        ), {})
        actual = f"HTTP {response_activity['http_status']}" if response_activity else ''
        report_name = 'test_Analytics.py'
    else:
        test_id = params.get('test_id', item.nodeid.rsplit('[', 1)[-1].rstrip(']'))
        case_id = test_id
        test_config = params.get('test_config', {})
        scenario = test_config.get('scenario', test_id)
        title = properties.get('Scenario', f'{test_id} - {scenario}')
        description = scenario
        expected = {
            'success': 'API accepts the assignment request',
            'rejection': 'API rejects the assignment request',
            'pmt_validation_error': 'API returns the configured PMT validation error',
            'payload': 'Generated payload matches configured values',
        }.get(test_config.get('expected'), str(test_config.get('expected', '')))
        method = 'POST'
        response_activity = next((
            activity for activity in reversed(api_activity)
            if activity.get('http_status') not in (None, '')
        ), {})
        actual = ''
        if response_activity:
            actual = f"HTTP {response_activity['http_status']}"
            if response_activity.get('response_message'):
                actual += f": {response_activity['response_message']}"
        report_name = 'test_Assign_cases.py'

    item.config._swagger_results.setdefault(report_name, []).append({
        'nodeid': item.nodeid,
        'case_id': case_id,
        'title': title,
        'description': description,
        'method': method,
        'expected': expected,
        'actual': actual,
        'result': result,
        'duration': sum(phase.duration for phase in phase_reports),
        'error': _assertion_error_summary(failed),
        'properties': properties,
        'api_activity': api_activity,
    })
    _TEST_REPORT_PHASES.pop(item.nodeid, None)


def pytest_addoption(parser):
    parser.addoption('--run-live', action='store_true', help='Run live UAT tests, including mutations and deletions')
    parser.addoption('--swagger-html', metavar='PATH', help='Write the Swagger-style API report to this path')


def account_test_metadata(name, required_address_fields=None):
    """Assign stable, unique report IDs to Account scenarios and variants."""
    if required_address_fields is None:
        with (ROOT / 'config.json').open(encoding='utf-8') as stream:
            required_address_fields = json.load(stream)['ACCOUNT_CONFIG']['required_address_fields']
    rows = [
        ('test_TC_001_valid_address', 'Update address with valid details'),
        ('test_TC_001_address_readback', 'Verify the saved address'),
    ]
    labels = {'address_1': 'address line 1', 'city': 'city', 'state': 'state',
              'postal_code': 'postal code', 'country': 'country', 'mobile_number': 'mobile number'}
    for field in required_address_fields:
        for variant in ('missing', 'empty'):
            rows.append((f'test_TC_002_required_address[{field}-{variant}]',
                         f'Reject address with {variant} {labels.get(field, field)}'))
    rows.extend([
        ('test_configured_address_fields[TC_003]', 'Update address with the configured postal code'),
        ('test_configured_address_fields[TC_004]', 'Update address with the configured mobile number'),
        ('test_TC_005_invalid_address_user', 'Reject address update for an invalid user'),
        ('test_TC_006_address_auth[missing]', 'Reject address update without authorization'),
        ('test_TC_006_address_auth[invalid]', 'Reject address update with an invalid token'),
        ('test_TC_007_incorrect_old_password', 'Reject an incorrect current password'),
        ('test_TC_008_required_password[missing-old_password]', 'Reject a missing current password'),
        ('test_TC_008_required_password[missing-new_password]', 'Reject a missing new password'),
        ('test_TC_008_required_password[empty-old_password]', 'Reject an empty current password'),
        ('test_TC_008_required_password[empty-new_password]', 'Reject an empty new password'),
        ('test_TC_009_invalid_new_password', 'Reject an invalid new password'),
        ('test_TC_010_invalid_password_user', 'Reject password change for an invalid user'),
        ('test_TC_011_password_auth[missing]', 'Reject password change without authorization'),
        ('test_TC_011_password_auth[invalid]', 'Reject password change with an invalid token'),
        ('test_TC_012_restricted_password', 'Reject password change for a restricted user'),
    ])
    name = name.replace("test_invalid_address_fields[", "test_configured_address_fields[")
    return next(((f'TC-{i:03d}', description) for i, (test_name, description) in enumerate(rows, 1)
                 if test_name == name), None)


def pytest_collection_modifyitems(config, items):
    account_items = [item for item in items if item.path.name == 'test_Account.py'
                     and not item.get_closest_marker('omit_from_html_report')]
    if account_items:
        with (ROOT / 'config.json').open(encoding='utf-8') as stream:
            required_fields = json.load(stream)['ACCOUNT_CONFIG']['required_address_fields']
        for item in account_items:
            metadata = account_test_metadata(item.name, required_fields)
            if metadata:
                case_id, description = metadata
                item.user_properties.extend([('report_case_id', case_id),
                                             ('report_description', description),
                                             ('Test Scenario', description)])
                if case_id in ('TC-015', 'TC-016'):
                    item.user_properties.append(('Expected Result', 'HTTP 200 and response.error=0 for the configured address value'))
    if not config.getoption('--run-live'):
        for item in items:
            if 'live' in item.keywords:
                item.add_marker(pytest.mark.skip(reason='Use --run-live to run UAT requests'))


def redact(text):
    if not isinstance(text, str):
        text = str(text)
    for secret in re.findall(r'(?i)(?:token|password|secret|authorization)[\"\']?\s*[:=]\s*[\"\']([^\"\']+)', text):
        text = text.replace(secret, '[REDACTED]')
    for env_name, secret in os.environ.items():
        if secret and any(marker in env_name.upper() for marker in ('TOKEN', 'PASSWORD', 'SECRET', 'AUTH')):
            text = text.replace(secret, '[REDACTED]')
    text = re.sub(
        r'(?i)([?&](?:access_)?token=)[^&\s]+',
        r'\1[REDACTED]',
        text,
    )
    text = re.sub(r'(?i)(Bearer\s+)\S+', r'\1[REDACTED]', text)
    return text


def safe_body(value):
    if isinstance(value, dict):
        return {
            key: '[REDACTED]' if any(word in key.lower() for word in ('token', 'password', 'authorization', 'secret')) else safe_body(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [safe_body(item) for item in value]
    return value


def capture_response(item, response, backend=None):
    content_type = response.headers.get('Content-Type', '').lower()
    try:
        document = response.json()
        body = json.dumps(safe_body(document), ensure_ascii=False, indent=2)
    except (ValueError, TypeError, AttributeError):
        document = None
        if content_type == 'application/pdf':
            body = (
                'application/pdf; '
                f'size_bytes={len(getattr(response, "content", b""))}'
            )
        else:
            body = response.text

    prepared = getattr(response, 'request', None)
    request_body = getattr(prepared, 'body', None)
    if isinstance(request_body, bytes):
        request_body = request_body.decode('utf-8', errors='replace')
    if request_body:
        try:
            request_body = json.loads(request_body)
        except (ValueError, TypeError):
            if 'application/x-www-form-urlencoded' in getattr(prepared, 'headers', {}).get('Content-Type', ''):
                request_body = dict(parse_qsl(request_body, keep_blank_values=True))

    headers = getattr(prepared, 'headers', {})
    inputs = safe_body({
        'query_parameters': dict(parse_qsl(urlsplit(response.url).query, keep_blank_values=True)),
        'content_type': headers.get('Content-Type'),
        'authentication': 'provided (redacted)' if headers.get('Authorization') else 'missing',
        'body': request_body,
    })
    messages = []
    message = ''
    if content_type == 'text/event-stream':
        for line in response.text.splitlines():
            if not line.startswith('data:'):
                continue
            payload = line[5:].strip()
            if payload == '[DONE]':
                continue
            try:
                event = json.loads(payload)
            except (ValueError, TypeError):
                continue
            event_sources = (
                event.get('response') if isinstance(event, dict) else None,
                event,
            )
            for source in event_sources:
                if isinstance(source, dict):
                    found = next((str(source[key]) for key in ('message', 'sys_msg', 'detail')
                                  if source.get(key)), '')
                    if found and found not in messages:
                        messages.append(found)
    if isinstance(document, dict):
        sources = (
            document.get('response'),
            document,
            document.get('content') if isinstance(document.get('content'), dict) else None,
        )
        for source in sources:
            if isinstance(source, dict):
                message = next((str(source[key]) for key in ('message', 'sys_msg', 'detail')
                                if source.get(key)), '')
                if message:
                    break
    record = {
        'method': getattr(prepared, 'method', 'TEST'),
        'url': response.url.split('?', 1)[0],
        'status': response.status_code,
        'body': redact(body),
        'response_body': redact(body),
        'response_message': redact(message or '; '.join(messages)),
        'messages': [redact(item) for item in messages] or ([redact(message)] if message else []),
        'inputs': inputs,
    }
    if backend:
        record['backend'] = backend
        record['inputs']['backend'] = backend
    records = getattr(item, '_api_responses', [])
    records.append(record)
    item._api_responses = records


def delete_metadata(nodeid):
    with Path(__file__).resolve().with_name("config.json").open(encoding="utf-8") as config_file:
        config_data = json.load(config_file)
    DELETE_CASE_CONFIG = config_data["DELETE_CASE_CONFIG"]
    DELETE_CASE_SCENARIOS = config_data["DELETE_CASE_SCENARIOS"]

    parameter = nodeid.rsplit('[', 1)[-1].rstrip(']') if '[' in nodeid else ''
    function = nodeid.rsplit('::', 1)[-1].split('[', 1)[0]
    offline_functions = {
        'test_delete_case_status_parity',
        'test_delete_case_method_handling',
        'test_delete_case_unsupported_method',
    }
    if function not in {'test_delete_case', 'test_select_random_case'} | offline_functions:
        title = function.removeprefix('test_').replace('_', ' ').capitalize()
        return {
            'title': title + (f' · {parameter}' if parameter else ''),
            'method': 'TEST',
            'expected': 'Offline assertions using mocked API responses; no live UAT requests.',
        }
    if 'test_select_random_case[' in nodeid:
        return {
            'title': f'Random selection · {parameter.replace("_", " ")}',
            'method': 'GET',
            'expected': 'Select distinct positive case IDs from the authenticated worklist; send no DELETE requests.',
        }
    if 'test_delete_case_status_parity[' in nodeid:
        scenario, variant = 'DEL_021', parameter
    elif 'test_delete_case_method_handling[' in nodeid or 'test_delete_case_unsupported_method[' in nodeid:
        scenario, variant = 'DEL_024', None
    else:
        scenario, variant = parameter.split('-', 1)[0], None
    spec = DELETE_CASE_CONFIG['contract']['scenarios'].get(scenario, {})
    if variant:
        spec = spec.get('variants', {}).get(variant, {})
    method = parameter if scenario == 'DEL_024' else 'DELETE'
    descriptions = {
        'DEL_001': 'Delete an unassigned case',
        'DEL_002': 'Delete a ready-to-assign case',
        'DEL_003': 'Repeat deletion and verify the case remains deleted',
        'DEL_004': 'Reject a delete request without a case ID',
        'DEL_005': 'Reject an alphabetic case ID',
        'DEL_006': 'Reject a negative case ID',
        'DEL_007': 'Reject a zero case ID',
        'DEL_008': 'Reject a decimal case ID',
        'DEL_009': 'Reject an oversized case ID',
        'DEL_010': 'Reject a request without authentication',
        'DEL_011': 'Reject an invalid authentication token',
        'DEL_012': 'Reject an expired authentication token',
        'DEL_013': 'Delete an assigned case',
        'DEL_014': 'Delete an in-progress case',
        'DEL_015': 'Delete a completed case',
        'DEL_017': 'Delete a case with attachments',
        'DEL_018': 'Delete a case with multiple studies',
        'DEL_020': 'Compare PHP and C# delete responses',
        'DEL_021': 'Compare PHP and C# response status',
        'DEL_023': 'Measure delete request performance',
        'DEL_024': 'Verify handling of a non-DELETE method',
    }
    name = descriptions.get(scenario, DELETE_CASE_SCENARIOS.get(scenario, scenario).replace('_', ' '))
    title = f'{scenario} · {name}'
    if variant:
        title += f' · {variant}'
    elif scenario == 'DEL_024':
        title += f' · {method}'
    expected = spec.get('documented_rule', 'Verify the configured deletion contract and read-back state.')
    if scenario == 'DEL_024':
        expected = f'{method}: verify each service configured response and preserve observed case state.'
    return {'title': title, 'method': method, 'expected': expected}


STYLE = """
* { box-sizing: border-box; }
body { margin: 0; background: #fafafa; color: #263a55; font: 14px Arial, sans-serif; }
header { display:none; }
main { width:calc(100% - 52px); max-width:1600px; margin:30px auto; padding:0 0 40px; }
.eyebrow { color:#718198; font-size:13px; font-weight:bold; }
h1 { margin:0 0 26px; color:#344e70; font-size:29px; }
.muted { color:#718198; }
.latest-label { margin:0 0 10px; font-weight:bold; }
.latest-update { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:18px; padding:18px 20px; margin-bottom:30px; border:1px solid #cbd8e8; border-radius:5px; background:#fff; }
.metadata-label { display:block; margin-bottom:7px; color:#718198; font-size:12px; }
.metadata-value { color:#263a55; font-weight:bold; }
.module-tabs { display:flex; gap:8px; margin:0 0 10px; overflow-x:auto; border-bottom:1px solid #cbd8e8; white-space:nowrap; }
.module-tabs button { display:inline-flex; align-items:center; gap:9px; min-height:48px; padding:0 20px; border:1px solid #cbd8e8; border-bottom:0; border-radius:5px 5px 0 0; background:#fff; color:#263a55; font:inherit; font-weight:bold; white-space:nowrap; cursor:pointer; }
.module-tabs button.active { border-color:#78aaff; background:#eaf2ff; color:#1762bd; box-shadow:inset 0 -3px #5593ff; }
.tab-count { padding:3px 7px; border-radius:12px; background:#e8edf5; color:#425a76; font-size:12px; }
.module-tabs button.active .tab-count { background:#cde2ff; color:#1762bd; }
.stats { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:14px; margin:20px 0 28px; }
.stat { min-height:104px; padding:23px 16px 14px; border:1px solid #cbd8e8; border-top:4px solid #8995a4; border-radius:4px; background:#fff; text-align:left; cursor:pointer; color:#172f4d; }
.stat.passed { border-top-color:#35c990; } .stat.failed { border-top-color:#ff4c68; } .stat.skipped { border-top-color:#f2a51d; }
.stat strong { display:block; margin-top:7px; font-size:27px; }
.stat small { display:block; margin-top:3px; color:#718198; }
.stat.active { outline:2px solid #358bff; outline-offset:2px; }
.section-heading { margin:24px 0 8px; padding-bottom:12px; border-bottom:1px solid #cbd8e8; font-size:19px; color:#344e70; }
.section-heading:first-child { margin-top:8px; }
.test { margin:9px 0; border:1px solid #55d89e; border-radius:5px; background:#e8f6f0; overflow:hidden; }
.test.failed { border-color:#f5b5b5; background:#fff0f0; } .test.error { border-color:#f6d28b; background:#fff8e9; } .test.skipped { border-color:#e8d391; background:#fffbed; }
.test summary { display:flex; align-items:center; gap:14px; min-height:64px; padding:10px; cursor:pointer; list-style:none; }
.test summary::-webkit-details-marker { display:none; }
.badge { min-width:68px; padding:6px 8px; border-radius:3px; background:#178a58; color:white; text-align:center; font-size:11px; font-weight:bold; }
.failed .badge { background:#d33737; } .error .badge { background:#b77912; } .skipped .badge { background:#9a761b; }
.testcase { min-width:110px; color:#334d6b; font:12px monospace; font-weight:bold; }
.test-title { flex:1; font-weight:bold; } .duration { color:#718198; font-size:12px; }
.details { padding:16px; border-top:1px solid #d8e2e8; background:#fff; }
.details h3 { margin:12px 0 8px; font-size:14px; }
table { width:100%; min-width:1050px; table-layout:fixed; border-collapse:collapse; margin:8px 0 16px; }
th, td { padding:11px; border:1px solid #dce2e9; text-align:left; vertical-align:top; overflow-wrap:anywhere; }
th { background:#f0f3f7; } pre { margin:0; white-space:pre-wrap; overflow-wrap:anywhere; font:12px/1.5 monospace; }
.table-wrap { width:100%; overflow-x:auto; }
.api-column { width:23%; } .status-column { width:9%; } .inputs-column { width:28%; } .message-column { width:40%; }
table th:nth-child(1), table td:nth-child(1) { width:23%; }
table th:nth-child(2), table td:nth-child(2) { width:28%; }
table th:nth-child(3), table td:nth-child(3) { width:9%; }
table th:nth-child(4), table td:nth-child(4) { width:40%; }
table.with-body th:nth-child(1), table.with-body td:nth-child(1) { width:18%; }
table.with-body th:nth-child(2), table.with-body td:nth-child(2) { width:20%; }
table.with-body th:nth-child(3), table.with-body td:nth-child(3) { width:9%; }
table.with-body th:nth-child(4), table.with-body td:nth-child(4) { width:30%; }
table.with-body .body-column { width:23%; }
.details table.resolve-issue-api-table th:nth-child(1), .details table.resolve-issue-api-table td:nth-child(1) { width:21%; }
.details table.resolve-issue-api-table th:nth-child(2), .details table.resolve-issue-api-table td:nth-child(2) { width:24%; }
.details table.resolve-issue-api-table th:nth-child(3), .details table.resolve-issue-api-table td:nth-child(3) { width:55%; }
.message { min-width:0; } .status-code { font-weight:bold; }
.comparison-checks { margin: 12px 0 16px; padding: 12px; border: 1px solid #dce2e9; border-radius: 4px; background: #f7f9fc; }
.comparison-checks h3 { margin: 0 0 8px; }
.comparison-checks ul { margin: 0; padding-left: 20px; }
.comparison-checks li { margin: 5px 0; }
.comparison-checks .comparison-table { width:100%; min-width:660px; table-layout:fixed; background:#fff; }
.comparison-checks .comparison-table th, .comparison-checks .comparison-table td { padding:8px 9px; border-width:0 0 1px; }
.comparison-checks .comparison-table th { background:#fff; }
.comparison-checks .comparison-table th:nth-child(1), .comparison-checks .comparison-table td:nth-child(1) { width:2%; padding-right:4px; padding-left:4px; text-align:center; white-space:nowrap; }
.comparison-checks .comparison-table th:nth-child(2), .comparison-checks .comparison-table td:nth-child(2) { width:22%; }
.comparison-checks .comparison-table th:nth-child(3), .comparison-checks .comparison-table td:nth-child(3) { width:41%; }
.comparison-checks .comparison-table th:nth-child(4), .comparison-checks .comparison-table td:nth-child(4) { width:27%; }
.comparison-checks .comparison-table th:nth-child(5), .comparison-checks .comparison-table td:nth-child(5) { width:8%; text-align:center; white-space:nowrap; }
.comparison-result { display:inline-block; padding:3px 7px; border-radius:12px; background:#d8f3e4; color:#147a43; font-size:11px; white-space:nowrap; }
.comparison-result.info { background:#e7edf5; color:#40536a; }
.comparison-result.slow { background:#fde4d8; color:#a84316; }
.failure { padding:10px; border-left:3px solid #d33737; background:#fff5f5; color:#a51d1d; white-space:pre-wrap; }
.child-tests { margin:14px 0 0 18px; border-left:3px solid #dce2e9; padding-left:12px; }
.child-test { margin:8px 0; border:1px solid #dce2e9; border-radius:5px; background:#fbfcfe; }
.child-test summary { padding:10px 12px; cursor:pointer; font-weight:600; }
.child-test .child-content { padding:0 12px 12px; }
@media (max-width:720px) { main { width:calc(100% - 24px); margin-top:20px; } .test summary { flex-wrap:wrap; } .latest-update,.stats { grid-template-columns:repeat(2,minmax(0,1fr)); } }
"""


def _cell(value):
    return escape(str(value if value is not None else ""))


def _status(result):
    return {
        "passed": ("PASSED", "pass"),
        "failed": ("FAILED", "failed"),
        "error": ("ERROR", "error"),
        "skipped": ("SKIPPED", "skipped"),
    }.get(result, (result.upper(), "error"))


def _case_id(test):
    match = re.search(r"(?:CRI|DNR|DOC|RTA|ANL)-?\d+", test["name"])
    return match.group(0) if match else "TEST"


def _section(test):
    return str(test.get("section") or "Unassigned")


def _module_label(filename):
    stem = Path(str(filename)).stem
    if stem.startswith('test_'):
        stem = stem[5:]
    acronyms = {'api': 'API', 'ic': 'IC', 'ui': 'UI', 'php': 'PHP'}
    words = [word for word in stem.replace('-', '_').split('_') if word]
    return ' '.join(acronyms.get(word.lower(), word.capitalize()) for word in words) or 'Unassigned'


def _duration_label(seconds):
    total = max(0, int(float(seconds or 0)))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _report_case_id(test):
    """Return a canonical case ID, preferring one embedded in the scenario title."""
    title = str(test.get("title") or test.get("name") or "").strip()
    case_text = " ".join((title, str(test.get("case_id") or "").strip()))
    match = re.search(
        r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]*_TC_\d+|[A-Za-z][A-Za-z0-9]*[-_]\d+)(?=$|[-_ ])",
        case_text,
    )
    return match.group(1) if match else str(test.get("case_id") or "").strip()


def _summary_title(test):
    title = str(test.get("title") or test.get("name") or "Test").strip()
    case_id = _report_case_id(test)
    if case_id:
        title = re.sub(rf"(?<![A-Za-z0-9]){re.escape(case_id)}(?![A-Za-z0-9])", "", title, flags=re.IGNORECASE)
        title = re.sub(r"\s+([:|])\s+", r"\1 ", title)
        title = re.sub(r"^[\s·–—:|_-]+|[\s·–—:|_-]+$", "", title)
        title = re.sub(r"\s+", " ", title)
    return title or str(test.get("name") or "Test").strip()


def _report_tabs(results):
    module_counts = {}
    for test in results:
        module = _section(test)
        module_counts[module] = module_counts.get(module, 0) + 1

    tabs = [
        '<button type="button" class="module-tab active" data-module="__all__">'
        f'<span>All Modules</span><span class="tab-count">{len(results)}</span></button>'
    ]
    for module, count in module_counts.items():
        tabs.append(
            '<button type="button" class="module-tab" '
            f'data-module="{_cell(module)}"><span>{_cell(module)}</span>'
            f'<span class="tab-count">{count}</span></button>'
        )
    return ''.join(tabs)


def _api_rows(
    activity, show_body=False, combine_status_with_response=False,
    delete_case=False, dedupe_response=False, hide_delete_csharp_body=False,
):
    rows = []
    activity = [
        call for call in activity if not call.get("omit_from_report", False)
    ]
    shared_comparison = len(activity) == 2 and any(
        call.get("comparison_checks") for call in activity
    )

    def response_content(call):
        if call.get('omit_response_content'):
            message = call.get('summary_message') or call.get('response_message')
            return (
                _cell(redact(str(message))).replace('\n', '<br>')
                if message else 'Response omitted from report'
            )
        if delete_case:
            return _cell(redact(call.get("response_message") or "No response message")).replace("\n", "<br>")
        if hide_delete_csharp_body and (
            str(call.get('backend', '')).lower() == 'csharp'
            or 'c#' in str(call.get('operation', '')).lower()
        ):
            message = call.get('summary_message') or call.get('response_message')
            status = call.get('http_status')
            if not message and type(status) is int and 200 <= status < 300:
                message = 'Request completed successfully (HTTP status).'
            return _cell(redact(str(message or 'No response message'))).replace('\n', '<br>')
        message = "" if dedupe_response else _cell(call.get("response_message")).replace("\n", "<br>")
        body = call.get("response_body")
        if body is not None and show_body:
            try:
                parsed_body = json.loads(body) if isinstance(body, str) else body
            except (TypeError, ValueError):
                parsed_body = None

            if call.get("response_fields_only") and parsed_body is not None:
                return (
                    "<pre>"
                    f"{_cell(json.dumps(parsed_body, indent=2, ensure_ascii=False))}"
                    "</pre>"
                )

            if dedupe_response:
                response_message = str(
                    call.get("summary_message") or call.get("response_message") or ""
                ).strip()
                if parsed_body is not None and response_message:
                    def remove_repeated_message(value):
                        if isinstance(value, dict):
                            return {
                                key: remove_repeated_message(child)
                                for key, child in value.items()
                                if not (
                                    key.casefold() == "message"
                                    and str(child).strip() == response_message
                                )
                            }
                        if isinstance(value, list):
                            return [remove_repeated_message(child) for child in value]
                        return value

                    parsed_body = remove_repeated_message(parsed_body)
                    body = json.dumps(parsed_body, indent=2, ensure_ascii=False)
                elif isinstance(body, str) and body.strip() == response_message:
                    body = None
                message += (
                    '<div class="response-body"><strong>Response body</strong>'
                    f'<pre>{_cell(body)}</pre></div>'
                ) if body is not None else ""
            else:
                nested_content = parsed_body.get("content") if isinstance(parsed_body, dict) else None
                business_message = (
                    parsed_body.get("message") if isinstance(parsed_body, dict) else None
                ) or (nested_content.get("message") if isinstance(nested_content, dict) else None)
                if not delete_case and isinstance(parsed_body, dict) and business_message is not None and "response" in parsed_body:
                    # For update APIs, show the concise business response requested in
                    # the report while omitting unrelated envelope fields.
                    concise_body = {
                        "message": business_message,
                        "response": parsed_body["response"],
                    }
                    message = (
                        "<pre>"
                        f"{_cell(json.dumps(concise_body, indent=2, ensure_ascii=False))}"
                        "</pre>"
                    )
                else:
                    message += (
                        '<div class="response-body"><strong>Response body</strong>'
                        f'<pre>{_cell(body)}</pre></div>'
                    )
        verification = call.get("verification")
        if verification and not delete_case:
            message += (
                '<div class="comparison-checks"><h3>Verification</h3>'
                f'<p><span class="comparison-result">{_cell(verification)}</span></p>'
                '</div>'
            )
        message_heading = ""
        if call.get('response_message') or call.get('summary_message'):
            message_heading = (
                "<h5>API message</h5><pre>"
                f"{_cell(redact(str(call.get('summary_message') or call.get('response_message'))))}"
                "</pre>"
            )
        if (call.get('response_body') or call.get('body')) and not dedupe_response:
            message += (
                "<h5>API response</h5><pre>"
                f"{_cell(redact(str(call.get('response_body') or call.get('body'))))}"
                "</pre>"
            )
        return message_heading + message

    for index, call in enumerate(activity):
        if call.get('message_only'):
            message = redact(str(call.get('response_message') or call.get('summary_message') or 'No response message'))
            rows.append(f'<tr><td colspan="4" class="message"><h5>API response message</h5><pre>{_cell(message)}</pre></td></tr>')
            continue
        inputs = call.get("inputs", {})
        message = response_content(call)
        if shared_comparison and index == 0:
            other_message = response_content(activity[1])
            if other_message != message:
                message = (
                    f"<strong>PHP:</strong> {message}<br><br>"
                    f"<strong>C#:</strong> {other_message}"
                )
            if combine_status_with_response:
                message = (
                    '<div class="status-code"><strong>PHP HTTP status:</strong> '
                    f'{_cell(activity[0].get("http_status"))}</div>'
                    '<div class="status-code"><strong>C# HTTP status:</strong> '
                    f'{_cell(activity[1].get("http_status"))}</div><br>'
                    f"{message}"
                )
            message_cell = f'<td class="message" rowspan="2">{message}{_comparison_checks(activity)}</td>'
        elif shared_comparison:
            message_cell = ""
        else:
            if combine_status_with_response:
                message = (
                    '<div class="status-code"><strong>HTTP status:</strong> '
                    f'{_cell(call.get("http_status"))}</div><br>{message}'
                )
            message_cell = f'<td class="message">{message}</td>'
        status_cell = (
            "" if combine_status_with_response
            else f'<td class="status-code"><strong>HTTP {_cell(call.get("http_status"))}</strong></td>'
        )
        rows.append(
            "<tr>"
            f"<td>{_cell(call.get('operation'))}<br><code>{_cell(call.get('method'))} "
            f"{_cell(call.get('url'))}</code></td>"
            f"<td><pre>{_cell(json.dumps(inputs, indent=2, ensure_ascii=False) if inputs is not None else '')}</pre></td>"
            f"{status_cell}"
            f"{message_cell}"
            "</tr>"
        )
    if not rows:
        column_count = 3 if combine_status_with_response else 4
        if delete_case:
            return f'<tr><td colspan="{column_count}" class="muted">Delete Case API was not called; see the failure details for the reason.</td></tr>'
        return f'<tr><td colspan="{column_count}" class="muted">No API calls recorded; the test may have stopped before sending a request or used offline mocks.</td></tr>'
    return "".join(rows)


def _comparison_checks(activity):
    comparison = next((call.get("comparison_table") for call in activity
                       if call.get("comparison_table")), None)
    if comparison:
        rows = []
        for number, row in enumerate(comparison["rows"], 1):
            status = row["status"]
            status_class = status.lower() if status in {"INFO", "SLOW"} else ""
            status_cell = "—" if status == "—" else (
                f'<span class="comparison-result {status_class}">{_cell(status)}</span>'
            )
            rows.append(
                f"<tr><td>{number}</td><td>{_cell(row['label'])}</td>"
                f"<td>{_cell(row['php'])}</td><td>{_cell(row['csharp'])}</td>"
                f"<td>{status_cell}</td></tr>"
            )
        overall = (
            "All functional checks passed"
            if comparison["functional_passed"]
            else "One or more functional checks failed"
        )
        return (
            '<div class="comparison-checks"><h3>PHP vs C# Comparison Test Results</h3>'
            f'<p><span class="comparison-result">{_cell(overall)}</span></p>'
            '<div class="table-wrap"><table class="comparison-table"><thead><tr>'
            '<th>#</th><th>Comparison / Test Case</th><th>PHP Result</th>'
            '<th>C# Result</th><th>Status</th></tr></thead><tbody>'
            f"{''.join(rows)}</tbody></table></div></div>"
        )
    checks = next((call.get("comparison_checks") for call in activity
                   if call.get("comparison_checks")), None)
    if not checks:
        return ""
    items = []
    for line in checks.splitlines():
        if not line:
            continue
        if " — Response message: PHP: " in line and "; C#: " in line:
            label, messages = line.split(" PHP: ", 1)
            php, csharp = messages.split("; C#: ", 1)
            items.append(
                f"<li>{_cell(label)}<br>PHP: {_cell(php)}<br>C#: {_cell(csharp)}</li>"
            )
        else:
            items.append(f"<li>{_cell(line)}</li>")
    items = "".join(items)
    return f'<div class="comparison-checks"><h3>Comparison checks</h3><ul>{items}</ul></div>'


def render_report(results, report_name="Test"):
    if isinstance(results, dict):
        if 'title' in results or 'nodeid' in results:
            results = [results]
        else:
            results = list(results.values())
    normalized = []
    for test in results:
        if not isinstance(test, dict):
            continue
        item = dict(test)
        # Also discard older cached Unassign harness checks that predate the
        # collection-time filter above. Functional Unassign scenarios carry
        # their config-backed Test Scenario property.
        if (
            'test_unassign_case.py' in str(item.get('nodeid') or '')
            and not (item.get('properties') or {}).get('Test Scenario')
        ):
            continue
        outcome = item.get('result') or item.get('outcome') or 'passed'
        item['result'] = {
            'pass': 'passed',
            'passed': 'passed',
            'fail': 'failed',
            'failed': 'failed',
            'error': 'error',
            'skip': 'skipped',
            'skipped': 'skipped',
        }.get(outcome, outcome)
        item.setdefault('title', item.get('name', 'Test'))
        item.setdefault('method', 'TEST')
        item.setdefault('actual', '')
        item.setdefault('expected', '')
        item.setdefault('error', '')
        item.setdefault('properties', {})
        item.setdefault('responses', [])
        if item['result'] != 'skipped':
            item['error'] = _assertion_error_text(item['error'])
        item['children'] = [
            {**child, 'error': _assertion_error_text(child.get('error', ''))}
            if isinstance(child, dict) else child
            for child in item.get('children', [])
        ]
        for field in ('title', 'method', 'actual', 'expected', 'error', 'name', 'description'):
            if isinstance(item.get(field), str):
                item[field] = redact(item[field])
        if not item.get('api_activity') and item.get('executions'):
            activity = []
            for execution in item['executions']:
                if not isinstance(execution, dict):
                    continue
                for call in execution.get('responses', []) or []:
                    if not isinstance(call, dict):
                        continue
                    backend = call.get('backend')
                    operation = (
                        f"{'PHP' if backend == 'php' else 'C#' if backend == 'csharp' else 'API'}"
                        f" · {call.get('method', 'TEST')}"
                        if backend in ('php', 'csharp')
                        else call.get('backend', 'API response')
                    )
                    activity.append({
                        'operation': operation,
                        'method': call.get('method', 'TEST'),
                        'url': call.get('url', ''),
                        'http_status': call.get('status'),
                        'response_message': call.get('summary_message')
                        or call.get('response_message')
                        or '; '.join(call.get('messages', [])),
                        'response_body': call.get('response_body') or call.get('body'),
                        'inputs': call.get('inputs', {}),
                    })
            item['api_activity'] = activity
        if not item.get('api_activity'):
            item['api_activity'] = [
                {
                    'operation': (
                        f"{'PHP' if call.get('backend') == 'php' else 'C#' if call.get('backend') == 'csharp' else 'API'}"
                        f" · {call.get('method', 'TEST')}"
                        if call.get('backend') in ('php', 'csharp')
                        else call.get('backend', 'API response')
                    ),
                    'method': call.get('method', 'TEST'),
                    'url': call.get('url', ''),
                    'http_status': call.get('status'),
                    'response_message': call.get('response_message')
                    or '; '.join(call.get('messages', [])),
                    'response_body': call.get('response_body') or call.get('body'),
                    'inputs': call.get('inputs', {}),
                }
                for call in item['responses']
            ]
        # Enforce PUT-only display at render time too, including cached report
        # results created before the pytest collection filter was applied.
        if (
            'test_case_type.py' in str(item.get('nodeid', ''))
            or str(item.get('section', '')).casefold() == 'case type'
        ):
            item['api_activity'] = [
                call for call in item['api_activity']
                if str(call.get('method', '')).upper() == 'PUT'
            ]
            item['method'] = 'PUT'
        item.setdefault('case_id', item.get('nodeid', 'TEST').rsplit('::', 1)[-1].split('[', 1)[0])
        item.setdefault('name', item['title'])
        item.setdefault('description', item.get('actual') or item['title'])
        normalized.append(item)
    results = normalized
    live_results = [result for result in results if result.get('is_live') is not False]
    offline_results = [result for result in results if result.get('is_live') is False]
    if live_results and offline_results:
        results = live_results

    live_variant_groups = {}
    for result in results:
        if result.get('is_live') is not True:
            continue
        nodeid = str(result.get('nodeid') or '')
        base = nodeid.rsplit('::', 1)[-1].split('[', 1)[0] if '[' in nodeid else ''
        if base:
            live_variant_groups.setdefault(base, []).append(result)

    deduplicated = []
    seen_variant_bases = set()
    for result in results:
        # Reassign Case parametrizes one pytest function with distinct
        # specification IDs. Keep those rows separate so every REASSIGN_###
        # remains visible as its own report test case.
        if (
            result.get('is_live') is not True
            or (result.get('properties') or {}).get('report_case_id')
        ):
            deduplicated.append(result)
            continue
        nodeid = str(result.get('nodeid') or '')
        base = nodeid.rsplit('::', 1)[-1].split('[', 1)[0] if '[' in nodeid else ''
        if base:
            if base in seen_variant_bases:
                continue
            seen_variant_bases.add(base)
            variants = live_variant_groups[base]
            outcome_set = {variant['result'] for variant in variants}
            synthesized = dict(result)
            if 'failed' in outcome_set:
                synthesized['result'] = 'failed'
                synthesized['error'] = next((variant.get('error') for variant in variants
                                             if variant['result'] == 'failed'), '')
            elif 'skipped' in outcome_set:
                synthesized['result'] = 'skipped'
            elif 'error' in outcome_set:
                synthesized['result'] = 'error'
            title = str(synthesized.get('title') or synthesized.get('name') or base)
            base_title = title.rsplit(' (', 1)[0] if ' (' in title else title
            synthesized['title'] = base_title
            synthesized['name'] = base_title
            synthesized['description'] = (
                f"{base_title} — {synthesized['error']}"
                if synthesized.get('error') else base_title
            )
            deduplicated.append(synthesized)
        else:
            deduplicated.append(result)
    results = deduplicated

    grouped = {}
    for test in results:
        grouped.setdefault(_section(test), []).append(test)

    cards = []
    seen_live_operations = set()
    for section, section_results in grouped.items():
        section_prefix = next(
            (
                (match.group(1) or match.group(2)).upper()
                for test in section_results
                if (match := re.match(
                    r"^([A-Za-z][A-Za-z0-9]*_TC)_\d+|^([A-Za-z][A-Za-z0-9]*)[-_]\d+",
                    _report_case_id(test),
                ))
            ),
            None,
        )
        for tc_number, test in enumerate(section_results, start=1):
            prefix = section_prefix or "TC"
            explicit_account_id = _report_case_id(test) if section == 'Account' else ''
            test['tc_number'] = (
                explicit_account_id if re.fullmatch(r'TC-\d{3}', explicit_account_id) else
                f'{prefix}_{tc_number:02d}' if prefix.endswith("_TC")
                else f'{prefix}-{tc_number:03d}'
            )
        cards.append(
            f'<h2 class="section-heading" data-section-heading="{_cell(section)}">'
            f'{_cell(section)}'
            "</h2>"
        )
        live_variants = {}
        for variant in section_results:
            nodeid = str(variant.get('nodeid') or '')
            live_key = nodeid.rsplit('::', 1)[-1].split('[', 1)[0] if '[' in nodeid else ''
            if variant.get('is_live') is True and live_key:
                live_variants.setdefault(live_key, []).append(variant)
        for test in section_results:
            nodeid = str(test.get('nodeid') or '')
            live_key = nodeid.rsplit('::', 1)[-1].split('[', 1)[0] if '[' in nodeid else ''
            if test.get('is_live') is True and live_key:
                if live_key in seen_live_operations:
                    continue
                seen_live_operations.add(live_key)
                variants = live_variants.get(live_key, [])
                outcome_set = {variant['result'] for variant in variants}
                if 'failed' in outcome_set:
                    test['result'] = 'failed'
                    test['error'] = next((variant.get('error') for variant in variants
                                          if variant['result'] == 'failed'), '')
                elif 'skipped' in outcome_set:
                    test['result'] = 'skipped'
                elif 'error' in outcome_set:
                    test['result'] = 'error'
                title = str(test.get('title') or test.get('name') or '')
                if ' (' in title:
                    base_title = title.rsplit(' (', 1)[0]
                    test['title'] = base_title
                    test['name'] = base_title
                    test['description'] = (
                        f"{base_title} — {test['error']}" if test.get('error') else base_title
                    )
            label, css_class = _status(test["result"])
            activity = test.get("api_activity", [])
            if test["result"] == "skipped" and not activity:
                activity = [{
                    "operation": "No reportable API request",
                    "method": "—",
                    "response_message": (
                        "No reportable API calls are available for this skipped scenario; setup calls may have occurred."
                    ),
                    "inputs": {},
                }]
            error = test.get("error")
            secondary_title = test.get("description") or test.get("name") or ""
            if secondary_title and secondary_title in str(test.get("title", "")):
                secondary_title = ""
            show_body = any("response_body" in call for call in activity)
            resolve_style = report_name == "Resolve_Issue"
            api_table_class = (
                "resolve-issue-api-table" if resolve_style else ""
            )
            if resolve_style:
                api_table_columns = (
                    '<col class="api-column"><col class="inputs-column">'
                    '<col class="message-column">'
                )
                api_table_headers = (
                    "<th>API</th><th>Inputs</th>"
                    "<th>HTTP status / Response and verification</th>"
                )
            else:
                api_table_columns = (
                    '<col class="api-column"><col class="inputs-column">'
                    '<col class="status-column"><col class="message-column">'
                )
                api_table_headers = (
                    "<th>API</th><th>Inputs</th><th>HTTP status</th>"
                    "<th>Response message / API messages</th>"
                )
            display_status = css_class
            filter_status = css_class
            children_html = ""
            for child in test.get("children", []):
                child_label, child_css = _status(child["result"])
                child_error = child.get("error")
                children_html += (
                    f'<details class="child-test {child_css}"><summary>'
                    f'<span class="badge">{child_label}</span> '
                    f'{_cell(child["description"])}</summary>'
                    '<div class="child-content"><h3>API calls, inputs and responses</h3>'
                    '<div class="table-wrap"><table><thead><tr><th>API</th>'
                    '<th>Inputs</th><th>HTTP status</th><th>Response</th></tr></thead><tbody>'
                    f'{_api_rows(child.get("api_activity", []), show_body=False, dedupe_response=True)}</tbody></table></div>'
                    + (f'<h3>Failure details</h3><div class="failure"><pre>{_cell(child_error)}</pre></div>'
                       if child_error and child["result"] in {"failed", "error"} else "")
                    + '</div></details>'
                )
            if children_html:
                children_html = f'<div class="child-tests"><h3>Related endpoint checks</h3>{children_html}</div>'
            cards.append(
                '<article class="operation ' + css_class + '" '
                + f'data-section="{_cell(section)}" data-result="{_cell(test["result"])}">'
                + f'<details class="test {display_status}" data-status="{filter_status}" '
                + f'data-result="{_cell(test["result"])}" '
                + f'data-section="{_cell(section)}">'
                + "<summary>"
                + f'<span class="badge">{label}</span>'
                + f'<span class="testcase">{_cell(test["tc_number"])}</span>'
                + (
                    f'<span class="testcase">{_cell(_report_case_id(test))}</span>'
                    if not section_prefix and _report_case_id(test)
                    else ""
                )
                + f'<span class="test-title">{_cell(_summary_title(test))}</span>'
                + f'<span class="duration">{_duration_label(test.get("duration"))}</span>'
                + "</summary>"
                '<div class="details">'
                f'<p class="muted">{_cell(test["name"])}</p>'
                "<h3>API calls, inputs and responses</h3>"
                f'<div class="table-wrap"><table class="{api_table_class}"><colgroup>'
                f"{api_table_columns}</colgroup><thead><tr>{api_table_headers}"
                + f"</tr></thead><tbody>{_api_rows(activity, show_body, resolve_style, report_name == 'Delete_case', True, section == 'Delete Case')}</tbody></table></div>"
                + (
                    '<h3>Failure details</h3>'
                    f'<div class="failure"><pre>{_cell(error)}</pre></div>'
                    if error and test["result"] in {"failed", "error", "skipped"}
                    else ""
                )
                + (_comparison_checks(activity) if len(activity) != 2 else "")
                + children_html
                + "</div></details></article>"
            )

    report_title = f"{report_name} Test Report"
    generated = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime(
        "%d %b %Y, %I:%M:%S %p IST"
    )
    passed_count = sum(test["result"] == "passed" for test in results)
    failed_count = sum(test["result"] == "failed" for test in results)
    error_count = sum(test["result"] == "error" for test in results)
    skipped_count = sum(test["result"] == "skipped" for test in results)
    tabs = _report_tabs(results)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_cell(report_title)}</title><style>{STYLE}</style></head>
<body><main>
<h1>DocPanel UI Test Report</h1>
<div class="latest-label">Latest update</div>
<section class="latest-update" aria-label="Latest report update">
  <div><span class="metadata-label">Environment</span><span class="metadata-value">UAT</span></div>
  <div><span class="metadata-label">Date and time (IST)</span><span class="metadata-value">{_cell(generated)}</span></div>
</section>
<nav class="module-tabs" aria-label="Report modules">{tabs}</nav>
<section class="stats" aria-label="Test result summary">
  <button type="button" class="stat active" data-filter="all">Total<strong>{len(results)}</strong></button>
  <button type="button" class="stat passed" data-filter="passed">Passed<strong>{passed_count}</strong></button>
  <button type="button" class="stat failed" data-filter="failed">Failed<strong>{failed_count + error_count}</strong><small>{failed_count} failed · {error_count} errors</small></button>
  <button type="button" class="stat skipped" data-filter="skipped">Skipped<strong>{skipped_count}</strong></button>
</section>
<section id="tests">{"".join(cards)}</section>
<script>
let activeModule = '__all__';
let activeResult = 'all';
function updateReportFilters() {{
  const rows = [...document.querySelectorAll('.operation')];
  const visibleRows = [];
  rows.forEach(row => {{
    const moduleMatches = activeModule === '__all__' || row.dataset.section === activeModule;
    const result = row.dataset.result;
    const resultMatches = activeResult === 'all' || result === activeResult ||
      (activeResult === 'failed' && result === 'error');
    row.hidden = !(moduleMatches && resultMatches);
    if (!row.hidden) visibleRows.push(row);
  }});
  document.querySelectorAll('.section-heading').forEach(heading => {{
    heading.hidden = activeModule !== '__all__' && heading.dataset.sectionHeading !== activeModule;
  }});
  const counts = {{all: visibleRows.length, passed: 0, failed: 0, error: 0, skipped: 0}};
  visibleRows.forEach(row => {{ counts[row.dataset.result] = (counts[row.dataset.result] || 0) + 1; }});
  document.querySelectorAll('.stat').forEach(card => {{
    const filter = card.dataset.filter;
    card.querySelector('strong').textContent = filter === 'failed'
      ? counts.failed + counts.error : counts[filter];
    card.classList.toggle('active', filter === activeResult);
    const small = card.querySelector('small');
    if (small) small.textContent = counts.failed + ' failed · ' + counts.error + ' errors';
  }});
}}
document.querySelectorAll('.module-tab').forEach(tab => tab.addEventListener('click', () => {{
  activeModule = tab.dataset.module;
  document.querySelectorAll('.module-tab').forEach(item => item.classList.toggle('active', item === tab));
  updateReportFilters();
}}));
document.querySelectorAll('.stat').forEach(card => card.addEventListener('click', () => {{
  activeResult = card.dataset.filter;
  updateReportFilters();
}}));
updateReportFilters();
</script>
</main></body></html>"""


def write_report(results, report_path):
    if isinstance(results, dict):
        if 'title' in results or 'nodeid' in results:
            results = [results]
        else:
            nested = []
            for value in results.values():
                if isinstance(value, dict):
                    nested.extend([value] if 'title' in value or 'nodeid' in value else value.values())
                elif isinstance(value, list):
                    nested.extend(value)
            results = nested
    path = Path(report_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_report(results, path.stem), encoding="utf-8")
    return path


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    config = getattr(session, 'config', session)
    option = getattr(config, 'option', None)
    if option is not None and getattr(option, 'collectonly', False):
        return

    current_results = getattr(config, '_all_test_results', [])
    all_test_results = _merge_cached_module_results(config, current_results)
    rootpath = getattr(config, 'rootpath', Path.cwd())
    reports_dir = rootpath / 'reports'
    report_path = reports_dir / 'All_Modules.html'
    if all_test_results:
        write_report(all_test_results, report_path)

    # Keep a single current report in the project reports directory.
    if reports_dir.is_dir():
        for old_report in reports_dir.glob('*.html'):
            if old_report != report_path:
                old_report.unlink()

    written = [report_path] if all_test_results else []
    if written:
        destination = os.environ.get('IC_REPORT_DESTINATION')
        if destination and Path(destination).resolve() != report_path.resolve():
            output = Path(destination)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(report_path.read_bytes())
            written.append(output)
        print(f'API HTML report saved to {report_path}')
    setattr(config, '_written_report_paths', written)


def _merge_cached_module_results(config, current_results):
    """Retain the latest results for modules run in earlier pytest sessions."""
    cache = getattr(config, 'cache', None)
    if cache is None or not current_results:
        return current_results

    cache_key = 'swagger_report/latest_results_by_module'
    cached_results = cache.get(cache_key, {})
    if not isinstance(cached_results, dict):
        cached_results = {}

    current_by_module = {}
    for result in current_results:
        module = _section(result)
        current_by_module.setdefault(module, []).append(_report_cache_safe(result))

    # Replace modules executed in this session and retain the others.
    merged_by_module = {
        module: results
        for module, results in cached_results.items()
        if isinstance(results, list) and module not in current_by_module
    }
    merged_by_module.update(current_by_module)
    # Discard the old name for the configured merge runner once current
    # Merge Case results exist; otherwise stale duplicate statuses remain.
    if 'Merge Case' in merged_by_module:
        merged_by_module.pop('Merge Configured', None)
    cache.set(cache_key, merged_by_module)
    return [result for results in merged_by_module.values() for result in results]


def _report_cache_safe(value, key=''):
    """Keep cached report data JSON-safe and redact sensitive named fields."""
    if any(secret in key.lower() for secret in ('token', 'password', 'authorization', 'secret')):
        return '[REDACTED]'
    if isinstance(value, dict):
        return {str(name): _report_cache_safe(item, str(name)) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_report_cache_safe(item) for item in value]
    if isinstance(value, str):
        return redact(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(str(value))


# Offline report regression checks live here so this remains the report
# generator's single maintained source. Run them with:
# python3 -m pytest --override-ini python_files=swagger_report.py swagger_report.py
def _report_test_config():
    with (ROOT / 'config.json').open(encoding='utf-8') as config_file:
        return json.load(config_file)


def _report_test_result(filename):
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


def test_delete_report_shows_csharp_message_without_response_body():
    test = _report_test_result('test_Delete_case.py')
    test['section'] = 'Delete Case'
    test['api_activity'] = [
        {'operation': 'API request (C#)', 'response_message': 'Case retrieved',
         'response_body': '{"patient": "private-csharp-data"}'},
        {'operation': 'API request (PHP)', 'response_message': 'PHP response',
         'response_body': '{"case": "php-body"}'},
    ]
    output = render_report([test], 'All_Modules')
    assert 'Case retrieved' in output
    assert 'private-csharp-data' not in output
    assert 'php-body' in output


def test_delete_csharp_missing_message_uses_http_success_only_for_2xx():
    success = {'operation': 'API request (C#)', 'http_status': 200,
               'response_body': '{"data": "private"}'}
    failed = {'operation': 'API request (C#)', 'http_status': 400,
              'response_body': '{"error": "private"}'}
    success_row = _api_rows([success], show_body=True, hide_delete_csharp_body=True)
    failure_row = _api_rows([failed], show_body=True, hide_delete_csharp_body=True)
    assert 'Request completed successfully (HTTP status).' in success_row
    assert 'private' not in success_row
    assert 'completed successfully' not in failure_row


def test_reports_redact_secrets_and_escape_html(monkeypatch):
    config = _report_test_config()
    monkeypatch.setenv(config['DELETE_CASE_CONFIG']['token_env'], 'ic-token-check')
    monkeypatch.setenv(config['UNASSIGN_CONFIG']['ui']['password_env'], 'ic-password-check')
    output = render_report([_report_test_result('test_delete_case.py')])
    assert 'ic-token-check' not in output
    assert 'ic-password-check' not in output
    assert '&lt;script&gt;injection&lt;/script&gt;' in output


def test_case_type_report_captures_backend_inputs_and_responses():
    from types import SimpleNamespace
    import importlib.util
    import requests

    module_path = ROOT / 'tests' / 'test_case_type.py'
    spec = importlib.util.spec_from_file_location('_swagger_report_case_type_test', module_path)
    case_type = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(case_type)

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
        case_type.capture_case_type_response(item, response, backend)
        responses.append(item._api_responses[-1])

    output = render_report([{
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


def test_only_consolidated_report_is_written_and_stale_reports_are_removed(tmp_path):
    from types import SimpleNamespace

    reports_dir = tmp_path / 'reports'
    reports_dir.mkdir()
    (reports_dir / 'Analytics.html').write_text('stale module report')
    (reports_dir / 'test_case_type.html').write_text('stale module report')
    session = SimpleNamespace(items=[], config=SimpleNamespace(
        rootpath=tmp_path,
        option=SimpleNamespace(collectonly=False),
        _all_test_results=[{
            **_report_test_result('test_new_module.py'),
            'title': 'Future module test was included',
            'section': 'Future Module',
        }],
        getoption=lambda name: 'reports/combined.html' if name == '--swagger-html' else None,
    ))
    pytest_sessionfinish(session, 0)
    paths = set(session.config._written_report_paths)
    assert paths == {tmp_path / 'reports' / 'All_Modules.html'}
    assert tmp_path / 'reports' / 'All_Modules.html' in paths
    consolidated = (tmp_path / 'reports' / 'All_Modules.html').read_text()
    assert 'Future module test was included' in consolidated
    assert sorted(path.name for path in reports_dir.glob('*.html')) == ['All_Modules.html']


def test_collection_does_not_write_reports(tmp_path):
    from types import SimpleNamespace

    session = SimpleNamespace(config=SimpleNamespace(option=SimpleNamespace(collectonly=True)))
    pytest_sessionfinish(session, 0)
    assert not list(tmp_path.iterdir())


def test_variant_failures_are_grouped_into_one_operation():
    first = _report_test_result('test_merge_case.py')
    first.update(title='POS-02 · Verify merge eligibility (eligible)', is_live=True,
                 nodeid='tests/test_merge_case.py::test_merge_eligibility[POS-02-eligible]')
    second = {**first, 'title': 'POS-02 · Verify merge eligibility (ineligible)',
              'nodeid': 'tests/test_merge_case.py::test_merge_eligibility[POS-02-ineligible]',
              'outcome': 'failed', 'error': 'AssertionError: Validation mismatch'}
    offline = {**first, 'title': 'Offline regression · example', 'is_live': False,
               'nodeid': 'tests/test_merge_case.py::test_internal', 'method': 'OFFLINE'}
    output = render_report([first, second, offline])
    assert 'Total<strong>1</strong>' in output
    assert 'Failed<strong>1</strong>' in output
    assert 'Passed<strong>0</strong>' in output
    assert output.count('<article class="operation ') == 1
    assert 'Validation mismatch' in output
    assert 'Offline regression' not in output


def test_grouped_backend_skip_is_not_counted_as_pass():
    first = _report_test_result('test_case_type.py')
    first.update(title='CT_001 · Routine case type', is_live=True,
                 nodeid='tests/test_case_type.py::test_update[CT_001-php]')
    second = {**first, 'nodeid': 'tests/test_case_type.py::test_update[CT_001-csharp]',
              'outcome': 'skipped'}
    output = render_report([first, second])
    assert 'Total<strong>1</strong>' in output
    assert 'Skipped<strong>1</strong>' in output
    assert 'Passed<strong>0</strong>' in output


def test_unconfigured_test_file_is_captured_for_consolidated_report():
    from types import SimpleNamespace

    item = SimpleNamespace(
        path=ROOT / 'tests' / 'test_future_module.py',
        nodeid='tests/test_future_module.py::test_future_case[NEW-001]',
        name='test_future_case[NEW-001]',
        function=SimpleNamespace(__doc__='New future case scenario'),
        callspec=SimpleNamespace(params={}, id='NEW-001'),
        user_properties=[('Scenario', 'NEW-001 - New future case scenario')],
        api_activity=[{
            'operation': 'Future API', 'method': 'GET',
            'url': 'https://example.test/future', 'status': 200,
            'response_message': 'OK', 'inputs': {},
        }],
        config=SimpleNamespace(_all_test_results=[]),
        get_closest_marker=lambda name: None,
    )
    for when in ('setup', 'call', 'teardown'):
        _collect_all_test_result(item, SimpleNamespace(
            when=when, outcome='passed', duration=0.1, longreprtext=''
        ))

    assert len(item.config._all_test_results) == 1
    result = item.config._all_test_results[0]
    assert result['section'] == 'Future Module'
    assert 'test_future_module.py' not in result['name']
    assert result['case_id'] == 'NEW-001'
    assert result['api_activity'][0]['http_status'] == 200
    report = render_report(item.config._all_test_results)
    assert 'data-module="Future Module"' in report
    assert 'All Modules' in report


def test_merge_report_replaces_obsolete_cached_section():
    from types import SimpleNamespace

    class Cache:
        def get(self, key, default):
            return {'Merge Configured': [{'section': 'Merge Configured', 'result': 'skipped'}],
                    'View Docs': [{'section': 'View Docs', 'result': 'passed'}]}

        def set(self, key, value):
            self.saved = value

    cache = Cache()
    current = [{'section': 'Merge Case', 'result': 'passed'}]
    merged = _merge_cached_module_results(SimpleNamespace(cache=cache), current)
    assert {row['section'] for row in merged} == {'Merge Case', 'View Docs'}
    assert 'Merge Configured' not in cache.saved
