import json
import os
import re
from html import escape
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env', override=False)


def pytest_addoption(parser):
    parser.addoption('--run-live', action='store_true', help='Run live UAT tests, including mutations and deletions')
    parser.addoption('--swagger-html', metavar='PATH', help='Write the Swagger-style API report to this path')


def pytest_collection_modifyitems(config, items):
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
body { margin: 0; background: #f7f8fa; color: #233044; font: 14px Arial, sans-serif; }
header { height: 66px; padding: 0 max(calc((100% - 1600px) / 2), 24px); display:flex; align-items:center; gap:12px; background:#1b1b1b; color:#fff; }
.logo { display:grid; place-items:center; width:32px; height:32px; border-radius:6px; background:#80c900; color:#132000; font-weight:bold; }
main { width:calc(100% - 64px); max-width:1600px; margin:30px auto; padding:0 10px 40px; }
.eyebrow { color:#718198; font-size:11px; font-weight:bold; letter-spacing:1px; }
h1 { margin:8px 0; font-size:27px; }
.intro, .muted { color:#718198; }
.stats { display:grid; grid-template-columns:repeat(5,1fr); gap:10px; margin:24px 0 16px; }
.stat { min-height:88px; padding:14px; border:1px solid #dce2e9; border-top:3px solid #516579; border-radius:5px; background:#fff; }
.stat.pass { border-top-color:#35c58b; } .stat.fail { border-top-color:#ef4444; } .stat.error { border-top-color:#f59e0b; } .stat.skip { border-top-color:#d49b20; }
.stat strong { display:block; margin-top:8px; font-size:24px; }
.toolbar { display:flex; gap:10px; margin:18px 0 8px; }
input, select, button { min-height:38px; padding:8px 11px; border:1px solid #cbd4df; border-radius:4px; background:#fff; color:#243246; }
input { flex:1; } button { cursor:pointer; } button:hover { background:#edf4fc; }
.summary { margin:8px 0 20px; color:#718198; font-size:12px; }
.section-heading { margin:24px 0 8px; padding-bottom:8px; border-bottom:2px solid #dce2e9; font-size:18px; }
.section-heading:first-child { margin-top:8px; }
.section-count { color:#718198; font-size:12px; font-weight:normal; }
.test { margin:9px 0; border:1px solid #b9e8d1; border-radius:5px; background:#e9f7f0; overflow:hidden; }
.test.failed { border-color:#f5b5b5; background:#fff0f0; } .test.error { border-color:#f6d28b; background:#fff8e9; } .test.skipped { border-color:#e8d391; background:#fffbed; }
.test summary { display:flex; align-items:center; gap:12px; min-height:52px; padding:10px; cursor:pointer; list-style:none; }
.test summary::-webkit-details-marker { display:none; }
.badge { min-width:68px; padding:6px 8px; border-radius:3px; background:#178a58; color:white; text-align:center; font-size:11px; font-weight:bold; }
.failed .badge { background:#d33737; } .error .badge { background:#b77912; } .skipped .badge { background:#9a761b; }
.case-id { font: bold 12px monospace; color:#42546b; }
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
@media (max-width:720px) { main { width:calc(100% - 24px); margin-top:20px; } .stats { grid-template-columns:repeat(2,1fr); } .toolbar { flex-wrap:wrap; } .test summary { flex-wrap:wrap; } }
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


def _api_rows(activity, show_body=False, combine_status_with_response=False, delete_case=False):
    rows = []
    activity = [
        call for call in activity if not call.get("omit_from_report", False)
    ]
    shared_comparison = len(activity) == 2 and any(
        call.get("comparison_checks") for call in activity
    )

    def response_content(call):
        if delete_case:
            return _cell(redact(call.get("response_message") or "No response message")).replace("\n", "<br>")
        message = _cell(call.get("response_message")).replace("\n", "<br>")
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
        if call.get('response_body') or call.get('body'):
            message += (
                "<h5>API response</h5><pre>"
                f"{_cell(redact(str(call.get('response_body') or call.get('body'))))}"
                "</pre>"
            )
        return message_heading + message

    for index, call in enumerate(activity):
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
        if result.get('is_live') is not True:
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

    grouped_live = {}
    for result in results:
        if result.get('is_live') is not True:
            continue
        nodeid = str(result.get('nodeid') or result.get('name') or result['title'])
        base = nodeid.rsplit('::', 1)[-1].split('[', 1)[0]
        title = str(result.get('title') or result.get('name') or base)
        grouped_title = title.split(' · ', 1)[0] if ' · ' in title else title
        key = base if base != 'TEST' else grouped_title
        grouped_live.setdefault(key, []).append(result)

    if grouped_live:
        grouped_outcomes = []
        for variants in grouped_live.values():
            outcome_set = {variant['result'] for variant in variants}
            if 'failed' in outcome_set:
                grouped_outcomes.append('failed')
            elif 'skipped' in outcome_set:
                grouped_outcomes.append('skipped')
            elif 'error' in outcome_set:
                grouped_outcomes.append('error')
            elif 'passed' in outcome_set:
                grouped_outcomes.append('passed')
            else:
                grouped_outcomes.append('skipped')
        totals = {
            state: grouped_outcomes.count(state)
            for state in ('passed', 'failed', 'error', 'skipped')
        }
        total_count = len(grouped_outcomes)
    else:
        totals = {
            state: sum(result['result'] == state for result in results)
            for state in ('passed', 'failed', 'error', 'skipped')
        }
        total_count = len(results)
    grouped = {}
    for test in results:
        grouped.setdefault(_section(test), []).append(test)

    cards = []
    section_names = []
    seen_live_operations = set()
    for section, section_results in grouped.items():
        section_names.append(section)
        cards.append(
            f'<h2 class="section-heading" data-section-heading="{_cell(section)}">'
            f'{_cell(section)} '
            f'<span class="section-count">({len(section_results)} test cases)</span>'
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
            error = test.get("error")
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
                    f'{_api_rows(child.get("api_activity", []), show_body=False)}</tbody></table></div>'
                    + (f'<h3>Failure details</h3><div class="failure"><pre>{_cell(child_error)}</pre></div>'
                       if child_error and child["result"] in {"failed", "error"} else "")
                    + '</div></details>'
                )
            if children_html:
                children_html = f'<div class="child-tests"><h3>Related endpoint checks</h3>{children_html}</div>'
            cards.append(
                '<article class="operation ' + css_class + '">'
                f'<details class="test {display_status}" data-status="{filter_status}" '
                f'data-section="{_cell(section)}" '
                f'data-search="{_cell(str(test["case_id"]) + " " + test["name"] + " " + test["description"])}">'
                "<summary>"
                f'<span class="badge">{label}</span>'
                f'<span class="testcase">{_cell(test["title"])}</span>'
                f'<span class="case-id">{_cell(test["case_id"])}</span>'
                f'<span class="test-title">{_cell(test["description"] or test["name"])}</span>'
                f'<span class="duration">{test["duration"] * 1000:.0f} ms</span>'
                "</summary>"
                '<div class="details">'
                f'<p class="muted">{_cell(test["name"])}</p>'
                "<h3>API calls, inputs and responses</h3>"
                f'<div class="table-wrap"><table class="{api_table_class}"><colgroup>'
                f"{api_table_columns}</colgroup><thead><tr>{api_table_headers}"
                + f"</tr></thead><tbody>{_api_rows(activity, show_body, resolve_style, report_name == 'Delete_case')}</tbody></table></div>"
                + (
                    f'<h3>Failure details</h3><div class="failure"><pre>{_cell(error)}</pre></div>'
                    if error and test["result"] in {"failed", "error"}
                    else ""
                )
                + (_comparison_checks(activity) if len(activity) != 2 else "")
                + children_html
                + "</div></details></article>"
            )

    stats = [
        ("Total", total_count, "total"),
        ("Passed", totals["passed"], "pass"),
        ("Failed", totals["failed"], "fail"),
        ("Errors", totals["error"], "error"),
        ("Skipped", totals["skipped"], "skip"),
    ]
    stat_html = "".join(
        f'<div class="stat {css}"><b>{value}</b>{name}</div>'
        for name, value, css in stats
    )
    section_options = "".join(
        f'<option value="{_cell(section)}">{_cell(section)}</option>'
        for section in section_names
    )
    report_title = f"{report_name} Test Report"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_cell(report_title)}</title><style>{STYLE}</style></head>
<body><header><span class="logo">DP</span><strong>DocPanel · Automation</strong>
<span style="margin-left:auto;font-size:12px">{_cell(report_name)} / UAT</span></header>
<main><div class="eyebrow">PYTEST API EXECUTION</div>
<h1>{_cell(report_title)}</h1>
<p class="intro">Expand a test case to review each API request, input, response message and result.</p>
<section class="stats" style="grid-template-columns:repeat(4,1fr)">{stat_html}</section>
<div class="toolbar"><input id="search" placeholder="Search test case, scenario, API, or response...">
<select id="status"><option value="">All results</option><option value="pass">Passed</option>
<option value="failed">Successfully Failed</option><option value="error">Errors</option>
<option value="skipped">Skipped</option></select>
<select id="section"><option value="">All sections</option>{section_options}</select>
<button onclick="setExpanded(true)">Expand all</button>
<button onclick="setExpanded(false)">Collapse all</button></div>
<div id="count" class="summary"></div>
<section id="tests">{"".join(cards)}</section>
</main><script>
const cards = [...document.querySelectorAll(".test")];
function filter() {{
  const query = document.getElementById("search").value.toLowerCase();
  const status = document.getElementById("status").value;
  const section = document.getElementById("section").value;
  let visible = 0;
  cards.forEach(card => {{
    const show = card.dataset.search.toLowerCase().includes(query)
      && (!status || card.dataset.status === status)
      && (!section || card.dataset.section === section);
    card.hidden = !show;
    if (show) visible++;
  }});
  document.querySelectorAll("[data-section-heading]").forEach(heading => {{
    heading.hidden = !cards.some(card =>
      !card.hidden && card.dataset.section === heading.dataset.sectionHeading);
  }});
  document.getElementById("count").textContent =
    `Showing ${{visible}} of ${{cards.length}} test cases`;
}}
function setExpanded(open) {{
  cards.filter(card => !card.hidden).forEach(card => card.open = open);
}}
document.getElementById("search").addEventListener("input", filter);
document.getElementById("status").addEventListener("change", filter);
document.getElementById("section").addEventListener("change", filter);
filter();
</script></body></html>"""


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


def pytest_sessionfinish(session, exitstatus):
    config = getattr(session, 'config', session)
    option = getattr(config, 'option', None)
    if option is not None and getattr(option, 'collectonly', False):
        return

    written = []
    unassign_path = getattr(config, '_unassign_report_path', None)
    unassign_items = getattr(config, '_unassign_items', None)
    unassign_results = getattr(config, '_unassign_results', None)
    if unassign_path is not None:
        written.append(write_report(unassign_results or unassign_items or [], unassign_path))

    swagger_results = getattr(config, '_swagger_results', {})
    if swagger_results:
        rootpath = getattr(config, 'rootpath', Path.cwd())
        getoption = getattr(config, 'getoption', lambda name: None)
        report_option = getoption('--swagger-html')
        report_config_path = Path(__file__).resolve().with_name('config.json')
        report_files = {}
        try:
            with report_config_path.open(encoding='utf-8') as config_file:
                report_files = json.load(config_file).get('REPORT_CONFIG', {}).get('files', {})
        except (OSError, ValueError):
            pass
        for name, results in swagger_results.items():
            report_path = rootpath / report_files.get(name, f'reports/{name}.html')
            written.append(write_report(results, report_path))

    setattr(config, '_written_report_paths', written)
