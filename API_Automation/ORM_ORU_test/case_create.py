"""Case creation APIs, shared DICOM helpers, and CSV-driven workflow orchestration."""
import sys

# Keep one shared module when launched with `python case_create.py`.
if __name__ == "__main__":
    sys.modules.setdefault("case_create", sys.modules[__name__])

import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from report_layout import SUITE_FOLDERS, prepare_layout, write_workflow_report

import io
import json
import shutil
import random
import logging
import math
import re
from datetime import datetime, timezone
from html import escape
import uuid
import time
from urllib.parse import quote, urlencode, parse_qsl, urlsplit, urlunsplit
import pandas as pd
import pydicom
import requests
from tqdm import tqdm
from dotenv import load_dotenv
from pydicom.uid import generate_uid
from concurrent.futures import ThreadPoolExecutor, as_completed


# ============================================================
# SHARED PRIVATE LOGGING AND HTML REPORTING
# ============================================================

_METHODS = frozenset(('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'))
_EVENTS = frozenset(('workflow_event', 'api_request', 'api_response', 'api_failure',
                     'log_write_failure', 'legacy_log_redacted'))
_STAGES = {
    'api_request': 'api', 'anonymize_dicom_file': 'dicom_anonymization',
    'anonymize_primary_study': 'dicom_anonymization',
    'upload_dicom_files': 'dicom_upload', 'create_case': 'case_creation',
    'verify_case_updates': 'validation', 'run_case_workflow': 'workflow',
    'delete_output_folders': 'cleanup', 'send_hl7_request': 'orm',
    'apply_orm_matched_state': 'orm_settings', 'send_report_request': 'oru',
}


def api_metadata(record):
    """Allow only typed operational fields; ignore every unknown field."""
    safe = {'timestamp': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    method = record.get('method')
    if type(method) is str and method in _METHODS:
        safe['method'] = method
    status = record.get('status_code')
    if type(status) is int and 100 <= status <= 599:
        safe['status_code'] = status
    elapsed = record.get('elapsed_seconds')
    if type(elapsed) in (int, float) and math.isfinite(elapsed) and 0 <= elapsed <= 86400:
        safe['elapsed_seconds'] = round(elapsed, 3)
    return safe


class PrivacyFormatter(logging.Formatter):
    """Discard raw messages, arguments, traceback text and stack information.

    Field-name redaction cannot reliably catch patient data in arbitrary text.
    Only explicitly allowlisted metadata reaches our file and console handlers.
    """
    def format(self, record):
        safe = api_metadata(record.__dict__)
        safe['level'] = {10: 'DEBUG', 20: 'INFO', 30: 'WARNING', 40: 'ERROR',
                         50: 'CRITICAL'}.get(record.levelno, 'INFO')
        event = record.__dict__.get('safe_event')
        safe['event'] = event if type(event) is str and event in _EVENTS else 'workflow_event'
        safe['stage'] = _STAGES.get(record.funcName, 'application')
        return json.dumps(safe, ensure_ascii=True, allow_nan=False)


def _safe_url(value):
    parts = urlsplit(value)
    query = [(key, '[REDACTED]' if any(word in key.lower() for word in ('token', 'signature', 'credential', 'accesskey', 'password')) else val)
             for key, val in parse_qsl(parts.query, keep_blank_values=True)]
    return urlunsplit((parts.scheme, parts.netloc.rsplit('@', 1)[-1], parts.path, urlencode(query), ''))


def report_value(value):
    """Keep evidence readable without credentials or large Base64 documents."""
    if isinstance(value, dict):
        cleaned = {}
        for key, child in value.items():
            name = str(key).lower()
            if any(word in name for word in ('authorization', 'password', 'token', 'secret', 'cookie')):
                cleaned[key] = '[REDACTED]'
            elif name == 'content' and isinstance(child, str) and len(child) > 256 and str(value.get('ContentType', '')).upper() == 'PDFBASE64':
                cleaned[key] = '[PDF Base64 omitted: {} characters]'.format(len(child))
            else:
                cleaned[key] = report_value(child)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [report_value(child) for child in value]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, (dict, list)):
                return report_value(parsed)
        except (ValueError, TypeError):
            pass
        if value.startswith(('https://', 'http://')):
            return _safe_url(value)
    return value


def _text(value):
    return escape(str('' if value is None else value), quote=True)


def _json(value):
    return _text(json.dumps(report_value(value), indent=2, ensure_ascii=False, default=str))


def run_timing_summary(run_timing):
    if not run_timing:
        return {
            'start': '—',
            'end': '—',
            'duration': '—',
            'request_duration': '—',
        }
    end = run_timing.get('end') or datetime.now().astimezone()
    end_perf = run_timing.get('end_perf') or time.perf_counter()
    total_requests = sum(
        call.get('elapsed_seconds', 0)
        for call in run_timing.get('api_calls', [])
        if isinstance(call.get('elapsed_seconds'), (int, float))
    )
    return {
        'start': run_timing['start'].isoformat(timespec='milliseconds'),
        'end': end.isoformat(timespec='milliseconds'),
        'duration': round(end_perf - run_timing['start_perf'], 3),
        'request_duration': round(total_requests, 3),
    }


def stage_api(call):
    """Group submission endpoints, keeping persisted-field checks shared."""
    path = urlsplit(str(call.get('url', ''))).path.lower()
    if path.endswith(('/hl7_request', '/update_orm_matched_state')):
        return 'orm'
    if path.endswith(('/post_report', '/admin/filter')):
        return 'oru'
    if 'get_case_routung_details' in path or '/docpanel-platformworkspace-api/api/v2/case/' in path:
        return 'validation'
    return 'case'


def stage_results(results, stage):
    """Report each stage's own outcome, independently of later workflow errors."""
    projected = []
    for row in results:
        item = dict(row)
        enabled = (row.get('Case Mode') != 'Existing' if stage == 'case' else
                   row.get('Order Type' if stage == 'orm' else 'ORU Type') not in
                   (None, '', 'No ORM', 'No ORU'))
        calls = [call for call in row.get('_api_calls', [])
                 if stage_api(call) == stage or (enabled and stage != 'case' and stage_api(call) == 'validation')]
        item['_api_calls'] = calls
        status = row.get('_stage_status', {}).get(stage)
        if status is None:
            # Old reports have no explicit stage progress. Infer only from
            # captured evidence; never transfer another stage's failure.
            response_key = {'case': 'Case create response', 'orm': 'ORM Response', 'oru': 'ORU Response'}[stage]
            response = row.get(response_key)
            attempted = any(stage_api(call) == stage and not urlsplit(str(call.get('url', ''))).path.endswith('update_orm_matched_state') for call in calls)
            failed = any(call.get('error') or isinstance(call.get('status_code'), int) and call['status_code'] >= 400 for call in calls if stage_api(call) == stage)
            if not enabled:
                status = 'SKIPPED'
            elif failed:
                status = 'FAIL'
            elif row.get('Execution Status') == 'PASS' and response not in (None, '', 'Not called'):
                status = 'PASS'
            elif attempted:
                status = 'ACCEPTED'
            else:
                status = 'NOT RUN'
        validation_key = {'orm': 'ORM Field Validation', 'oru': 'ORU Display Name Validation'}.get(stage)
        validation = str(row.get(validation_key) or '')
        if status == 'ACCEPTED' and row.get('Execution Status') == 'PASS':
            status = 'PASS'
        if enabled and status in ('PASS', 'ACCEPTED') and validation_key:
            if validation == 'Successfully updated':
                status = 'PASS'
            elif validation and not validation.startswith(('Not checked', 'Skipped')):
                status = 'FAIL'
            elif row.get('Execution Status') != 'PASS':
                status = 'ACCEPTED'
        dashboard = str(row.get('Dashboard Validation') or '')
        if stage == 'orm' and status in ('PASS', 'ACCEPTED') and dashboard and not dashboard.startswith(('PASS', 'Skipped', 'Not checked')):
            status = 'FAIL'
        if stage == 'oru' and str(row.get('ORU Job Status') or '').upper() in ('FAILED', 'FAILURE', 'ERROR'):
            status = 'FAIL'
        item['Execution Status'] = status
        item['Error Details'] = row.get('_stage_errors', {}).get(stage, '')
        if status == 'FAIL' and not item['Error Details']:
            validation_error = validation if validation and validation != 'Successfully updated' and not validation.startswith(('Skipped', 'Not checked')) else ''
            dashboard_error = dashboard if dashboard and not dashboard.startswith(('PASS', 'Skipped', 'Not checked')) else ''
            item['Error Details'] = ((row.get('ORU Job Check Error') if stage == 'oru' else dashboard_error if stage == 'orm' else '')
                                     or validation_error or 'This stage failed. Review its API responses and validation results.')
        item['Validation Details'] = {
            'Stage': {'case': 'Case Create', 'orm': 'ORM', 'oru': 'ORU'}[stage],
            'Outcome': status,
            'Response': row.get({'case': 'Case create response', 'orm': 'ORM Response', 'oru': 'ORU Response'}[stage]),
        }
        item['Total API Response Time (seconds)'] = api_response_timing_summary(calls)[1]
        projected.append(item)
    return projected


def render_results_html(results, run_timing=None, stage=None):
    """Render a full workflow or a stage without writing report files."""
    passed = sum(row.get('Execution Status') == 'PASS' for row in results)
    failed = sum(row.get('Execution Status') == 'FAIL' for row in results)
    timing = run_timing_summary(run_timing)
    cards = []
    checks = ('Case Mode', 'Case Update Validation', 'ORM Field Validation', 'ORU Display Name Validation',
              'ORM Matched State', 'Expected Dashboard', 'Routing Status', 'Dashboard Validation', 'ORU Job ID', 'ORU Job Status', 'ORU Job Checked At', 'ORU Job Check Error')
    if stage:
        checks = {
            'case': ('Case Mode', 'Case create response'),
            'orm': ('Order Type', 'Status Code', 'ORM Response', 'ORM Field Validation', 'ORM Matched State', 'Expected Dashboard', 'Routing Status', 'Dashboard Validation'),
            'oru': ('ORU Type', 'ORU Status Code', 'ORU Response', 'ORU Display Name Validation', 'ORU Job ID', 'ORU Job Status', 'ORU Job Checked At', 'ORU Job Check Error'),
        }[stage]
    for row in results:
        status = str(row.get('Execution Status', 'UNKNOWN'))
        label = str(row.get('Case Number') or 'Not created')
        mrn = row.get('_patient_mrn', '')
        assertions = ''.join('<tr><th>{}</th><td>{}</td></tr>'.format(_text(key), _text(row.get(key, 'Not checked'))) for key in checks)
        apis = []
        for call in row.get('_api_calls', []):
            method = str(call.get('method', 'GET')).upper()
            verb_class = 'post' if method == 'POST' else 'get'
            http = call.get('status_code')
            if isinstance(http, int):
                http_label = 'HTTP {}'.format(http)
            else:
                http_label = 'No HTTP response'
            request = call.get('json_payload')
            if request is None:
                request = call.get('data_preview')
            error = '<p class="error">{}</p>'.format(_text(call['error'])) if call.get('error') else ''
            apis.append('''<details class="operation {cls}"><summary><span class="verb">{method}</span>
<span class="endpoint">{url}</span><span class="http">{http}</span><span>{seconds}s</span></summary>
<div class="operation-body"><p class="muted">Request time: {timestamp}</p>{error}
<div class="json-grid"><section><h4>Request headers</h4><pre>{headers}</pre><h4>Request body</h4><pre>{request}</pre></section>
<section><h4>Response body</h4><pre>{response}</pre></section></div></div></details>'''.format(
                cls=verb_class, method=_text(method), url=_text(report_value(call.get('url', ''))), http=_text(http_label),
                seconds=_text(call.get('elapsed_seconds', '—')), timestamp=_text(call.get('timestamp', '')),
                error=error, headers=_json(call.get('headers', {})), request=_json(request), response=_json(call.get('response_text'))))
        error = '<div class="error"><strong>Failure details</strong><pre>{}</pre></div>'.format(_text(row['Error Details'])) if row.get('Error Details') else ''
        details = row.get('Validation Details')
        evidence = '<details><summary>Validation evidence</summary><pre>{}</pre></details>'.format(_json(details)) if details else ''
        api_html = ''.join(apis) or '<p class="muted">No captured workflow HTTP calls for this row.</p>'
        cards.append('''<article class="case" data-status="{status}"><header><div><span class="badge {status}">{status}</span>
<h2>Case {case}</h2><p>{mrn} · ORM: {orm} · ORU: {oru}</p></div><span class="duration">{elapsed}s workflow · {api_elapsed}s API calls</span></header>
{error}<details class="checks" open><summary>Validation results</summary><table>{assertions}</table>{evidence}</details>
<h3>API requests <span class="muted">({count})</span></h3>{apis}</article>'''.format(
            status=_text(status), case=_text(label), mrn=_text(mrn), orm=_text(row.get('Order Type', '')),
            oru=_text(row.get('ORU Type', '')), elapsed=_text(row.get('Total Workflow Time (seconds)', '—')),
            api_elapsed=_text(row.get('Total API Response Time (seconds)', '—')),
            error=error, assertions=assertions, evidence=evidence, count=len(apis), apis=api_html))
    template = '''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DocPanel Workflow API Report</title><style>
:root{font-family:system-ui,-apple-system,Segoe UI,sans-serif;color:#24313d;background:#f4f6f8}*{box-sizing:border-box}body{margin:0}
.top{background:#162c3b;color:white;padding:28px max(24px,calc((100vw - 1200px)/2))}.top small{color:#8bddb1;font-weight:700;letter-spacing:2px}h1{margin:8px 0;font-size:30px}.top p{color:#c5d2dd;margin:8px 0}
main{max-width:1248px;margin:auto;padding:24px}.stats{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:20px}.stat{background:white;border:1px solid #dce4e9;border-radius:8px;padding:14px 24px;min-width:140px}.stat b{font-size:28px;display:block}.run-summary{background:white;border:1px solid #dce4e9;border-radius:8px;padding:16px 20px;margin:16px 0}.run-summary h2{font-size:17px;margin:0 0 12px}.run-summary>div{display:grid;grid-template-columns:minmax(210px,1fr) 2fr;padding:6px 0;border-top:1px solid #e7ecf0;font-size:13px}.run-summary span{color:#657789}.toolbar{display:flex;gap:12px;flex-wrap:wrap;margin:18px 0}input,select,button{font:inherit;padding:10px 14px;background:white;border:1px solid #bdcad3;border-radius:6px}input{flex:1;min-width:180px}button{cursor:pointer}.case{background:white;border:1px solid #dce4e9;border-radius:10px;margin:18px 0;padding:22px}.case>header{display:flex;justify-content:space-between;gap:16px}.case h2{display:inline;font-size:20px;margin-left:10px}.case header p{color:#647587}h3{font-size:16px;margin:22px 0 12px}h4{font-size:13px;margin:10px 0}.duration,.muted{color:#657789;font-size:13px}.badge{font-size:12px;font-weight:800;padding:5px 9px;border-radius:5px;background:#e7ebef}.PASS{background:#d9f5e7;color:#087643}.FAIL{background:#ffdfdf;color:#a22121}.error{background:#fff2f2;color:#9f2424;padding:14px;border-radius:6px;margin:12px 0}
summary{cursor:pointer}details.checks{margin-top:16px}table{border-collapse:collapse;width:100%;margin:10px 0}th,td{text-align:left;border-bottom:1px solid #e7ecf0;padding:8px;font-size:13px;vertical-align:top}th{width:32%;font-weight:600}.operation{border:1px solid #49a77b;background:#edf8f2;border-radius:5px;margin:10px 0}.operation.get{border-color:#61a0d8;background:#edf5fd}.operation>summary{display:flex;align-items:center;gap:12px;padding:12px;flex-wrap:wrap}.verb{background:#27865c;color:white;border-radius:4px;font-size:12px;font-weight:800;min-width:64px;text-align:center;padding:7px}.get .verb{background:#367eb9}.endpoint{flex:1;font:13px ui-monospace,monospace;overflow-wrap:anywhere;min-width:180px}.http{font-size:12px;font-weight:700}.operation-body{padding:0 16px 16px}.json-grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}.json-grid>section{min-width:0}pre{background:#132630;color:#d9e9ed;padding:14px;border-radius:5px;font:12px/1.6 ui-monospace,monospace;white-space:pre-wrap;overflow-wrap:anywhere;max-height:420px;overflow:auto}.error pre{background:transparent;color:inherit;padding:0;max-height:220px}footer{color:#6c7d89;font-size:12px;padding:20px 0}[hidden]{display:none!important}@media(max-width:720px){.json-grid{grid-template-columns:1fr}.case{padding:14px}.case>header{flex-direction:column}.stat{min-width:100px;padding:10px 16px}}@media print{.toolbar{display:none}pre{max-height:none}.case{break-inside:avoid}}
</style></head><body><div class="top"><small>DOCPANEL · API EXECUTION</small><h1>Workflow API Report</h1><p>Case creation, ORM, ORU and persisted-field validation</p><p>Generated @@TIME@@</p></div><main>
<div class="stats"><div class="stat">Cases<b>@@TOTAL@@</b></div><div class="stat">Passed<b>@@PASS@@</b></div><div class="stat">Failed<b>@@FAIL@@</b></div></div>
<section class="run-summary"><h2>Overall Run Timing</h2><div><span>Start (IST)</span><b>@@RUN_START@@</b></div><div><span>End (IST)</span><b>@@RUN_END@@</b></div><div><span>Total run duration</span><b>@@RUN_DURATION@@ s</b></div><div><span>Sum of request durations</span><b>@@REQUEST_DURATION@@ s</b></div></section>
<div class="toolbar"><input id="search" type="search" placeholder="Search case number, MRN, endpoint or response" aria-label="Search cases"><select id="filter" aria-label="Filter result"><option value="all">All results</option><option>PASS</option><option>FAIL</option></select><button id="expand">Expand APIs</button><button id="collapse">Collapse APIs</button></div>
<p id="visible" class="muted"></p>@@CARDS@@<footer>Workflow PASS requires enabled validation checks to match. HTTP acceptance and ORU job status are reported separately. Shared center-setting calls appear as evidence in each applicable case. PDF Base64 content is omitted from this view.</footer></main>
<script>
const cases = [...document.querySelectorAll('.case')];
function filter(){const q=document.getElementById('search').value.toLowerCase();const status=document.getElementById('filter').value;let count=0;cases.forEach(c=>{c.hidden=!(c.textContent.toLowerCase().includes(q)&&(status==='all'||c.dataset.status===status));if(!c.hidden)count++});document.getElementById('visible').textContent=`Showing ${count} of ${cases.length} cases`}
document.getElementById('search').addEventListener('input',filter);document.getElementById('filter').addEventListener('change',filter);
document.getElementById('expand').onclick=()=>document.querySelectorAll('.case:not([hidden]) details.operation').forEach(d=>d.open=true);
document.getElementById('collapse').onclick=()=>document.querySelectorAll('details.operation').forEach(d=>d.open=false);filter();
</script></body></html>'''
    html = (template
            .replace('@@TIME@@', _text(datetime.now().astimezone().isoformat(timespec='seconds')))
            .replace('@@TOTAL@@', str(len(results)))
            .replace('@@PASS@@', str(passed))
            .replace('@@FAIL@@', str(failed))
            .replace('@@RUN_START@@', _text(timing['start']))
            .replace('@@RUN_END@@', _text(timing['end']))
            .replace('@@RUN_DURATION@@', _text(timing['duration']))
            .replace('@@REQUEST_DURATION@@', _text(timing['request_duration']))
            .replace('@@CARDS@@', ''.join(cards)))
    if stage:
        label = {'case': 'Case Create', 'orm': 'ORM', 'oru': 'ORU'}[stage]
        html = html.replace('Workflow API Report', label + ' API Report').replace(
            'Case creation, ORM, ORU and persisted-field validation',
            label + ' requests, responses and validation results. Shared case lookup calls support validation.')
        html = html.replace('<option>FAIL</option>', '<option>FAIL</option><option>ACCEPTED</option><option>SKIPPED</option><option>NOT RUN</option>')
        html = html.replace('<div class="stat">Failed<b>' + str(failed) + '</b></div>',
                            '<div class="stat">Failed<b>' + str(failed) + '</b></div><div class="stat">Other outcomes<b>' + str(len(results) - passed - failed) + '</b></div>')
        html = html.replace('Workflow PASS requires enabled validation checks to match.',
                            'PASS means this stage succeeded. ACCEPTED means submitted but validation is incomplete. SKIPPED means disabled or an existing case was reused. NOT RUN means execution stopped before this stage.')
    return html


def write_results_html(results, destination, run_timing=None):
    """Persist the full run and refresh all three stage tabs after every row."""
    html = render_results_html(results, run_timing)
    os.makedirs(os.path.dirname(os.path.abspath(destination)), exist_ok=True)
    temporary = str(destination) + '.tmp'
    with open(temporary, 'w', encoding='utf-8') as stream:
        stream.write(html)
    os.replace(temporary, destination)
    match = re.match(r'^(case|orm|oru)_execution_results_', os.path.basename(destination))
    if match:
        report_folder = os.path.dirname(os.path.abspath(destination))
        if os.path.basename(report_folder) == 'history':
            report_folder = os.path.dirname(report_folder)
        reports = {stage: render_results_html(stage_results(results, stage), run_timing, stage)
                   for stage in ('case', 'orm', 'oru')}
        write_workflow_report(report_folder, reports=reports)


_REPORT_API_CALLS = None
_RUN_API_CALLS = None


def ensure_dir(path):
    if path and not os.path.isdir(path):
        os.makedirs(path)


def write_stdout(message):
    # Terminal output may be redirected to persistent files. Route progress
    # through the same metadata-only handler instead of printing raw text.
    logging.info("Workflow progress")


def to_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ["true", "1", "yes", "y"]


# ============================================================
# JSON CONFIG
# ============================================================

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "orm_oru_config.json")


def normalize_dicom_birth_date(value):
    value = str(value or "").strip()
    for date_format in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(value, date_format).strftime("%Y%m%d")
        except ValueError:
            continue
    raise ValueError("dicom.Date_of_Birth must use YYYY-MM-DD or YYYYMMDD")

# Load the project's .env regardless of the current working directory.
# An explicitly supplied process environment value takes precedence.
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(CONFIG_PATH)), ".env"), override=False)
token = os.environ.get("BEARER_TOKEN", "").strip()
if not token:
    raise RuntimeError("BEARER_TOKEN is missing or empty. Set it in .env or the process environment.")


def required_domain(name):
    from urllib.parse import urlsplit
    value = os.environ.get(name, "").strip().rstrip("/")
    if not value:
        raise RuntimeError("{} is missing or empty. Set it in .env or the process environment.".format(name))
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname or
            parts.path or parts.query or parts.fragment or parts.username or parts.password):
        raise ValueError("{} must contain only the HTTP(S) scheme and domain, without an endpoint path.".format(name))
    return value


ANALYTICS_DOMAIN = required_domain("ANALYTICS_DOMAIN")
MIDDLEWARE_DOMAIN = required_domain("MIDDLEWARE_DOMAIN")
DOCPANEL_DOMAIN = required_domain("DOCPANEL_DOMAIN")

# Endpoint paths stay in code; .env contains only the service domains.
CASE_CREATION_BASE_URL = ANALYTICS_DOMAIN + "/docpanelr4rcasecreation/api/v2"
DCM4CHEE_BASE_URL = MIDDLEWARE_DOMAIN + "/dcm4chee-arc/aets/DCM4CHEE/rs"
HL7_REQUEST_URL = CASE_CREATION_BASE_URL + "/case/hl7_request"
REPORT_REQUEST_URL = MIDDLEWARE_DOMAIN + "/ThreepalmMiddleware/api/v1/post_report"
CASE_DETAILS_URL_TEMPLATE = ANALYTICS_DOMAIN + "/docpanel-platformworkspace-api/api/v2/case/{case_id}"
ROUTING_URL = DOCPANEL_DOMAIN + "/r4r-marketplace-api/public/index.php/api/v1/get_case_routung_details"
ORM_MATCHED_STATE_URL = DOCPANEL_DOMAIN + "/r4r-marketplace-api/public/index.php/api/v1/user/update_orm_matched_state"
ORU_JOB_FILTER_URL = MIDDLEWARE_DOMAIN + "/ThreepalmMiddleware/api/v1/Admin/Filter"


assert os.path.isfile(CONFIG_PATH), "orm_oru_config.json file not found: {}".format(CONFIG_PATH)

with io.open(CONFIG_PATH, "r", encoding="utf-8") as f:
    config = json.load(f)

paths_config = config.get("paths", {})


def configured_path(value):
    if not value:
        return ""
    if os.path.isabs(value):
        return value
    return os.path.abspath(os.path.join(os.path.dirname(CONFIG_PATH), value))


api_config = config.get("api", {})
dicom_config = config.get("dicom", {})
runtime_config = config.get("runtime", {})
hl7_config = config.get("hl7", {})
report_config = config.get("report", {})
# Polling behavior and endpoint paths are defined in code; domains come from .env.
VALIDATION_SETTINGS = {"MAX_ATTEMPTS": 60, "WAIT_SECONDS": 5, "TIMEOUT_SECONDS": 300}

# ============================================================
# PHYSICIAN CONFIG VALUES
# Conditions are read row-by-row from the ORM input sheet.
# orm_oru_config.json keeps only the actual values to use.
# ============================================================

physician_config = config.get("physician", {})
anonymized_study_physician_config = config.get("anonymized_study_physician", physician_config)
orm_order_physician_config = config.get("orm_order_physician", physician_config)

DICOM_TAG_REMOVE = "__REMOVE_DICOM_TAG__"


def get_config_value(config_obj, *keys):
    if not isinstance(config_obj, dict):
        return ""
    for key in keys:
        value = config_obj.get(key)
        if value not in [None, ""]:
            return str(value).strip()
    return ""


def normalize_physician_condition(value, default_value="NONE"):
    """
    Accepts flexible sheet values.

    Anonymized Condition examples:
      name, number, name & number, none, null, empty

    HL7_Order Condition examples:
      name & number & email, name & number, name & email,
      number & email, name, number, email, null, empty, no ORM
    """
    if value is None:
        return "NONE"

    text = str(value).strip().lower()

    no_orm_values = [
        "no orm", "no_orm", "no-orm", "noorm",
        "without orm", "without_orm", "without-orm",
        "skip orm", "skip_orm", "skip-orm",
        "no hl7", "no_hl7", "skip hl7", "skip_hl7"
    ]
    if text in no_orm_values:
        return "NO_ORM"

    if text in ["", "null", "none", "no", "empty", "na", "n/a", "nil"]:
        return "NONE"

    for ch in ["_", "-", ",", "&", "+", "/", "|", ";"]:
        text = text.replace(ch, " ")

    text = text.replace(" and ", " ")
    words = set(text.split())

    has_name = any(word in words for word in ["name", "physician", "doctor", "referring"])
    has_phone = any(word in words for word in ["phone", "number", "mobile", "contact", "telephone", "tel"])
    has_email = any(word in words for word in ["email", "mail", "e-mail"])

    normalized = "_".join(text.split()).upper()

    aliases = {
        "NAME": "NAME_ONLY",
        "NAME_ONLY": "NAME_ONLY",
        "PHYSICIAN_NAME": "NAME_ONLY",
        "DOCTOR_NAME": "NAME_ONLY",

        "NUMBER": "PHONE_ONLY",
        "PHONE": "PHONE_ONLY",
        "PHONE_ONLY": "PHONE_ONLY",
        "PHONE_NUMBER": "PHONE_ONLY",
        "MOBILE": "PHONE_ONLY",
        "CONTACT": "PHONE_ONLY",

        "EMAIL": "EMAIL_ONLY",
        "MAIL": "EMAIL_ONLY",
        "EMAIL_ONLY": "EMAIL_ONLY",

        "NAME_NUMBER": "NAME_AND_PHONE",
        "NAME_PHONE": "NAME_AND_PHONE",
        "NAME_AND_NUMBER": "NAME_AND_PHONE",
        "NAME_AND_PHONE": "NAME_AND_PHONE",
        "NAME_PHONE_NUMBER": "NAME_AND_PHONE",

        "NAME_EMAIL": "NAME_EMAIL",
        "NAME_AND_EMAIL": "NAME_EMAIL",

        "NUMBER_EMAIL": "PHONE_EMAIL",
        "PHONE_EMAIL": "PHONE_EMAIL",
        "NUMBER_AND_EMAIL": "PHONE_EMAIL",
        "PHONE_AND_EMAIL": "PHONE_EMAIL",

        "NAME_NUMBER_EMAIL": "NAME_PHONE_EMAIL",
        "NAME_PHONE_EMAIL": "NAME_PHONE_EMAIL",
        "NAME_AND_NUMBER_AND_EMAIL": "NAME_PHONE_EMAIL",
        "NAME_AND_PHONE_AND_EMAIL": "NAME_PHONE_EMAIL",
    }

    if normalized in aliases:
        return aliases[normalized]

    if has_name and has_phone and has_email:
        return "NAME_PHONE_EMAIL"
    if has_name and has_phone:
        return "NAME_AND_PHONE"
    if has_name and has_email:
        return "NAME_EMAIL"
    if has_phone and has_email:
        return "PHONE_EMAIL"
    if has_name:
        return "NAME_ONLY"
    if has_phone:
        return "PHONE_ONLY"
    if has_email:
        return "EMAIL_ONLY"

    return default_value


def should_skip_orm_order(condition_value):
    return normalize_physician_condition(condition_value, "NONE") == "NO_ORM"


def build_physician_contact(name, phone, email):
    return ", ".join([value for value in [name, phone, email] if value])


def build_hl7_referring_doctor_xcn(name):
    if not name:
        return ""
    parts = str(name).strip().replace(",", " ").split()
    family = parts[-1].upper() if parts else ""
    given = parts[0].upper() if parts else ""
    middle = "^".join(part.upper() for part in parts[1:-1]) if len(parts) > 2 else ""
    return "758706^{}^{}^{}".format(family, given, middle)


def build_anonymized_study_physician_profile(condition_value):
    condition = normalize_physician_condition(condition_value, "NONE")
    include_name = condition in ["NAME_AND_PHONE", "NAME_ONLY"]
    include_phone = condition in ["NAME_AND_PHONE", "PHONE_ONLY"]

    return {
        # Referring Physician's Name - DICOM tag (0008,0090)
        "ReferringPhysicianName": ANON_REFERRING_PHYSICIAN_NAME if include_name else DICOM_TAG_REMOVE,

        # Referring Physician's Telephone Numbers - DICOM tag (0008,0094)
        "ReferringPhysicianTelephoneNumbers": ANON_REFERRING_PHYSICIAN_PHONE if include_phone else DICOM_TAG_REMOVE,
    }


def build_orm_order_physician_fields(condition_value):
    condition = normalize_physician_condition(condition_value, "NONE")

    if condition == "NO_ORM":
        return {
            "condition": condition,
            "name": "",
            "family_name": "",
            "phone": "",
            "email": "",
            "contact": "",
        }

    include_name = condition in ["NAME_PHONE_EMAIL", "NAME_AND_PHONE", "NAME_EMAIL", "NAME_ONLY"]
    include_phone = condition in ["NAME_PHONE_EMAIL", "NAME_AND_PHONE", "PHONE_EMAIL", "PHONE_ONLY"]
    include_email = condition in ["NAME_PHONE_EMAIL", "NAME_EMAIL", "PHONE_EMAIL", "EMAIL_ONLY"]

    name = ORM_REFERRING_PHYSICIAN_NAME if include_name else ""
    family_name = ORM_REFERRING_DOCTOR_FAMILY_NAME if include_name else ""
    phone = ORM_REFERRING_PHYSICIAN_PHONE if include_phone else ""
    email = ORM_REFERRING_PHYSICIAN_EMAIL if include_email else ""

    return {
        "condition": condition,
        "name": name,
        "family_name": family_name,
        "phone": phone,
        "email": email,
        "contact": build_physician_contact(name, phone, email),
    }


ANON_REFERRING_PHYSICIAN_NAME = get_config_value(
    anonymized_study_physician_config,
    "ReferringPhysicianName", "PhysicianName"
)

ANON_REFERRING_PHYSICIAN_PHONE = get_config_value(
    anonymized_study_physician_config,
    "ReferringPhysicianPhoneNumber", "PhysicianPhoneNumber", "ReferringPhysicianTelephoneNumber"
)

ORM_REFERRING_PHYSICIAN_NAME = get_config_value(
    orm_order_physician_config,
    "ReferringPhysicianName", "PhysicianName"
)

ORM_REFERRING_PHYSICIAN_PHONE = get_config_value(
    orm_order_physician_config,
    "ReferringPhysicianPhoneNumber", "PhysicianPhoneNumber", "ReferringPhysicianTelephoneNumber"
)

ORM_REFERRING_PHYSICIAN_EMAIL = get_config_value(
    orm_order_physician_config,
    "ReferringPhysicianEmail", "PhysicianEmail"
)

ORM_REFERRING_DOCTOR_FAMILY_NAME = get_config_value(
    orm_order_physician_config,
    "ReferringDoctorFamilyName"
)

Sample_studies_path = configured_path(paths_config.get("Sample_studies_path", ""))
Anonymized_studies_targetpath = configured_path(
    paths_config.get("Anonymized_studies_targetpath", "")
)
INPUT_SHEET_PATH = configured_path(
    paths_config.get("HL7_INPUT_SHEET_PATH", paths_config.get("INPUT_SHEET_PATH", ""))
)
WORKFLOW_INPUT = config.get("workflow_input", [])

OUTPUT_RESULT_PATH = paths_config.get(
    "OUTPUT_RESULT_PATH",
    "../test-results/ORM_oru_results",
)
OUTPUT_RESULT_PATH = configured_path(OUTPUT_RESULT_PATH)
if os.path.basename(OUTPUT_RESULT_PATH) == SUITE_FOLDERS['ORM_ORU_test']:
    prepare_layout(os.path.dirname(OUTPUT_RESULT_PATH))
ensure_dir(OUTPUT_RESULT_PATH)

ic_id = api_config.get("ic_id", "")

AVAILABLE_MODALITIES = dicom_config.get("AVAILABLE_MODALITIES", [])
MAX_UPLOAD_WORKERS = int(dicom_config.get("MAX_UPLOAD_WORKERS", 5))
DEFAULT_MODALITY = dicom_config.get("DEFAULT_MODALITY", "RANDOM")
DICOM_PATIENT_BIRTH_DATE = normalize_dicom_birth_date(dicom_config.get("Date_of_Birth"))

CASE_DETAILS_EXCEL = os.path.join(
    OUTPUT_RESULT_PATH,
    "history",
    runtime_config.get("HL7_CASE_DETAILS_EXCEL", runtime_config.get("CASE_DETAILS_EXCEL", "hl7_order_execution_summary.xlsx"))
)
REQUEST_TIMEOUT = int(runtime_config.get("REQUEST_TIMEOUT", 180))

# DCM4CHEE can take longer after large STOW uploads, especially when the study has 100+ files.
# These values allow GET verification to retry instead of failing the whole row on one timeout.
DCM4CHEE_VERIFY_TIMEOUT = int(runtime_config.get("DCM4CHEE_VERIFY_TIMEOUT", 600))
DCM4CHEE_VERIFY_RETRIES = int(runtime_config.get("DCM4CHEE_VERIFY_RETRIES", 6))
DCM4CHEE_VERIFY_WAIT_SECONDS = int(runtime_config.get("DCM4CHEE_VERIFY_WAIT_SECONDS", 10))
POST_UPLOAD_STUDY_SETTLE_SECONDS = int(runtime_config.get("POST_UPLOAD_STUDY_SETTLE_SECONDS", 5))


# Success here means the study upload has completed and been verified.
DELETE_ANONYMIZED_FOLDER_AFTER_SUCCESS = to_bool(
    runtime_config.get("DELETE_ANONYMIZED_FOLDER_AFTER_SUCCESS", True),
    default=True
)

# ============================================================
# HL7 ORDER VERSION - V1 ONLY
# ============================================================
# This code sends the HL7/order request only to V1.
# V2 / C# HL7 order API is not used.
CASE_CREATION_VERSION = "V1"

HL7_METHOD = str(hl7_config.get("HL7_METHOD", "POST")).strip().upper()
HL7_CONTENT_TYPE = str(hl7_config.get("HL7_CONTENT_TYPE", "application/json")).strip()
HL7_IMAGE_CENTER_ID = str(hl7_config.get("ImageCenterId", ic_id)).strip()
REPORT_METHOD = str(report_config.get("REPORT_METHOD", "POST")).strip().upper()
REPORT_CONTENT_TYPE = str(report_config.get("REPORT_CONTENT_TYPE", "application/json")).strip()
REPORT_IMAGE_CENTER_ID = str(report_config.get("ImageCenterId", ic_id)).strip()

REQUIRE_HL7_SUCCESS = to_bool(runtime_config.get("REQUIRE_HL7_SUCCESS", True), default=True)
MOVE_TO_RTA_ONLY_AFTER_HL7_SUCCESS = to_bool(
    runtime_config.get("MOVE_TO_RTA_ONLY_AFTER_HL7_SUCCESS", True),
    default=True
)


# ============================================================
# REQUIRED CONFIG VALIDATION
# ============================================================

assert Sample_studies_path, "Sample_studies_path missing in orm_oru_config.json under paths."
assert Anonymized_studies_targetpath, "Anonymized_studies_targetpath missing in orm_oru_config.json under paths."
assert isinstance(WORKFLOW_INPUT, list), "workflow_input must be a list in orm_oru_config.json."
assert ic_id, "ic_id missing in orm_oru_config.json under api."
assert AVAILABLE_MODALITIES, "AVAILABLE_MODALITIES missing or empty in orm_oru_config.json under dicom."


# ============================================================
# LOG FILES
# ============================================================

LOG_DIR = os.path.join(OUTPUT_RESULT_PATH, "history", "logs")
RUN_TIMESTAMP = datetime.now().strftime("%Y%m%d_%H%M%S")
MAIN_LOG_FILE = os.path.join(LOG_DIR, "test_hl7_order_flow_{}.log".format(RUN_TIMESTAMP))
API_RESPONSE_LOG_FILE = os.path.join(LOG_DIR, "hl7_order_api_responses_{}.jsonl".format(RUN_TIMESTAMP))

ensure_dir(LOG_DIR)

for handler in logging.root.handlers[:]:
    logging.root.removeHandler(handler)

log_formatter = PrivacyFormatter()
root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)

file_handler = logging.FileHandler(MAIN_LOG_FILE, encoding="utf-8")
file_handler.setFormatter(log_formatter)
root_logger.addHandler(file_handler)

stream_handler = logging.StreamHandler()
stream_handler.setFormatter(log_formatter)
root_logger.addHandler(stream_handler)

logging.info("Output result path: {}".format(OUTPUT_RESULT_PATH))
logging.info("Main log file: {}".format(MAIN_LOG_FILE))
logging.info("API response log file: {}".format(API_RESPONSE_LOG_FILE))
logging.info("Excel summary file: {}".format(CASE_DETAILS_EXCEL))
logging.info("Swagger-style HTML and Excel reports will be generated after each row.")
logging.info("CASE_CREATION_VERSION: {}".format(CASE_CREATION_VERSION))
logging.info("HL7_REQUEST_URL: {}".format(HL7_REQUEST_URL if HL7_REQUEST_URL else "NOT CONFIGURED"))
logging.info("REQUIRE_HL7_SUCCESS: {}".format(REQUIRE_HL7_SUCCESS))
#logging.info("MOVE_TO_RTA_ONLY_AFTER_HL7_SUCCESS: {}. RTA API call is disabled; this flag only gates HL7 success validation.".format(MOVE_TO_RTA_ONLY_AFTER_HL7_SUCCESS))


# ============================================================
# COMMON HELPERS
# ============================================================

def truncate_text(value, max_length=10000):
    if value is None:
        return None
    value = str(value)
    if len(value) <= max_length:
        return value
    return value[:max_length] + "... [truncated, total_length={}]".format(len(value))


def make_json_safe(value):
    try:
        json.dumps(value)
        return value
    except Exception:
        return str(value)


def mask_headers(headers):
    masked = {}
    for key, value in (headers or {}).items():
        if key.lower() == "authorization":
            masked[key] = "Bearer ***"
        else:
            masked[key] = value
    return masked


def write_api_response_log(record):
    try:
        safe_record = api_metadata(record)
        with io.open(API_RESPONSE_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(safe_record, ensure_ascii=False) + "\n")
    except Exception as log_error:
        logging.warning("API log write failed", extra={"safe_event": "log_write_failure"})


def auth_headers_json():
    return {
        "Authorization": "Bearer {}".format(token),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def api_request(method, url, headers=None, json_payload=None, data=None, timeout=REQUEST_TIMEOUT):
    start_time = time.time()
    logging.info("API request", extra={"safe_event": "api_request", "method": method})

    request_log = {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "method": method,
        "url": url,
        "headers": mask_headers(headers),
        "json_payload": json_payload,
        "data_preview": truncate_text(data, 3000) if isinstance(data, str) else None,
        "has_binary_data": data is not None and not isinstance(data, str),
    }

    response = None
    report_error = None

    try:
        response = requests.request(
            method=method,
            url=url,
            headers=headers,
            json=json_payload,
            data=data,
            timeout=timeout,
        )

        elapsed_seconds = round(time.time() - start_time, 3)
        response_text = response.text or ""

        logging.info("API response", extra={"safe_event": "api_response", "method": method,
                     "status_code": response.status_code, "elapsed_seconds": elapsed_seconds})

        response_log = request_log.copy()
        response_log.update({
            "status_code": response.status_code,
            "elapsed_seconds": elapsed_seconds,
            "response_text": truncate_text(response_text, 50000),
        })
        write_api_response_log(response_log)

        response.raise_for_status()
        return response

    except Exception as error:
        report_error = str(error)
        elapsed_seconds = round(time.time() - start_time, 3)
        status_code = response.status_code if response is not None else None
        response_text = response.text if response is not None else None

        logging.error("API failure", extra={"safe_event": "api_failure", "method": method,
                      "status_code": status_code, "elapsed_seconds": elapsed_seconds})

        response_log = request_log.copy()
        response_log.update({
            "status_code": status_code,
            "elapsed_seconds": elapsed_seconds,
            "response_text": truncate_text(response_text, 50000),
            "error": str(error),
        })
        write_api_response_log(response_log)

        raise

    finally:
        # Capture workflow endpoints once per HTTP call, including failures.
        # DICOM upload bodies are omitted from both logs and the HTML.
        if (_REPORT_API_CALLS is not None or _RUN_API_CALLS is not None) and not url.startswith(DCM4CHEE_BASE_URL):
            record = request_log.copy()
            record.update(status_code=response.status_code if response is not None else None,
                          response_text=response.text if response is not None else None,
                          elapsed_seconds=round(time.time() - start_time, 3))
            if report_error:
                record["error"] = report_error
            safe_record = report_value(record)
            if _REPORT_API_CALLS is not None:
                _REPORT_API_CALLS.append(safe_record)
            if _RUN_API_CALLS is not None:
                _RUN_API_CALLS.append(safe_record)


# ============================================================
# SHEET HELPERS
# ============================================================

def is_empty(value):
    if pd.isna(value):
        return True
    value = str(value).strip()
    return value == "" or value.lower() in ["nan", "none", "null"]


def normalize_value(value):
    return "" if is_empty(value) else str(value).strip()


def normalize_dicom_gender_value(value):
    """
    Read the exact gender value from the input sheet.

    DICOM tag:
      PatientSex / Patient's Sex / (0010,0040)

    Behavior:
      empty / (blank) / blank -> do NOT update PatientSex; keep original DICOM value
      all other values -> write the exact value from the sheet

    Examples:
      empty      -> PatientSex not updated
      (blank)   -> PatientSex not updated
      NULL      -> PatientSex = NULL
      null      -> PatientSex = null
      U         -> PatientSex = U
      N/A       -> PatientSex = N/A
      M/F/O     -> PatientSex = M/F/O

    Note:
      Values like NULL, null, U, *, 0, 9, ANONYMIZED, N/A, Trans MTF, etc.
      are intentionally written as-is for negative/edge-case testing.
      pydicom may show a warning for non-standard DICOM CS values.
    """
    if pd.isna(value):
        return DICOM_TAG_REMOVE

    text = str(value).strip()
    lowered = text.lower()

    if lowered in ["", "(blank)", "blank", "empty"]:
        return DICOM_TAG_REMOVE

    return text

def normalize_modality(value):
    return "" if is_empty(value) else str(value).strip().upper()


def normalize_hl7_order(value):
    value = normalize_value(value).lower()

    valid_values = {
        "before": "Before",
        "after": "After",
        "simultaneous": "Simultaneous",
        "existing": "Existing",

        # No ORM / skip HL7 order
        "": "No ORM",
        "null": "No ORM",
        "none": "No ORM",
        "empty": "No ORM",
        "no orm": "No ORM",
        "no_orm": "No ORM",
        "no-orm": "No ORM",
        "no order": "No ORM",
    }

    if value not in valid_values:
        raise AssertionError(
            "Invalid HL7_Order value: {}. Allowed values are Before, After, Simultaneous, Existing, No ORM.".format(value)
        )

    return valid_values[value]


def normalize_oru_check(value, default_order):
    normalized = normalize_value(value).strip().lower()
    if normalized == "same as hl7":
        return "No ORU" if default_order == "No ORM" else default_order
    if normalized in ["", "empty"]:
        return "No ORU"
    if normalized in ["no oru", "skip oru", "no_report", "no report"]:
        return "No ORU"
    order = normalize_hl7_order(normalized)
    if order == "No ORM":
        return "No ORU"
    return order


def get_current_study_date():
    return datetime.now().strftime("%Y%m%d")


def load_hl7_input_sheet():
    """Load ORM and ORU timing conditions from JSON or a compatible spreadsheet."""
    if INPUT_SHEET_PATH:
        assert os.path.isfile(INPUT_SHEET_PATH), "Input sheet not found: {}".format(INPUT_SHEET_PATH)
        if INPUT_SHEET_PATH.lower().endswith(".csv"):
            df = pd.read_csv(INPUT_SHEET_PATH, dtype=str, keep_default_na=False, encoding="utf-8-sig")
        elif INPUT_SHEET_PATH.lower().endswith((".xlsx", ".xls")):
            df = pd.read_excel(INPUT_SHEET_PATH, dtype=str, keep_default_na=False)
        else:
            raise AssertionError("Input sheet must be CSV/XLSX/XLS")
    else:
        assert WORKFLOW_INPUT, "workflow_input is empty in orm_oru_config.json."
        assert all(isinstance(item, dict) for item in WORKFLOW_INPUT), (
            "Each workflow_input entry in orm_oru_config.json must be an object."
        )
        df = pd.DataFrame(WORKFLOW_INPUT, dtype=str).fillna("")
    df.columns = [str(col).strip() for col in df.columns]
    normalized_columns = {
        "".join(character.lower() for character in column if character.isalnum()): column
        for column in df.columns
    }

    def find_column(*names):
        for name in names:
            column = normalized_columns.get(
                "".join(character.lower() for character in name if character.isalnum())
            )
            if column:
                return column
        return None

    mrn_column = find_column("Patient_MRN")
    name_column = find_column("Patient_Name")
    accession_column = find_column("Patient_Accession")
    hl7_order_column = find_column("HL7_Order", "1HL7_Order")
    oru_check_column = find_column("oru_check")
    required = {
        "Patient_MRN": mrn_column,
        "Patient_Name": name_column,
        "Patient_Accession": accession_column,
        "HL7_Order (or 1HL7_Order)": hl7_order_column,
        "oru_check": oru_check_column,
    }
    missing = [name for name, column in required.items() if not column]
    assert not missing, "Missing required columns: {}".format(", ".join(missing))

    rows = []
    for index, item in df.iterrows():
        row_no = index + 2
        mrn = normalize_value(item[mrn_column])
        name = normalize_value(item[name_column])
        accession = normalize_value(item[accession_column])
        if not mrn or not name or not accession:
            raise ValueError("Required patient data missing in workflow_input row {}".format(index + 1))
        raw_order = normalize_value(item[hl7_order_column]).lower()
        raw_oru = normalize_value(item[oru_check_column]).lower()
        if "existing" in (raw_order, raw_oru):
            # Existing columns independently select the APIs to send. Other
            # timing values in this row do not trigger API calls or case creation.
            order = "Existing" if raw_order == "existing" else "No ORM"
            oru_order = "Existing" if raw_oru == "existing" else "No ORU"
        else:
            order = normalize_hl7_order(item[hl7_order_column])
            oru_order = normalize_oru_check(item[oru_check_column], order)
        gender = normalize_dicom_gender_value(item.get("Anonymized DICOM Gender Value", ""))
        anon_cond = normalize_value(item.get("Anonymized Condition", "name & number"))
        orm_cond = normalize_value(item.get("HL7_Order Condition", "name & number & email"))
        rows.append({
            "excel_row_no": row_no,
            "patient_mrn": mrn,
            "patient_name": name,
            "patient_accession": accession,
            "hl7_order": order,
            "oru_order": oru_order,
            "anonymized_dicom_gender_value": gender,
            "anonymized_dicom_gender_display": "<NOT UPDATED>" if gender == DICOM_TAG_REMOVE else gender,
            "anonymized_condition": anon_cond,
            "hl7_order_condition": orm_cond,
            "anonymized_condition_normalized": normalize_physician_condition(anon_cond, "NONE"),
            "hl7_order_condition_normalized": normalize_physician_condition(orm_cond, "NONE"),
        })
    assert rows, "No input rows found"
    return rows


# ============================================================
# MODALITY HELPERS
# ============================================================

def get_available_modalities_from_folder(base_folder):
    return [
        modality for modality in AVAILABLE_MODALITIES
        if os.path.isdir(os.path.join(base_folder, modality))
    ]


def get_random_modality(base_folder):
    modalities = get_available_modalities_from_folder(base_folder)

    if not modalities:
        raise Exception("No modality folders found inside: {}".format(base_folder))

    return random.choice(modalities)


def resolve_primary_modality():
    modality = normalize_modality(DEFAULT_MODALITY)

    if modality in ["", "RANDOM"]:
        return get_random_modality(Sample_studies_path)

    return modality


# ============================================================
# ANONYMIZATION
# ============================================================

def build_anonymization_profile(patient_mrn, patient_name, accession_no, study_date, anonymized_condition, anonymized_dicom_gender_value):
    profile = {
        "PatientName": str(patient_name),
        "PatientID": str(patient_mrn),
        "PatientBirthDate": DICOM_PATIENT_BIRTH_DATE,
        "AccessionNumber": str(accession_no),
        "StudyDate": str(study_date),

        # Patient's Sex - DICOM tag (0010,0040)
        # pydicom keyword: PatientSex
        "PatientSex": anonymized_dicom_gender_value,
    }

    profile.update(build_anonymized_study_physician_profile(anonymized_condition))
    return profile


def anonymize_dicom_file(input_path, output_path, study_uid_map, series_uid_map, profile):
    try:
        ds = pydicom.dcmread(input_path)

        original_study_uid = str(ds.StudyInstanceUID)
        original_series_uid = str(ds.SeriesInstanceUID)

        if original_study_uid not in study_uid_map:
            study_uid_map[original_study_uid] = generate_uid()

        ds.StudyInstanceUID = study_uid_map[original_study_uid]

        if original_series_uid not in series_uid_map:
            series_uid_map[original_series_uid] = generate_uid()

        ds.SeriesInstanceUID = series_uid_map[original_series_uid]
        ds.SOPInstanceUID = generate_uid()

        for tag_name, new_value in profile.items():
            if new_value == DICOM_TAG_REMOVE:
                if tag_name == "PatientSex":
                    # Requirement: empty / blank gender value means do NOT update PatientSex.
                    # Keep the original DICOM PatientSex value unchanged.
                    continue

                # For other anonymization fields, DICOM_TAG_REMOVE still means remove the tag.
                if tag_name in ds:
                    try:
                        delattr(ds, tag_name)
                    except Exception:
                        data_element = ds.data_element(tag_name)
                        if data_element is not None:
                            del ds[data_element.tag]
                continue

            if tag_name in ds:
                ds.data_element(tag_name).value = new_value
            else:
                setattr(ds, tag_name, new_value)

        ds.remove_private_tags()

        ensure_dir(os.path.dirname(output_path))
        ds.save_as(output_path)

        return True

    except Exception as error:
        logging.error("Could not anonymize file {}: {}".format(input_path, error))
        return False


def anonymize_folder_recursively(input_root, output_root, profile):
    study_uid_map = {}
    series_uid_map = {}

    dicom_paths = [
        os.path.join(dirpath, filename)
        for dirpath, _, filenames in os.walk(input_root)
        for filename in filenames
        if filename.lower().endswith(".dcm")
    ]

    if not dicom_paths:
        logging.warning("No DICOM files found in source folder: {}".format(input_root))
        return {
            "success": False,
            "total_files": 0,
            "processed_files": 0,
            "output_root": output_root,
        }

    processed_files = 0
    folder_name = os.path.basename(output_root)

    for input_path in tqdm(dicom_paths, desc="Saving to {}".format(folder_name)):
        relative_path = os.path.relpath(input_path, input_root)
        output_path = os.path.join(output_root, relative_path)

        if anonymize_dicom_file(input_path, output_path, study_uid_map, series_uid_map, profile):
            processed_files += 1

    return {
        "success": processed_files > 0,
        "total_files": len(dicom_paths),
        "processed_files": processed_files,
        "output_root": output_root,
    }


def anonymize_primary_study(row):
    modality = resolve_primary_modality()
    source_folder = os.path.join(Sample_studies_path, modality)

    if not os.path.isdir(source_folder):
        raise IOError("Source modality folder does not exist: {}".format(source_folder))

    output_folder_name = "Primary-{}_{}".format(row["patient_mrn"], row["patient_accession"])
    output_folder = os.path.join(Anonymized_studies_targetpath, output_folder_name)

    if os.path.isdir(output_folder):
        shutil.rmtree(output_folder, ignore_errors=True)

    study_date = get_current_study_date()

    profile = build_anonymization_profile(
        row["patient_mrn"],
        row["patient_name"],
        row["patient_accession"],
        study_date,
        row.get("anonymized_condition", ""),
        row.get("anonymized_dicom_gender_value", DICOM_TAG_REMOVE),
    )

    logging.info(
        "Anonymizing primary study: MRN={}, Name={}, Accession={}, Modality={}, StudyDate={}, PatientSex={}, AnonymizedCondition={}".format(
            row["patient_mrn"],
            row["patient_name"],
            row["patient_accession"],
            modality,
            study_date,
            row.get("anonymized_dicom_gender_display", ""),
            row.get("anonymized_condition", ""),
        )
    )

    result = anonymize_folder_recursively(source_folder, output_folder, profile)

    assert result["success"], "Primary anonymization failed for row {}".format(row["excel_row_no"])

    return [result["output_root"]]


# ============================================================
# DICOM METADATA
# ============================================================

def get_dicom_files(folder_path):
    return [
        os.path.join(dirpath, filename)
        for dirpath, _, filenames in os.walk(folder_path)
        for filename in filenames
        if filename.lower().endswith(".dcm")
    ]


def read_study_info(study_folder):
    dicom_files = get_dicom_files(study_folder)

    assert dicom_files, "No DICOM files found in folder: {}".format(study_folder)

    first_ds = pydicom.dcmread(dicom_files[0], stop_before_pixels=True)

    study_uid = str(first_ds.StudyInstanceUID)
    series_uids = set()

    for dicom_file in dicom_files:
        ds = pydicom.dcmread(dicom_file, stop_before_pixels=True)

        assert str(ds.StudyInstanceUID) == study_uid, "StudyInstanceUID mismatch in {}".format(dicom_file)

        if hasattr(ds, "SeriesInstanceUID"):
            series_uids.add(str(ds.SeriesInstanceUID))

    folder_name = os.path.basename(study_folder)

    return {
        "folder_path": study_folder,
        "folder_name": folder_name,
        "is_primary": folder_name.startswith("Primary-"),
        "study_instance_uid": study_uid,
        "patient_id": str(getattr(first_ds, "PatientID", "")),
        "patient_name": str(getattr(first_ds, "PatientName", "")),
        "patient_sex": str(getattr(first_ds, "PatientSex", "")),
        "accession_number": str(getattr(first_ds, "AccessionNumber", "")),
        "modality": str(getattr(first_ds, "Modality", "")),
        "study_date": str(getattr(first_ds, "StudyDate", "")),
        "image_count": len(dicom_files),
        "series_count": len(series_uids),
        "dicom_files": dicom_files,
    }


def read_studies_from_output_folders(output_folders):
    studies = [read_study_info(folder) for folder in output_folders]

    primary_count = len([study for study in studies if study["is_primary"]])

    assert primary_count == 1, "Expected exactly one primary study. Found: {}".format(primary_count)

    return studies


# ============================================================
# API FUNCTIONS
# ============================================================

def check_study_in_docpanel(study_uid):
    url = "{}/federated/check-study?studyInstanceUid={}".format(CASE_CREATION_BASE_URL, study_uid)
    return api_request("GET", url, headers=auth_headers_json()).json()


def is_retryable_upload_error(error):
    """
    Returns True for temporary upload failures that can usually succeed on retry.
    Includes HTTP 500/502/503/504/429 and network timeout/connection reset errors.
    """
    if isinstance(error, requests.exceptions.HTTPError):
        response = getattr(error, "response", None)
        status_code = response.status_code if response is not None else None
        return status_code in [500, 502, 503, 504, 429]

    return isinstance(
        error,
        (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            ConnectionResetError,
        ),
    )


def upload_dicom_file_to_dcm4chee(dicom_file, max_retries=6):
    """
    Upload one DICOM file to dcm4chee using STOW-RS.

    Fix for intermittent failures:
      - 502 Bad Gateway
      - 500/503/504 server errors
      - 429 Too Many Requests
      - Connection reset by peer
      - Timeout

    HTTP 415 still retries once with the alternate multipart Content-Type.
    """
    url = "{}/studies".format(DCM4CHEE_BASE_URL)
    last_error = None

    for attempt in range(1, max_retries + 1):
        boundary = "dicom_boundary_{}".format(uuid.uuid4().hex)

        with open(dicom_file, "rb") as file_obj:
            dicom_bytes = file_obj.read()

        file_name = os.path.basename(dicom_file)

        body = (
            "--{}\r\n".format(boundary) +
            "Content-Type: application/dicom\r\n" +
            "Content-Location: {}\r\n".format(file_name) +
            "\r\n"
        ).encode("utf-8") + dicom_bytes + (
            "\r\n--{}--\r\n".format(boundary)
        ).encode("utf-8")

        content_types_to_try = [
            'multipart/related; type="application/dicom"; boundary={}'.format(boundary),
            "multipart/related; type=application/dicom; boundary={}".format(boundary),
        ]

        retry_current_file = False

        for index, content_type in enumerate(content_types_to_try):
            headers = {
                "Authorization": "Bearer {}".format(token),
                "Content-Type": content_type,
                "Accept": "application/dicom+json",
            }

            try:
                return api_request("POST", url, headers=headers, data=body)

            except requests.exceptions.HTTPError as error:
                status_code = error.response.status_code if error.response is not None else None
                last_error = error

                if status_code == 415 and index < len(content_types_to_try) - 1:
                    logging.warning(
                        "STOW upload returned 415 with Content-Type '{}'. Retrying alternate Content-Type.".format(
                            content_type
                        )
                    )
                    continue

                if status_code in [500, 502, 503, 504, 429] and attempt < max_retries:
                    wait_seconds = min(60, 2 ** attempt)
                    logging.warning(
                        "Temporary HTTP {} during DICOM upload. Retry {}/{} after {}s | File={}".format(
                            status_code,
                            attempt,
                            max_retries,
                            wait_seconds,
                            dicom_file,
                        )
                    )
                    time.sleep(wait_seconds)
                    retry_current_file = True
                    break

                raise

            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                ConnectionResetError,
            ) as error:
                last_error = error

                if attempt < max_retries:
                    wait_seconds = min(60, 2 ** attempt)
                    logging.warning(
                        "Temporary connection issue during DICOM upload. Retry {}/{} after {}s | File={} | Error={}".format(
                            attempt,
                            max_retries,
                            wait_seconds,
                            dicom_file,
                            error,
                        )
                    )
                    time.sleep(wait_seconds)
                    retry_current_file = True
                    break

                raise

        if retry_current_file:
            continue

    raise last_error

def upload_study_to_dcm4chee(study):
    dicom_files = study["dicom_files"]
    total_files = len(dicom_files)
    uploaded_count = 0
    failed_files = []

    logging.info(
        "Uploading study UID={}, Images={}, Workers={}".format(
            study["study_instance_uid"],
            total_files,
            MAX_UPLOAD_WORKERS,
        )
    )

    write_stdout(
        "\nUploading study {} UID={} Images={}".format(
            study["folder_name"],
            study["study_instance_uid"],
            total_files,
        )
    )

    # First pass: upload using configured workers.
    with ThreadPoolExecutor(max_workers=MAX_UPLOAD_WORKERS) as executor:
        future_to_file = {
            executor.submit(upload_dicom_file_to_dcm4chee, dicom_file): dicom_file
            for dicom_file in dicom_files
        }

        for future in tqdm(
            as_completed(future_to_file),
            total=total_files,
            desc="Uploading DICOM files",
            unit="file",
        ):
            dicom_file = future_to_file[future]

            try:
                future.result()
                uploaded_count += 1

            except Exception as error:
                failed_files.append({
                    "file": dicom_file,
                    "error": str(error),
                    "exception": error,
                })
                logging.error("Upload failed for file: {}. Error: {}".format(dicom_file, error))

    # Second pass: retry failed files sequentially.
    # This fixes intermittent 502/503 gateway errors caused by server load.
    if failed_files:
        logging.warning(
            "First upload pass completed with failures. Success={}, Failed={}, Total={}. Retrying failed files sequentially.".format(
                uploaded_count,
                len(failed_files),
                total_files,
            )
        )

        retry_failed_files = failed_files
        failed_files = []

        for failed in retry_failed_files:
            dicom_file = failed["file"]
            try:
                logging.info("Retrying failed DICOM file sequentially: {}".format(dicom_file))
                upload_dicom_file_to_dcm4chee(dicom_file, max_retries=8)
                uploaded_count += 1

            except Exception as error:
                failed_files.append({
                    "file": dicom_file,
                    "error": str(error),
                    "exception": error,
                })
                logging.error("Sequential retry failed for file: {}. Error: {}".format(dicom_file, error))

    if failed_files:
        logging.error(
            "Upload completed with failures. Success={}, Failed={}, Total={}".format(
                uploaded_count,
                len(failed_files),
                total_files,
            )
        )

        for failed in failed_files[:10]:
            logging.error("Failed file: {} | Error: {}".format(failed["file"], failed["error"]))

        raise AssertionError(
            "DICOM upload failed for {} file(s) in study UID={}".format(
                len(failed_files),
                study["study_instance_uid"],
            )
        )

    logging.info(
        "Upload completed successfully for UID={}. Uploaded={}/{}".format(
            study["study_instance_uid"],
            uploaded_count,
            total_files,
        )
    )

    write_stdout(
        "\nUploaded {}/{} files for UID={}".format(
            uploaded_count,
            total_files,
            study["study_instance_uid"],
        )
    )

    return uploaded_count

def verify_study_in_dcm4chee(study_uid, max_retries=DCM4CHEE_VERIFY_RETRIES):
    """
    Verify that the study exists in DCM4CHEE.

    Fix for your latest failure:
      Upload finished successfully: Uploaded=213/213
      Then verification GET timed out after 180 seconds.

    This is usually because DCM4CHEE/nginx is still indexing or busy after a large upload.
    So we retry the verification GET with a longer timeout instead of failing the row immediately.
    """
    url = "{}/studies?StudyInstanceUID={}".format(DCM4CHEE_BASE_URL, study_uid)
    last_error = None

    for attempt in range(1, max_retries + 1):
        try:
            response = api_request(
                "GET",
                url,
                headers={
                    "Authorization": "Bearer {}".format(token),
                    "Accept": "application/dicom+json",
                },
                timeout=DCM4CHEE_VERIFY_TIMEOUT,
            )

            data = response.json()
            if data:
                logging.info(
                    "DCM4CHEE verification success for StudyInstanceUID={} on attempt {}/{}".format(
                        study_uid, attempt, max_retries
                    )
                )
                return data

            last_error = AssertionError("Empty DCM4CHEE verify response for StudyInstanceUID={}".format(study_uid))
            logging.warning(
                "DCM4CHEE verify returned empty response. Retry {}/{} after {}s | StudyInstanceUID={}".format(
                    attempt, max_retries, DCM4CHEE_VERIFY_WAIT_SECONDS, study_uid
                )
            )

        except (
            requests.exceptions.ReadTimeout,
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.HTTPError,
        ) as error:
            last_error = error
            status_code = error.response.status_code if getattr(error, "response", None) is not None else None

            # Retry only temporary server/gateway errors. For other HTTP errors, fail fast.
            if isinstance(error, requests.exceptions.HTTPError) and status_code not in [500, 502, 503, 504, 429]:
                raise

            logging.warning(
                "Temporary DCM4CHEE verify issue. Retry {}/{} after {}s | Status={} | StudyInstanceUID={} | Error={}".format(
                    attempt, max_retries, DCM4CHEE_VERIFY_WAIT_SECONDS, status_code, study_uid, error
                )
            )

        if attempt < max_retries:
            time.sleep(DCM4CHEE_VERIFY_WAIT_SECONDS * attempt)

    raise last_error


def create_case(studies, response_capture=None):
    case_details = []

    for study in studies:
        case_details.append({
            "studyInstanceUid": study["study_instance_uid"],
            "locationId": ic_id,
            "isPrimary": study["is_primary"],
            "studyId": 0,
            "StudyImageCount": study["image_count"],
            "SeriesCount": study["series_count"],
        })

    payload = {
        "consumerGuid": None,
        "createAsNewCase": False,
        "caseDetails": case_details,
    }

    logging.info("Create case payload:")
    logging.info(json.dumps(payload, indent=2))

    url = "{}/case/create-case".format(CASE_CREATION_BASE_URL)

    try:
        response = api_request("POST", url, headers=auth_headers_json(), json_payload=payload)
        try:
            result = response.json()
        except ValueError:
            result = {"response_text": response.text}
        if response_capture is not None:
            response_capture["status_code"] = response.status_code
            response_capture["response"] = result
        return result
    except Exception as error:
        if response_capture is not None:
            http_status, error_body = extract_http_details(error)
            response_capture["status_code"] = http_status
            response_capture["response"] = error_body
        raise


def extract_case_id_and_case_number(create_case_response):
    possible_sources = []

    if isinstance(create_case_response, list):
        possible_sources.extend(create_case_response)

    elif isinstance(create_case_response, dict):
        possible_sources.append(create_case_response)

        for key in ["content", "data", "result", "response"]:
            value = create_case_response.get(key)

            if isinstance(value, dict):
                possible_sources.append(value)

            elif isinstance(value, list):
                possible_sources.extend(value)

    for source in possible_sources:
        if not isinstance(source, dict):
            continue

        case_id = (
            source.get("caseId")
            or source.get("case_id")
            or source.get("id")
            or source.get("CaseId")
        )

        case_number = (
            source.get("caseNumber")
            or source.get("case_number")
            or source.get("caseNo")
            or source.get("CaseNumber")
            or source.get("case_no")
        )

        if case_id and case_number:
            return case_id, case_number

    raise AssertionError(
        "Could not extract caseId/caseNumber. Response: {}".format(create_case_response)
    )


def _find_key_value_recursive(value, key_name):
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() == key_name.lower():
                return item

            found = _find_key_value_recursive(item, key_name)
            if found is not None:
                return found

    elif isinstance(value, list):
        for item in value:
            found = _find_key_value_recursive(item, key_name)
            if found is not None:
                return found

    return None


# ============================================================
# CASE DETAILS SAVE + EXCEL SUMMARY
# ============================================================

CASE_DETAILS_MEMORY = []


def load_saved_case_details():
    """
    Keep case details only in memory.
    JSON and CSV output files are not required and will not be created.
    """
    return CASE_DETAILS_MEMORY


def save_execution_summary_excel(all_case_details):
    """
    Generates an Excel summary after the code runs.
    Output file:
      /home/docpanel/Automation/python_code/tests/ORM_logic/output result/hl7_order_execution_summary.xlsx

    Excel summary columns:
      S.no, Anonymized Studies, MRN, Study_instance id,
      case creation Imaging center Id, Processed order,
      Order Received Message, HL7_Order,
      Case created message, Result
    """
    from orm_workflow import get_hl7_response_message

    excel_rows = []

    for index, item in enumerate(all_case_details, start=1):
        excel_rows.append({
            "S.no": index,
            "Anonymized Studies": item.get("anonymized_studies", ""),
            "MRN": item.get("patient_mrn", ""),
            "Study_instance id": item.get("primary_study_uid", ""),
            "case creation Imaging center Id": item.get("ic_id", ""),
            "Processed order": item.get("processed_order", ""),
            "Order Received Message": item.get("order_response_message") or get_hl7_response_message(item.get("hl7_response_summary", "")),
            "HL7_Order": item.get("hl7_order_status", ""),
            "Anonymized DICOM Gender Value": item.get("anonymized_dicom_gender_display", ""),
            "Anonymized Condition": item.get("anonymized_condition", ""),
            "HL7_Order Condition": item.get("hl7_order_condition", ""),
            "Case created message": item.get("case_created_message", ""),
            "Result": item.get("result", "")
        })

    df = pd.DataFrame(excel_rows)

    try:
        with pd.ExcelWriter(CASE_DETAILS_EXCEL, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="Execution Summary")

            worksheet = writer.sheets["Execution Summary"]

            # Import inside function. Install openpyxl if this fails:
            # python3 -m pip install openpyxl
            from openpyxl.styles import Font, PatternFill, Border, Side, Alignment

            header_fill = PatternFill("solid", fgColor="D9EAF7")
            header_font = Font(bold=True, color="000000")
            thin_border = Border(
                left=Side(style="thin", color="BFBFBF"),
                right=Side(style="thin", color="BFBFBF"),
                top=Side(style="thin", color="BFBFBF"),
                bottom=Side(style="thin", color="BFBFBF"),
            )

            for cell in worksheet[1]:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                cell.border = thin_border

            for row_cells in worksheet.iter_rows(min_row=2):
                for cell in row_cells:
                    cell.alignment = Alignment(vertical="top", wrap_text=True)
                    cell.border = thin_border

            column_widths = {
                "A": 10,
                "B": 22,
                "C": 22,
                "D": 48,
                "E": 30,
                "F": 20,
                "G": 38,
                "H": 18,
                "I": 28,
                "J": 28,
                "K": 32,
                "L": 28,
                "M": 18,
            }

            for column_letter, width in column_widths.items():
                worksheet.column_dimensions[column_letter].width = width

            worksheet.freeze_panes = "A2"
            worksheet.auto_filter.ref = worksheet.dimensions

        logging.info("Excel summary created: {}".format(CASE_DETAILS_EXCEL))

    except ModuleNotFoundError as error:
        raise ModuleNotFoundError(
            "openpyxl is required to generate the Excel file. "
            "Install it using: python3 -m pip install openpyxl"
        ) from error


def save_case_details(all_case_details):
    """
    Generate only the Excel output file.
    Do not create hl7_order_case_details.json.
    Do not create hl7_order_case_details.csv.
    """
    save_execution_summary_excel(all_case_details)


def append_case_detail(case_detail):
    new_case_number = str(case_detail.get("case_number") or "").strip()
    new_excel_row_no = str(case_detail.get("excel_row_no") or "").strip()
    new_mrn = str(case_detail.get("patient_mrn") or "").strip()
    new_accession = str(case_detail.get("patient_accession") or "").strip()

    updated = False

    for index, item in enumerate(CASE_DETAILS_MEMORY):
        old_case_number = str(item.get("case_number") or "").strip()
        old_excel_row_no = str(item.get("excel_row_no") or "").strip()
        old_mrn = str(item.get("patient_mrn") or "").strip()
        old_accession = str(item.get("patient_accession") or "").strip()

        same_case = new_case_number and old_case_number and new_case_number == old_case_number
        same_excel_row = new_excel_row_no and old_excel_row_no and new_excel_row_no == old_excel_row_no
        same_patient_accession = (
            new_mrn and old_mrn and new_accession and old_accession
            and new_mrn == old_mrn
            and new_accession == old_accession
        )

        if same_case or same_excel_row or same_patient_accession:
            CASE_DETAILS_MEMORY[index] = case_detail
            updated = True
            break

    if not updated:
        CASE_DETAILS_MEMORY.append(case_detail)

    save_case_details(CASE_DETAILS_MEMORY)


def delete_output_folders(output_folders):
    root = os.path.realpath(Anonymized_studies_targetpath)
    sample_root = os.path.realpath(Sample_studies_path)
    for folder in output_folders:
        actual = os.path.realpath(folder)
        if (os.path.dirname(actual) != root or
                not os.path.basename(actual).startswith("Primary-") or
                os.path.commonpath([actual, sample_root]) == sample_root):
            raise ValueError("Unsafe cleanup path, refusing delete: {}".format(folder))
        if os.path.isdir(actual):
            logging.info("Deleting generated anonymized study: {}".format(actual))
            shutil.rmtree(actual)


# ============================================================
# CREATE CASE RESPONSE HELPERS
# ============================================================

def get_create_case_response_message(create_case_response):
    """
    Extract only useful message from create-case API response.

    Do NOT write the full create-case response into Excel.

    Examples:
    1) Success with message=None:
       [{"status":"Success","caseId":20235138,"caseNumber":2044331,"studyId":4991862,"message":None}]
       Excel message:
       Case created successfully | CaseId: 20235138 | CaseNumber: 2044331 | StudyId: 4991862

    2) Same study already exists:
       [{"status":"Failed","message":"This study is already assigned ... A new case was not created."}]
       Excel message:
       This study is already assigned ... A new case was not created.
    """

    def first_dict(value):
        if isinstance(value, list) and value:
            for item in value:
                if isinstance(item, dict):
                    return item

        if isinstance(value, dict):
            for key in ["content", "data", "result", "response"]:
                nested_value = value.get(key)
                found = first_dict(nested_value)
                if found:
                    return found

            return value

        return None

    def find_message(value):
        if isinstance(value, dict):
            for key in ["message", "Message", "sys_msg", "sysMsg", "errorMessage", "ErrorMessage"]:
                message = value.get(key)
                if message not in [None, ""]:
                    return str(message)

            for nested_value in value.values():
                found = find_message(nested_value)
                if found:
                    return found

        elif isinstance(value, list):
            for item in value:
                found = find_message(item)
                if found:
                    return found

        return ""

    # If API gives an actual message, use that.
    actual_message = find_message(create_case_response)
    if actual_message:
        return actual_message

    # If message is None on Success, build a short readable message.
    source = first_dict(create_case_response)
    if isinstance(source, dict):
        status = str(source.get("status") or source.get("Status") or "").strip()
        case_id = source.get("caseId") or source.get("case_id") or source.get("CaseId") or ""
        case_number = source.get("caseNumber") or source.get("case_number") or source.get("CaseNumber") or ""
        study_id = source.get("studyId") or source.get("study_id") or source.get("StudyId") or ""

        if status.lower() == "success":
            message_parts = ["Case created successfully"]

            if case_id:
                message_parts.append("CaseId: {}".format(case_id))

            if case_number:
                message_parts.append("CaseNumber: {}".format(case_number))

            if study_id:
                message_parts.append("StudyId: {}".format(study_id))

            return " | ".join(message_parts)

        if status:
            return status

    return ""


def is_same_study_already_assigned_response(create_case_response):
    """
    Handles response like:
    [
        {
            "status": "Failed",
            "message": "This study is already assigned as the primary study to an existing case in this client. A new case was not created."
        }
    ]

    In this case:
      - new case should not be created
      - RTA should not be called
      - HL7/order should still be received/validated
      - Excel should show Pass with case-created message
    """
    response_text = json.dumps(create_case_response, default=str).lower()

    duplicate_messages = [
        "already assigned as the primary study",
        "a new case was not created",
        "already assigned",
        "existing case",
    ]

    return any(message in response_text for message in duplicate_messages)


# ============================================================
# TEST - HL7 ORDER FLOW
# Before Flow:
#   1. Read patient details from CSV/Excel
#   2. Anonymize DICOM studies
#   3. Send HL7 Order and ORU before upload
#   4. Upload DICOM files to DCM4CHEE/PACS
#   5. Verify study uploaded successfully
#   6. Create Case in DocPanel
#   7. Generate Excel Summary Report
#
# After Flow:
#   1. Read patient details from CSV/Excel
#   2. Anonymize DICOM studies
#   3. Upload DICOM files to DCM4CHEE/PACS
#   4. Verify study uploaded successfully
#   5. Create Case in DocPanel
#   6. Send HL7 Order and ORU after case creation
#   7. Generate Excel Summary Report
#
# Simultaneous Flow:
#   1. Read patient details from CSV/Excel
#   2. Anonymize DICOM studies
#   3. Upload DICOM files to DCM4CHEE/PACS
#   4. Verify study uploaded successfully
#   5. Create Case, send HL7 Order, and send ORU at the same time
#   6. Generate Excel Summary Report
# ============================================================

RESULT_HEADERS = [
    "S.No", "Case Number", "Order Type", "Status Code", "Execution Status",
    "Case create response", "ORM Response", "ORU Response", "ORU Job ID",
    "ORU Status Code", "Error Details",
    "Order API Start Time", "Order API End Time",
    "Performance Time (seconds)", "ORU API Start Time", "ORU API End Time",
    "ORU Performance Time (seconds)", "API Response Timings",
    "Total API Response Time (seconds)", "Total Workflow Time (seconds)",
    "ORU Job Status", "ORU Job Status Response", "ORU Job Check Error", "ORU Job Checked At", "ORU Type", "Routed Case ID", "Case Update Validation",
    "ORM Field Validation", "ORU Display Name Validation", "Validation Details",
    "ORM Matched State", "Expected Dashboard", "Routing Status", "Dashboard Validation", "ORM Settings Response", "Case Mode"
]


def response_as_excel_text(value):
    """Store each API's own response, not the combined PASS/FAIL message."""
    if value is None:
        return "Not called"
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, default=str)
    # Excel cells have a maximum length of 32,767 characters.
    return truncate_text(str(value), 32000)


def api_response_timing_summary(api_calls):
    """Return one reportable timing record per captured workflow HTTP call."""
    timings = []
    for call in api_calls:
        elapsed = call.get("elapsed_seconds")
        timings.append({
            "method": call.get("method", ""),
            "url": report_value(call.get("url", "")),
            "status_code": call.get("status_code"),
            "elapsed_seconds": elapsed,
        })
    total = round(sum(
        elapsed for elapsed in (call.get("elapsed_seconds") for call in api_calls)
        if isinstance(elapsed, (int, float))
    ), 3)
    return timings, total


def write_results_excel(results, destination, run_timing=None):
    """Persist after EACH row so interrupted runs retain completed results."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Workflow Execution Results"
    sheet.append(RESULT_HEADERS)
    for item in results:
        sheet.append([item.get(k, "") for k in RESULT_HEADERS])
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="17365D")
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    widths = [10, 20, 18, 16, 18, 85, 85, 85, 24, 16, 65, 34, 34, 28, 34, 34, 28, 70, 32, 30, 65, 18]
    for idx, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(idx)].width = width
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=(cell.column in (6, 7, 8, 11)))
    timing_sheet = workbook.create_sheet("Run Summary")
    timing_sheet.append(["Metric", "Value"])
    timing = run_timing_summary(run_timing)
    timing_sheet.append(["Start (IST)", timing["start"]])
    timing_sheet.append(["End (IST)", timing["end"]])
    timing_sheet.append(["Total run duration (seconds)", timing["duration"]])
    timing_sheet.append(["Sum of request durations (seconds)", timing["request_duration"]])
    for cell in timing_sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="17365D")
    timing_sheet.column_dimensions["A"].width = 38
    timing_sheet.column_dimensions["B"].width = 36
    ensure_dir(os.path.dirname(destination))
    temporary = destination + ".tmp.xlsx"
    workbook.save(temporary)
    os.replace(temporary, destination)


def extract_http_details(error):
    response = getattr(error, "response", None)
    if response is not None:
        return response.status_code, truncate_text(response.text, 30000)
    return "", "{}: {}".format(type(error).__name__, error)



def value_at_path(value, path):
    """Read a scoped dotted path, including JSON-encoded fields and list indexes."""
    for part in path.split(".") if path else []:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                raise AssertionError("Expected JSON object while reading {}".format(path))
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            raise AssertionError("Missing case-detail field: {}".format(path))
    return value


def comparable_value(value):
    """Ignore surrounding whitespace and scalar number/string serialization only."""
    if isinstance(value, dict):
        return {key: comparable_value(child) for key, child in value.items()}
    if isinstance(value, list):
        return [comparable_value(child) for child in value]
    if value is None or isinstance(value, bool):
        return value
    return str(value).strip()


def assert_case_fields(record, expected, field_paths=None):
    """Check all fields and report every mismatch; absent fields never pass."""
    mismatches = []
    for field, wanted in expected.items():
        path = (field_paths or {}).get(field, field)
        try:
            actual = value_at_path(record, path)
            if isinstance(actual, str) and isinstance(wanted, (dict, list)):
                try:
                    actual = json.loads(actual)
                except ValueError:
                    pass
            if comparable_value(actual) != comparable_value(wanted):
                mismatches.append("{}: expected={!r}, actual={!r}".format(path, wanted, actual))
        except AssertionError as error:
            mismatches.append(str(error))
    assert not mismatches, " | ".join(mismatches)


class RoutingPayloadError(AssertionError):
    """A rejected routing request cannot recover by retrying the same body."""


def assert_validation_api_body(body):
    """Reject explicit transport-success/application-failure envelopes."""
    assert isinstance(body, (dict, list)) and body, "Validation API returned empty/non-object JSON"
    if isinstance(body, dict):
        for envelope in (body, body.get("response", {})):
            if not isinstance(envelope, dict):
                continue
            if "error" in envelope:
                assert envelope["error"] in (None, False, 0, "0", ""), "Validation API reported error: {} ({})".format(envelope["error"], envelope.get("message", ""))
            if "success" in envelope:
                assert str(envelope["success"]).lower() in ("true", "1"), "Validation API reported success=false"
            assert str(envelope.get("status", "")).lower() not in ("failed", "failure", "error"), "Validation API reported failure"


def fetch_routing_primaries(row, capture):
    """Look up candidate cases using this CSV row's MRN."""
    payload = {"search_by": "mrn", "search_value": row["patient_mrn"]}
    capture["routing_request"] = payload
    response = api_request("POST", ROUTING_URL,
                           headers=auth_headers_json(), json_payload=payload)
    body = response.json()
    capture["routing_response"] = body
    envelope = body.get("response", body) if isinstance(body, dict) else {}
    if isinstance(envelope, dict) and str(envelope.get("message", "")).strip().lower() == "invalid payload":
        raise RoutingPayloadError(
            "Routing API rejected the POST body: Invalid Payload. "
            "Routing lookup uses search_by=mrn and the current CSV Patient_MRN as search_value."
        )
    assert_validation_api_body(body)
    content = body.get("content", []) if isinstance(body, dict) else []
    primaries = [item["primary"] for item in content
                 if isinstance(item, dict) and isinstance(item.get("primary"), dict)]
    return primaries


def fetch_routed_case_id(row, created_case_id, case_number, capture):
    """Resolve the workspace ID from the routing API's selected primary case."""
    primaries = fetch_routing_primaries(row, capture)
    matching = [item for item in primaries if str(item.get("case_number")) == str(case_number)]
    assert len(matching) == 1, "Routing response must contain exactly one primary for case number {}".format(case_number)
    primary = matching[0]
    routed_id = primary.get("case_id")
    assert routed_id and str(routed_id).isdigit(), "Routing primary.case_id must be a positive integer"
    assert int(routed_id) > 0, "Routing primary.case_id must be positive"
    capture["case_id"] = str(routed_id)
    capture["routing_status"] = primary.get("status")
    return str(routed_id)



def uses_existing_case(row):
    return "Existing" in (row["hl7_order"], row["oru_order"])



def needs_orm_dashboard_check(row):
    return row["hl7_order"] != "No ORM" and not uses_existing_case(row)

def resolve_existing_case(row, capture):
    """Select one existing primary by MRN + accession; never create a fallback case."""
    primaries = fetch_routing_primaries(row, capture)
    matches = [primary for primary in primaries
               if str(primary.get("patent_id", primary.get("patient_id", ""))).strip() == row["patient_mrn"]
               and str(primary.get("assession_number", primary.get("accession_number", ""))).strip() == row["patient_accession"]]
    assert len(matches) == 1, "Existing lookup requires exactly one case for MRN={} accession={}; found {}".format(
        row["patient_mrn"], row["patient_accession"], len(matches))
    primary = matches[0]
    case_id = primary.get("case_id")
    case_number = primary.get("case_number")
    assert case_id and str(case_id).isdigit() and int(case_id) > 0 and case_number, "Existing case has no valid case_id/case_number"
    capture.update(case_id=str(case_id), routing_status=primary.get("status"))
    studies = []
    if row["hl7_order"] == "Existing":
        uid = primary.get("study_instance_id")
        modality = primary.get("modality")
        date = str(primary.get("study_date") or "").replace("-", "")[:8]
        assert uid and modality and len(date) == 8 and date.isdigit(), "Existing primary is missing study UID, modality or study date needed for ORM"
        sex = str(primary.get("patent_gender", primary.get("patient_gender", "")) or "").strip()
        sex = {"male": "M", "female": "F", "other": "O"}.get(sex.lower(), sex)
        studies.append({"is_primary": True, "study_instance_uid": str(uid),
                        "study_date": date, "modality": modality, "patient_sex": sex})
    return str(case_id), str(case_number), studies

def fetch_case_detail_record(case_id, capture):
    template = CASE_DETAILS_URL_TEMPLATE
    assert "{case_id}" in template, "CASE_DETAILS_URL_TEMPLATE must contain {case_id}"
    url = template.replace("{case_id}", quote(str(case_id), safe=""))
    params = {"user_id": ic_id,
              "viewer_local_accelerator": "undefined", "prior": "true"}
    url += ("&" if "?" in url else "?") + urlencode(params)
    response = api_request("GET", url, headers=auth_headers_json())
    body = response.json()
    capture["case_details_response"] = body
    assert_validation_api_body(body)
    data = body.get("data") if isinstance(body, dict) else None
    if isinstance(data, dict) and "case" in data:
        assert isinstance(data["case"], dict) and str(data["case"].get("case_id")) == str(case_id), "Case-details data.case.case_id does not match routed ID"
        return data
    content = body.get("content", []) if isinstance(body, dict) else []
    records = []
    for item in content:
        if isinstance(item, dict):
            record = item.get("primary", item)
            if isinstance(record, dict) and str(record.get("case_id")) == str(case_id):
                records.append(record)
    assert records, "Case-details response does not contain routed case ID {}".format(case_id)
    # A case may have multiple study rows; retain only its primary when flagged.
    primary_records = [record for record in records if record.get("is_primary") in (True, 1, "1")]
    if primary_records:
        records = primary_records
    assert len(records) == 1, "Ambiguous case-details response: no unique primary study row"
    return records[0]


def verify_case_updates(row, created_case_id, case_number, orm_capture, report_capture, capture):
    """Poll the read APIs only; never resend orders/reports during validation."""
    from orm_workflow import validate_orm_case_details, assert_orm_dashboard_status
    from oru_workflow import validate_oru_case_details, update_oru_job_status, OruJobFailed

    enabled = row["hl7_order"] != "No ORM" or row["oru_order"] != "No ORU"
    if not enabled:
        return
    capture["status"] = "FAIL"
    if uses_existing_case(row):
        capture["dashboard_validation"] = "Skipped (Existing case)"
    attempts = int(VALIDATION_SETTINGS.get("MAX_ATTEMPTS", 60))
    wait_seconds = float(VALIDATION_SETTINGS.get("WAIT_SECONDS", 5))
    timeout_seconds = float(VALIDATION_SETTINGS.get("TIMEOUT_SECONDS", 300))
    assert attempts > 0 and wait_seconds >= 0 and timeout_seconds > 0, "Invalid case validation polling settings"
    started = time.monotonic()
    deadline = started + timeout_seconds
    last_error = None
    for attempt in range(1, attempts + 1):
        if attempt > 1 and time.monotonic() >= deadline:
            capture["elapsed_seconds"] = round(time.monotonic() - started, 3)
            raise AssertionError("Case update validation timed out after {} attempts ({}s): {}".format(
                capture["attempts"], capture["elapsed_seconds"], last_error)) from last_error
        capture["attempts"] = attempt
        try:
            case_id = fetch_routed_case_id(row, created_case_id, case_number, capture)
            record = fetch_case_detail_record(case_id, capture)
            errors = []
            if row["oru_order"] != "No ORU" and (report_capture.get("oru_submitted") or report_capture.get("job_id")):
                job_status = update_oru_job_status(row, report_capture)
                if job_status.upper() != "SUCCESS":
                    errors.append("ORU job is not complete yet: jobstatus={}".format(job_status))
            if needs_orm_dashboard_check(row) and "orm_matched_state" in orm_capture:
                state = orm_capture["orm_matched_state"]
                capture["orm_matched_state"] = state
                capture["expected_dashboard"] = "Unassigned" if state == 1 else "Ready to Assign"
                try:
                    assert_orm_dashboard_status(capture.get("routing_status"), state)
                    capture["dashboard_validation"] = "PASS"
                except AssertionError as error:
                    capture["dashboard_validation"] = str(error)
                    errors.append(str(error))
            for label, active, validate, api_capture in (
                ("ORM", row["hl7_order"] != "No ORM", validate_orm_case_details, orm_capture),
                ("ORU", row["oru_order"] != "No ORU", validate_oru_case_details, report_capture),
            ):
                if active:
                    try:
                        validate(record, api_capture.get("request_payload"))
                        capture[label] = "Successfully updated"
                    except AssertionError as error:
                        capture[label] = str(error)
                        errors.append("{}: {}".format(label, error))
            assert not errors, " | ".join(errors)
            capture["status"] = "Successfully updated"
            capture["elapsed_seconds"] = round(time.monotonic() - started, 3)
            capture.pop("error", None)
            logging.info("Case %s: Successfully updated; enabled ORM/ORU fields match sent payloads", case_id)
            return
        except (RoutingPayloadError, OruJobFailed) as error:
            capture["error"] = str(error)
            raise
        except (AssertionError, requests.RequestException, ValueError) as error:
            last_error = error
            capture["error"] = str(error)
            capture["elapsed_seconds"] = round(time.monotonic() - started, 3)
            status = getattr(getattr(error, "response", None), "status_code", None)
            if status is not None and status < 500 and status not in (404, 408, 429):
                raise
            remaining = deadline - time.monotonic()
            if attempt == attempts or remaining <= 0:
                raise AssertionError("Case update validation failed after {} attempts ({}s): {}".format(
                    attempt, capture["elapsed_seconds"], error)) from error
            logging.info("Waiting for case update (attempt %s/%s, %.1fs remaining): %s", attempt, attempts, remaining, error)
            time.sleep(min(wait_seconds, remaining, 60))

def configure_workflow_entrypoint(rows, entrypoint):
    """Validate the entrypoint; the configured row controls enabled integrations."""
    if entrypoint not in ("case", "orm", "oru"):
        raise ValueError("entrypoint must be 'case', 'orm', or 'oru'")
    return rows


def run_case_workflow(entrypoint="case"):
    """Create or reuse a case and run each integration enabled by its CSV column.

    Every entrypoint honors both configured integration columns.
    Existing reuses the case matched by CSV MRN/accession and skips all DICOM work.
    Before, After and Simultaneous retain the case-creation timing behavior.
    """
    global _REPORT_API_CALLS, _RUN_API_CALLS
    from orm_workflow import send_hl7_request, assert_hl7_order_updated, get_hl7_response_message, apply_orm_matched_state
    from oru_workflow import send_report_request, assert_report_post_updated

    run_timing = {
        "start": datetime.now().astimezone(),
        "start_perf": time.perf_counter(),
        "api_calls": [],
    }
    _RUN_API_CALLS = run_timing["api_calls"]
    rows = configure_workflow_entrypoint(load_hl7_input_sheet(), entrypoint)
    if any(not uses_existing_case(row) for row in rows):
        assert os.path.isdir(Sample_studies_path), "Sample studies missing: {}".format(Sample_studies_path)
        ensure_dir(Anonymized_studies_targetpath)
    # Retain every previous run, including failed runs. A random run ID also
    # prevents collisions between concurrent runs or identical clock readings.
    run_id = "{}_{}".format(datetime.now().strftime("%Y%m%d_%H%M%S_%f"), uuid.uuid4().hex)
    report_path = os.path.join(OUTPUT_RESULT_PATH, "history", "{}_execution_results_{}.xlsx".format(entrypoint, run_id))
    html_report_path = os.path.splitext(report_path)[0] + ".html"
    results = []
    _REPORT_API_CALLS = []
    orm_settings_capture = {}
    applied_orm_state = None
    if any(needs_orm_dashboard_check(row) for row in rows):
        try:
            applied_orm_state = apply_orm_matched_state(orm_settings_capture)
        except Exception as error:
            results.append({"S.No": 0, "Case Number": "Setup", "Execution Status": "FAIL",
                            "_stage_status": {'case': 'NOT RUN', 'orm': 'FAIL', 'oru': 'NOT RUN'},
                            "_stage_errors": {'orm': str(error)},
                            "Error Details": str(error), "_api_calls": list(_REPORT_API_CALLS)})
            _REPORT_API_CALLS = None
            run_timing["end"] = datetime.now().astimezone()
            run_timing["end_perf"] = time.perf_counter()
            write_results_excel(results, report_path, run_timing)
            write_results_html(results, html_report_path, run_timing)
            _RUN_API_CALLS = None
            raise AssertionError("ORM settings failed: {}. HTML report: {}".format(error, html_report_path)) from error
    shared_api_calls = list(_REPORT_API_CALLS)
    _REPORT_API_CALLS = None

    for index, row in enumerate(rows, start=1):
        _REPORT_API_CALLS = list(shared_api_calls) if needs_orm_dashboard_check(row) else []
        start_time = time.perf_counter()
        generated_folders = []
        case_number = ""
        orm_response = None
        orm_status = ""
        order_timing = {}
        report_response = None
        report_timing = {}
        create_response = None
        create_capture = {}
        orm_capture = {}
        if needs_orm_dashboard_check(row) and applied_orm_state is not None:
            orm_capture["orm_matched_state"] = applied_orm_state
        report_capture = {}
        validation_capture = {}
        success = False
        response_message = ""
        order_type = row["hl7_order"]
        oru_order = row["oru_order"]
        existing_case = uses_existing_case(row)
        stage_status = {
            'case': 'SKIPPED' if existing_case else 'NOT RUN',
            'orm': 'SKIPPED' if order_type == 'No ORM' else 'NOT RUN',
            'oru': 'SKIPPED' if oru_order == 'No ORU' else 'NOT RUN',
        }
        stage_errors = {}
        logging.info(
            "Starting row=%s MRN=%s ORM=%s ORU=%s",
            index, row["patient_mrn"], order_type, oru_order,
        )

        try:
            if existing_case:
                created_case_id, case_number, studies = resolve_existing_case(row, validation_capture)
            else:
                generated_folders = anonymize_primary_study(row)
                studies = read_studies_from_output_folders(generated_folders)

            def send_orm():
                nonlocal orm_response, orm_status, response_message
                try:
                    orm_response = send_hl7_request(row, studies, order_timing, orm_capture)
                    orm_status = orm_response.get("_http_status_code", "")
                    response_message = get_hl7_response_message(orm_response)
                    assert_hl7_order_updated(orm_response)
                    stage_status['orm'] = 'ACCEPTED'
                except Exception as error:
                    stage_status['orm'] = 'FAIL'
                    stage_errors['orm'] = str(error)
                    raise

            def send_oru():
                nonlocal report_response
                try:
                    report_response = send_report_request(row, report_timing, report_capture)
                    assert_report_post_updated(report_response)
                    stage_status['oru'] = 'ACCEPTED'
                except Exception as error:
                    stage_status['oru'] = 'FAIL'
                    stage_errors['oru'] = str(error)
                    raise

            def create_case_with_status():
                try:
                    result = create_case(studies, create_capture)
                    if is_same_study_already_assigned_response(result):
                        raise AssertionError('Case not created: {}'.format(get_create_case_response_message(result)))
                    extract_case_id_and_case_number(result)
                    stage_status['case'] = 'PASS'
                    return result
                except Exception as error:
                    stage_status['case'] = 'FAIL'
                    stage_errors['case'] = str(error)
                    raise

            integrations = [("ORM", order_type, send_orm), ("ORU", oru_order, send_oru)]

            def send_phase(phase):
                errors = []
                for name, timing, send in integrations:
                    if timing == phase:
                        try:
                            send()
                        except Exception as error:
                            errors.append("{}: {}".format(name, error))
                if errors:
                    raise RuntimeError(" | ".join(errors))

            if existing_case:
                send_phase("Existing")
            else:
                send_phase("Before")

                for study in studies:
                    uid = study["study_instance_uid"]
                    check_study_in_docpanel(uid)
                    uploaded = upload_study_to_dcm4chee(study)
                    if uploaded != study["image_count"]:
                        raise AssertionError("Uploaded {} of {} DICOM files".format(uploaded, study["image_count"]))
                    if POST_UPLOAD_STUDY_SETTLE_SECONDS > 0:
                        time.sleep(POST_UPLOAD_STUDY_SETTLE_SECONDS)
                    verify_study_in_dcm4chee(uid)
                    if DELETE_ANONYMIZED_FOLDER_AFTER_SUCCESS:
                        delete_output_folders([study["folder_path"]])

                simultaneous = [(name, send) for name, timing, send in integrations if timing == "Simultaneous"]
                if simultaneous:
                    with ThreadPoolExecutor(max_workers=1 + len(simultaneous)) as pool:
                        futures = {pool.submit(create_case_with_status): "CASE"}
                        for name, send in simultaneous:
                            futures[pool.submit(send)] = name
                        errors = []
                        for future in as_completed(futures):
                            try:
                                result = future.result()
                                if futures[future] == "CASE":
                                    create_response = result
                            except Exception as error:
                                errors.append("{}: {}".format(futures[future], error))
                    if errors:
                        raise RuntimeError(" | ".join(errors))
                else:
                    create_response = create_case_with_status()

                if is_same_study_already_assigned_response(create_response):
                    raise AssertionError("Case not created: {}".format(get_create_case_response_message(create_response)))
                created_case_id, case_number = extract_case_id_and_case_number(create_response)
                send_phase("After")
            verify_case_updates(row, created_case_id, case_number, orm_capture, report_capture, validation_capture)

            success = True
            response_message = "{} | Case {}: {}".format(response_message, "reused" if existing_case else "created", case_number)
            logging.info("Completed row=%s case_number=%s", index, case_number)

        except Exception as error:
            http_status, error_response = extract_http_details(error)
            if http_status and not orm_status and not report_capture.get("status_code"):
                orm_status = http_status
            response_message = (response_message + " | " if response_message else "") + "FAILED: " + str(error_response)
            logging.exception("Failed input row %s", row["excel_row_no"])

        finally:
            # Uploaded, verified studies are cleaned up immediately above, even
            # when a later integration fails. Unverified uploads remain for retry.
            workflow_elapsed = round(time.perf_counter() - start_time, 3)
            api_timings, total_api_elapsed = api_response_timing_summary(_REPORT_API_CALLS)
            # For successful 2xx ORM, use its status. For failures with no HTTP response,
            # leave status blank rather than inventing one.
            # Each endpoint retains its actual response even if a later step fails.
            # For example, the ORM acknowledgement is still recorded if case creation fails.
            results.append({
                "S.No": index,
                "_patient_mrn": row["patient_mrn"],
                "_api_calls": list(_REPORT_API_CALLS),
                "_stage_status": dict(stage_status),
                "_stage_errors": dict(stage_errors),
                "Case Number": str(case_number),
                "Case Mode": "Existing" if existing_case else "Create",
                "Order Type": order_type,
                "ORU Type": oru_order,
                "Routed Case ID": validation_capture.get("case_id", ""),
                "ORM Matched State": "Skipped (Existing case)" if existing_case else orm_capture.get("orm_matched_state", "Skipped (No ORM)"),
                "Expected Dashboard": validation_capture.get("expected_dashboard", ""),
                "Routing Status": validation_capture.get("routing_status", ""),
                "Dashboard Validation": "Skipped (Existing case)" if existing_case else validation_capture.get("dashboard_validation", "Not checked" if order_type != "No ORM" else "Skipped (No ORM)"),
                "ORM Settings Response": "Skipped (Existing case)" if existing_case else response_as_excel_text(orm_settings_capture.get("response")) if order_type != "No ORM" else "Skipped (No ORM)",
                "Case Update Validation": validation_capture.get("status", "Skipped (no ORM/ORU)" if order_type == "No ORM" and oru_order == "No ORU" else "Not checked (workflow failed earlier)"),
                "ORM Field Validation": validation_capture.get("ORM", "Not checked" if order_type != "No ORM" else "Skipped (No ORM)"),
                "ORU Display Name Validation": validation_capture.get("ORU", "Not checked" if oru_order != "No ORU" else "Skipped (No ORU)"),
                "Validation Details": response_as_excel_text(validation_capture),
                "Status Code": orm_capture.get("status_code", orm_status),
                "Execution Status": "PASS" if success else "FAIL",
                "Case create response": "Skipped (Existing case)" if existing_case else response_as_excel_text(create_capture.get("response")),
                "ORM Response": response_as_excel_text(orm_capture.get("response")) if order_type != "No ORM" else "Skipped (No ORM)",
                "ORU Response": response_as_excel_text(report_capture.get("response")) if oru_order != "No ORU" else "Skipped (No ORU)",
                "ORU Job ID": report_capture.get("job_id", ""),
                "ORU Job Status": report_capture.get("job_status", "Not called"),
                "ORU Job Status Response": response_as_excel_text(report_capture.get("job_details")),
                "ORU Job Check Error": report_capture.get("job_check_error", ""),
                "ORU Job Checked At": report_capture.get("job_checked_at", ""),
                "ORU Status Code": report_capture.get("status_code", ""),
                "Error Details": "" if success else truncate_text(response_message, 32000),
                "Order API Start Time": order_timing.get("start", ""),
                "Order API End Time": order_timing.get("end", ""),
                "Performance Time (seconds)": order_timing.get("seconds", ""),
                "ORU API Start Time": report_timing.get("start", ""),
                "ORU API End Time": report_timing.get("end", ""),
                "ORU Performance Time (seconds)": report_timing.get("seconds", ""),
                "API Response Timings": response_as_excel_text(api_timings),
                "Total API Response Time (seconds)": total_api_elapsed,
                "Total Workflow Time (seconds)": workflow_elapsed,
            })
            _REPORT_API_CALLS = None
            write_results_excel(results, report_path, run_timing)
            write_results_html(results, html_report_path, run_timing)
            logging.info("Progress %s/%s | Report: %s", index, len(rows), report_path)

    run_timing["end"] = datetime.now().astimezone()
    run_timing["end_perf"] = time.perf_counter()
    _RUN_API_CALLS = None
    write_results_excel(results, report_path, run_timing)
    write_results_html(results, html_report_path, run_timing)
    failures = sum(1 for item in results if item["Execution Status"] == "FAIL")
    write_stdout("HTML report: {} | Rows: {} | Failed: {}".format(html_report_path, len(results), failures))
    write_stdout("Excel report: {}".format(report_path))
    write_stdout("Tabbed report: {}".format(os.path.join(OUTPUT_RESULT_PATH, 'report.html')))
    return results, report_path


def assert_workflow_results(results, report_path):
    failed = [item for item in results if item["Execution Status"] == "FAIL"]
    assert not failed, "{} of {} cases failed. HTML report: {}".format(len(failed), len(results), os.path.splitext(report_path)[0] + ".html")


def run_case_create_entrypoint():
    """Check case creation plus every API enabled in the input sheet."""
    assert_workflow_results(*run_case_workflow())


if __name__ == "__main__":
    run_case_create_entrypoint()


# Offline pytest checks originally in test_case_update_validation.py.

"""Validation contracts use mocked API responses; never contact UAT."""
import copy
import json

import pytest
import requests

import case_create as case
import orm_workflow as orm
import oru_workflow as oru


NESTED_SNAPSHOT = {'case': {'case_id': 20263292, 'case_number': '2072259', 'hl_7_status': 'Order Pending'},
 'patient': {'patient_id': 'PID_TEST', 'patient_contactno': ''},
 'study': {'accession_number': 'ACN_TEST',
           'requested_procedure': 'PET CT (SKULL BASE TO MID THIGH)',
           'requested_procedure_code': '',
           'description': 'PET CT (SKULL BASE TO MID THIGH)',
           'modality_group': 'XRAY',
           'study_date': '2026-11-30'},
 'facility': {'state': ''},
 'clinical_context': {'clinical_notes': '',
                      'insurance': '',
                      'custom_fields': '{\n  "MRI_FIELD_STRENGTH": ""\n}',
                      'clinical_data': {'requested_procedure': 'PET CT (SKULL BASE TO MID THIGH)'}},
 'requesting_physician': [{'physician_name': 'DICOM Doctor',
                           'physician_contactno': '5550100',
                           'physician_email': '',
                           'source': 'dicom'}],
 'documents': {'tech_notes': [{'type': 'oru_push',
                               'name': '4110_ACN_TEST_000121.pdf',
                               'accession_number': 'ACN_TEST',
                               'patient_id': 'PID_TEST',
                               'file_name_prefix': 'SAMPLE',
                               'display_name': 'SAMPLE   XRAY PET CT (SKULL BASE TO MID THIGH) '
                                               'Nov-30-2026.pdf'}]}}

RECEIVED_ORDER_RECORD = {'case': {'case_id': 20263295, 'case_number': '2072262', 'hl_7_status': 'Order Received'},
 'study': {'requested_procedure': 'PET CT',
           'requested_procedure_code': '7007',
           'accession_number': 'ACN_TEST'},
 'patient': {'patient_contactno': '87877878734', 'patient_id': 'PID_TEST'},
 'facility': {'state': 'AL'},
 'requesting_physician': [{'physician_name': 'ISM!@#$%%^&*()-_ CMk$%^',
                           'physician_contactno': '7765432109',
                           'physician_email': 'cmk3@gmail.com',
                           'source': 'hl7'},
                          {'physician_name': 'JAMES^^32_-DEMO',
                           'physician_contactno': '9080808080',
                           'physician_email': 'cmk3@gmail.com',
                           'source': 'dicom'}],
 'clinical_context': {'clinical_notes': 'evaluation was initiated on 07-02-2026 following the '
                                        'onset of symptoms on 05-02-2026. The patient was referred '
                                        'from the Neurology department after emergency assessment '
                                        'and was admitted for further evaluation. This imaging '
                                        'study is being conducted as part of an urgent diagnostic '
                                        'workup with same-day reporting requested to guide further '
                                        'management.',
                      'insurance': '[{"PlanName":"test","PlanId":"100","PolicyNumber":null}]',
                      'custom_fields': '{\n'
                                       '  "CONTRAST_DOSAGE": "100ml",\n'
                                       '  "RADIATION_DOSAGE": "1.2",\n'
                                       '  "EQUIPMENT_USED": "1.5",\n'
                                       '  "MRI_FIELD_STRENGTH": "1.8",\n'
                                       '  "NuanceCustomFields": {\n'
                                       '    "Referring-Physician-contact": "CMk$%^, 7765432109, '
                                       'cmk3@gmail.com",\n'
                                       '    "DocPanel-Contact": "+18562427343, '
                                       'support@docpanel.com",\n'
                                       '    "Critical-Finding-contact": "John Doe ONE, '
                                       '+13765165693, johndoe@mailinator.com"\n'
                                       '  }\n'
                                       '}',
                      'clinical_data': {'requested_procedure': 'PET CT',
                                        'reason_for_study': 'G35 - Multiple sclerosis<br />G35.D - '
                                                            'Multiple sclerosis, unspecified&.',
                                        'insurance': [{'plan_name': 'test',
                                                       'plan_id': '100',
                                                       'policy_number': None}],
                                        'notes': 'evaluation was initiated on 07-02-2026 following '
                                                 'the onset of symptoms on 05-02-2026. The patient '
                                                 'was referred from the Neurology department after '
                                                 'emergency assessment and was admitted for '
                                                 'further evaluation. This imaging study is being '
                                                 'conducted as part of an urgent diagnostic workup '
                                                 'with same-day reporting requested to guide '
                                                 'further management.',
                                        'clinical_details': 'Dose Length Product (mGycm): 919.38; '
                                                            'Order History: worsening low back, '
                                                            'concern for spondylolysis; '
                                                            '<OBR.13.1><OBR.13.1.1>Previous Exam: '
                                                            'JXR - MR L spine 2/26/2025  '
                                                            '</OBR.13.1.1><OBR.13.1.2> '
                                                            'OAH</OBR.13.1.2></OBR.13.1>; Number '
                                                            'of Series: 11; Dose Reduction',
                                        'requested_procedure_code': '7007'}}}


@pytest.fixture(autouse=True)
def block_live_requests(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError("Unexpected live request")
    monkeypatch.setattr(requests.sessions.Session, "request", reject)


@pytest.fixture
def sent_order():
    return {
        "RequestProcedure": "PET CT", "ReasonForStudy": "Reason<br />study",
        "Notes": "Clinical note", "ClinicalDetails": "Different details",
        "InsurancePlanId": "100", "InsurancePlanType": "test",
        "CustomFields": {"CONTRAST_DOSAGE": "100ml", "RADIATION_DOSAGE": "1.2", "EQUIPMENT_USED": "1.5"},
        "ReferringDoctorGivenName": "Doctor Test", "RequestProcedureCode": "7007",
        "PerformedState": "AL", "PhoneNumber": "87877878734",
    }


@pytest.fixture
def detail_record():
    return {
        "case_id": 20263293, "requested_procedure": "PET CT", "reason_for_study": "Reason<br />study",
        "clinical_notes": "Clinical note", "insurance": [{"PlanId": 100, "PlanName": "test"}],
        "custom_fields": json.dumps({"CONTRAST_DOSAGE": "100ml", "RADIATION_DOSAGE": "1.2", "EQUIPMENT_USED": "1.5"}),
        "requesting_physician": "Doctor Test", "requested_procedure_code": "7007", "state": "AL",
        "patient_contactno": "87877878734", "other_attachments": [{"display_name": "SAMPLE"}],
    }


@pytest.fixture
def validation_settings(monkeypatch):
    settings = copy.deepcopy(case.VALIDATION_SETTINGS)
    settings.update(MAX_ATTEMPTS=2, WAIT_SECONDS=0)
    monkeypatch.setattr(case, "VALIDATION_SETTINGS", settings)
    return settings


def test_all_orm_fields_and_json_custom_fields_match(sent_order, detail_record, validation_settings):
    assert orm.validate_orm_case_details(detail_record, sent_order) == "Successfully updated"
    detail_record["insurance"] = json.dumps(detail_record["insurance"])
    assert orm.validate_orm_case_details(detail_record, sent_order) == "Successfully updated"


@pytest.mark.parametrize("field", ["requested_procedure", "reason_for_study", "clinical_notes", "insurance", "custom_fields", "requesting_physician", "requested_procedure_code", "state", "patient_contactno"])
@pytest.mark.parametrize("mode", ["missing", "mismatch"])
def test_orm_missing_or_wrong_fields_fail(field, mode, sent_order, detail_record, validation_settings):
    if mode == "missing":
        del detail_record[field]
    else:
        detail_record[field] = "WRONG"
    with pytest.raises(AssertionError, match=field):
        orm.validate_orm_case_details(detail_record, sent_order)


@pytest.mark.parametrize("key", ["CONTRAST_DOSAGE", "RADIATION_DOSAGE", "EQUIPMENT_USED"])
def test_each_custom_field_is_checked(key, sent_order, detail_record, validation_settings):
    custom = json.loads(detail_record["custom_fields"])
    custom[key] = "WRONG"
    detail_record["custom_fields"] = custom
    with pytest.raises(AssertionError, match=key):
        orm.validate_orm_case_details(detail_record, sent_order)


def test_clinical_notes_compare_sent_notes_only(sent_order, detail_record, validation_settings):
    assert sent_order["ClinicalDetails"] != sent_order["Notes"]
    assert orm.validate_orm_case_details(detail_record, sent_order) == "Successfully updated"
    detail_record["clinical_notes"] = sent_order["ClinicalDetails"]
    with pytest.raises(AssertionError, match="clinical_notes"):
        orm.validate_orm_case_details(detail_record, sent_order)


def test_oru_display_name_is_scoped_to_attachments(detail_record, validation_settings):
    payload = {"Reports": [{"FileDescription": "SAMPLE"}]}
    assert oru.validate_oru_case_details(detail_record, payload) == "Successfully updated"
    detail_record["unrelated"] = {"display_name": "SAMPLE"}
    detail_record["other_attachments"] = [{"display_name": "OTHER"}]
    with pytest.raises(AssertionError, match="display_name mismatch"):
        oru.validate_oru_case_details(detail_record, payload)


def test_oru_every_report_needs_matching_attachment(detail_record, validation_settings):
    with pytest.raises(AssertionError, match="ORU attachment pending"):
        oru.validate_oru_case_details(detail_record, {"Reports": [{"FileDescription": "SAMPLE"}, {"FileDescription": "SECOND"}]})


class JsonResponse:
    def __init__(self, body):
        self.body = body

    def json(self):
        return copy.deepcopy(self.body)


@pytest.fixture
def row():
    return {"patient_mrn": "PID_TEST", "patient_accession": "ACN_TEST", "hl7_order": "After", "oru_order": "After"}


@pytest.fixture
def routing_body():
    return {"content": [{"primary": {"case_id": 20263293, "case_number": 2072260, "patent_id": "PID_TEST", "assession_number": "ACN_TEST"}, "priors": [{"case_id": 999}]}], "response": {"error": 0}}


def test_routing_id_used_in_get_and_validation_retries_reads_only(monkeypatch, validation_settings, row, routing_body, detail_record, sent_order):
    calls = []
    stale = copy.deepcopy(detail_record)
    stale["requested_procedure"] = "not updated yet"
    replies = [routing_body, {"content": [stale]}, routing_body, {"content": [detail_record]}]

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return JsonResponse(replies.pop(0))

    monkeypatch.setattr(case, "api_request", request)
    capture = {}
    case.verify_case_updates(row, 123, 2072260, {"request_payload": sent_order}, {"request_payload": {"Reports": [{"FileDescription": "SAMPLE"}]}}, capture)
    assert capture["status"] == "Successfully updated"
    assert capture["attempts"] == 2
    assert capture["case_id"] == "20263293"
    assert [call[0] for call in calls] == ["POST", "GET", "POST", "GET"]
    assert calls[0][2]["json_payload"] == {"search_by": "mrn", "search_value": "PID_TEST"}
    assert "/case/20263293?" in calls[1][1]
    assert "user_id=4110&viewer_local_accelerator=undefined&prior=true" in calls[1][1]
    assert "error" not in capture


def test_persistent_mismatch_fails_with_expected_actual(monkeypatch, validation_settings, row, routing_body, detail_record, sent_order):
    detail_record["state"] = "TX"
    monkeypatch.setattr(case, "api_request", lambda method, *a, **kw: JsonResponse(routing_body if method == "POST" else {"content": [detail_record]}))
    capture = {}
    with pytest.raises(AssertionError, match="state: expected='AL', actual='TX'"):
        case.verify_case_updates(row, 123, 2072260, {"request_payload": sent_order}, {"request_payload": {"Reports": [{"FileDescription": "SAMPLE"}]}}, capture)
    assert capture["status"] == "FAIL"
    assert capture["attempts"] == 2


@pytest.mark.parametrize("mode", ["wrong_case", "prior_only", "business_error", "ambiguous"])
def test_routing_wrong_or_failed_case_rejected(monkeypatch, validation_settings, row, routing_body, mode):
    primary = routing_body["content"][0]["primary"]
    if mode == "wrong_case":
        primary["case_number"] = 999
    elif mode == "prior_only":
        del routing_body["content"][0]["primary"]
    elif mode == "business_error":
        routing_body["response"]["error"] = 1
    else:
        routing_body["content"].append(copy.deepcopy(routing_body["content"][0]))
    monkeypatch.setattr(case, "api_request", lambda *a, **kw: JsonResponse(routing_body))
    with pytest.raises(AssertionError):
        case.fetch_routed_case_id(row, 123, 2072260, {})


def test_get_wrong_case_rejected(monkeypatch, validation_settings):
    monkeypatch.setattr(case, "api_request", lambda *a, **kw: JsonResponse({"content": [{"case_id": 999}]}))
    with pytest.raises(AssertionError, match="does not contain routed case ID"):
        case.fetch_case_detail_record(20263293, {})


@pytest.mark.parametrize("disabled", ["ORM", "ORU", "both"])
def test_disabled_integrations_are_not_validated(monkeypatch, validation_settings, row, disabled):
    row["hl7_order"] = "No ORM" if disabled in ("ORM", "both") else "After"
    row["oru_order"] = "No ORU" if disabled in ("ORU", "both") else "After"
    calls = []
    monkeypatch.setattr(case, "fetch_routed_case_id", lambda *a: calls.append("routing") or "20263293")
    monkeypatch.setattr(case, "fetch_case_detail_record", lambda *a: {})
    monkeypatch.setattr(orm, "validate_orm_case_details", lambda *a: calls.append("ORM"))
    monkeypatch.setattr(oru, "validate_oru_case_details", lambda *a: calls.append("ORU"))
    case.verify_case_updates(row, 1, 2, {}, {}, {})
    assert ("ORM" in calls) == (disabled == "ORU")
    assert ("ORU" in calls) == (disabled == "ORM")
    assert ("routing" in calls) == (disabled != "both")


@pytest.fixture
def nested_snapshot(validation_settings):
    return {"data": copy.deepcopy(NESTED_SNAPSHOT)}


@pytest.fixture
def sent_report():
    return {"Reports": [{"PatientMrn": "PID_TEST", "AccessionNumber": "ACN_TEST", "ImageCenterId": "4110",
                         "DocumentUniqueId": "000121", "FileDescription": "SAMPLE", "ContentType": "PDFBASE64",
                         "StudyDateTime": "20241220114500"}]}


def test_user_snapshot_nested_get_is_unwrapped(monkeypatch, nested_snapshot):
    monkeypatch.setattr(case, "api_request", lambda *a, **kw: JsonResponse(nested_snapshot))
    result = case.fetch_case_detail_record(20263292, {})
    assert result["case"]["case_number"] == "2072259"
    assert result["patient"]["patient_id"] == "PID_TEST"
    with pytest.raises(AssertionError, match="does not match routed ID"):
        case.fetch_case_detail_record(999, {})


def test_user_snapshot_pending_orm_must_fail(nested_snapshot, sent_order):
    sent_order.update(ReferringDoctorPhoneNumber="5550199", ReferringDoctorEmail="orm@example.invalid")
    with pytest.raises(AssertionError) as error:
        orm.validate_orm_case_details(nested_snapshot["data"], sent_order)
    for field in ("requesting_physician", "reason_for_study", "clinical_notes", "CONTRAST_DOSAGE", "patient_contactno"):
        assert field in str(error.value)


def test_user_snapshot_oru_display_name_matches_generated_format(nested_snapshot, sent_report):
    # Display date is Nov-30-2026 from study metadata, not 2024 from the ORU payload.
    assert oru.validate_oru_case_details(nested_snapshot["data"], sent_report) == "Successfully updated"


def test_nested_oru_wrong_display_name_cannot_pass(nested_snapshot, sent_report):
    nested_snapshot["data"]["documents"]["tech_notes"][0]["display_name"] = "WRONG"
    with pytest.raises(AssertionError, match="mismatch"):
        oru.validate_oru_case_details(nested_snapshot["data"], sent_report)


@pytest.mark.parametrize("field", ["patient_id", "accession_number", "name", "file_name_prefix", "type"])
def test_oru_unrequested_blank_attachment_fields_are_ignored(field, nested_snapshot, sent_report):
    del nested_snapshot["data"]["documents"]["tech_notes"][0][field]
    assert oru.validate_oru_case_details(nested_snapshot["data"], sent_report) == "Successfully updated"


@pytest.fixture
def updated_nested_record(nested_snapshot, sent_order):
    sent_order.update(ReferringDoctorPhoneNumber="5550199", ReferringDoctorEmail="orm@example.invalid")
    data = nested_snapshot["data"]
    data["patient"]["patient_contactno"] = "87877878734"
    data["study"].update(requested_procedure="PET CT", requested_procedure_code="7007")
    data["facility"]["state"] = "AL"
    data["clinical_context"].update(
        clinical_notes="Clinical note", insurance=[{"PlanId": "100", "PlanName": "test"}],
        clinical_data={"reason_for_study": "Reason<br />study"},
        custom_fields=json.dumps({"CONTRAST_DOSAGE": "100ml", "RADIATION_DOSAGE": "1.2", "EQUIPMENT_USED": "1.5"}))
    data["requesting_physician"].append({"physician_name": "Doctor Test", "physician_contactno": "5550199", "physician_email": "orm@example.invalid", "source": "hl7"})
    return data


def test_nested_updated_orm_matches_all_fields(updated_nested_record, sent_order):
    assert orm.validate_orm_case_details(updated_nested_record, sent_order) == "Successfully updated"


@pytest.mark.parametrize("field", ["physician_name"])
def test_nested_physician_compares_requested_name(field, updated_nested_record, sent_order):
    updated_nested_record["requesting_physician"][1][field] = "WRONG"
    with pytest.raises(AssertionError, match="requesting_physician mismatch"):
        orm.validate_orm_case_details(updated_nested_record, sent_order)


def test_nested_full_validation_uses_route_id_and_row_identity(monkeypatch, updated_nested_record, sent_order, sent_report, routing_body, row):
    routing_body["content"][0]["primary"].update(case_id=20263292, case_number=2072259)
    monkeypatch.setattr(case, "api_request", lambda method, *a, **kw: JsonResponse(routing_body if method == "POST" else {"data": updated_nested_record}))
    capture = {}
    case.verify_case_updates(row, 123, 2072259, {"request_payload": sent_order}, {"request_payload": sent_report}, capture)
    assert capture["status"] == "Successfully updated"
    assert capture["ORM"] == "Successfully updated"
    assert capture["ORU"] == "Successfully updated"
    # Unrequested case/patient/accession metadata does not participate in field validation.
    del updated_nested_record["patient"]["patient_id"]
    del updated_nested_record["study"]["accession_number"]
    del updated_nested_record["case"]["case_number"]
    routing_body["content"][0]["primary"]["patent_id"] = None
    routing_body["content"][0]["primary"]["assession_number"] = None
    case.verify_case_updates(row, 123, 2072259, {"request_payload": sent_order}, {"request_payload": sent_report}, {})


@pytest.fixture
def received_order_record(validation_settings):
    return copy.deepcopy(RECEIVED_ORDER_RECORD)


@pytest.fixture
def captured_current_order(monkeypatch):
    class AcceptedResponse:
        status_code = 200
        from datetime import timedelta
        elapsed = timedelta(milliseconds=1)

        def json(self):
            return {"success": True}

    monkeypatch.setattr(orm, "api_request", lambda *a, **kw: AcceptedResponse())
    capture = {}
    orm.send_hl7_request(
        {"patient_mrn": "PID_TEST", "patient_name": "TEST", "patient_accession": "ACN_TEST",
         "hl7_order_condition": "name & number & email"},
        [{"is_primary": True, "study_date": "20261130", "modality": "OT", "study_instance_uid": "1.2.3"}],
        response_capture=capture)
    return capture["request_payload"]


def test_populated_user_sample_matches_captured_orm_payload(received_order_record, captured_current_order):
    assert orm.validate_orm_case_details(received_order_record, captured_current_order) == "Successfully updated"


@pytest.mark.parametrize("field", ["PlanId", "PlanName"])
def test_populated_insurance_still_rejects_wrong_values(field, received_order_record, captured_current_order):
    insurance = json.loads(received_order_record["clinical_context"]["insurance"])
    insurance[0][field] = "WRONG"
    received_order_record["clinical_context"]["insurance"] = json.dumps(insurance)
    with pytest.raises(AssertionError, match="insurance mismatch"):
        orm.validate_orm_case_details(received_order_record, captured_current_order)


def test_family_name_cannot_be_dropped(received_order_record, captured_current_order):
    received_order_record["requesting_physician"][0]["physician_name"] = captured_current_order["ReferringDoctorGivenName"]
    with pytest.raises(AssertionError, match="requesting_physician mismatch"):
        orm.validate_orm_case_details(received_order_record, captured_current_order)


@pytest.mark.parametrize("field", ["source", "physician_contactno", "physician_email"])
def test_unrequested_physician_fields_may_be_blank(field, received_order_record, captured_current_order):
    for physician in received_order_record["requesting_physician"]:
        physician.pop(field, None)
    assert orm.validate_orm_case_details(received_order_record, captured_current_order) == "Successfully updated"


def test_unsent_blank_policy_number_does_not_need_validation(received_order_record, captured_current_order):
    insurance = json.loads(received_order_record["clinical_context"]["insurance"])
    del insurance[0]["PolicyNumber"]
    received_order_record["clinical_context"]["insurance"] = json.dumps(insurance)
    assert orm.validate_orm_case_details(received_order_record, captured_current_order) == "Successfully updated"


def test_nonblank_sent_policy_number_is_checked(received_order_record, captured_current_order):
    captured_current_order["PolicyNumber"] = "SENT-POLICY"
    with pytest.raises(AssertionError, match="insurance mismatch"):
        orm.validate_orm_case_details(received_order_record, captured_current_order)


@pytest.mark.parametrize("mrn", ["PID_ROW_ONE", "PID_ROW_TWO"])
def test_routing_search_uses_each_input_rows_mrn(monkeypatch, validation_settings, row, routing_body, mrn):
    row["patient_mrn"] = mrn
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, kwargs["json_payload"]))
        return JsonResponse(routing_body)

    monkeypatch.setattr(case, "api_request", request)
    assert case.fetch_routed_case_id(row, 123, 2072260, {}) == "20263293"
    assert calls == [("POST", {"search_by": "mrn", "search_value": mrn})]


def test_mrn_search_selects_created_case_among_other_patient_cases(monkeypatch, validation_settings, row, routing_body):
    other = copy.deepcopy(routing_body["content"][0])
    other["primary"].update(case_id=999, case_number=111)
    routing_body["content"].insert(0, other)
    monkeypatch.setattr(case, "api_request", lambda *a, **kw: JsonResponse(routing_body))
    assert case.fetch_routed_case_id(row, 123, 2072260, {}) == "20263293"


def test_invalid_routing_payload_is_not_retried(monkeypatch, validation_settings, row):
    calls = []

    def request(method, url, **kwargs):
        calls.append(method)
        return JsonResponse({"content": [], "response": {"error": 1, "message": "Invalid Payload"}})

    monkeypatch.setattr(case, "api_request", request)
    monkeypatch.setattr(case.time, "sleep", lambda *a: pytest.fail("Invalid payload must not be retried"))
    capture = {}
    with pytest.raises(case.RoutingPayloadError, match="Invalid Payload"):
        case.verify_case_updates(row, 123, 2072260, {}, {}, capture)
    assert calls == ["POST"]
    assert capture["attempts"] == 1
    assert capture["status"] == "FAIL"
    assert "search_by=mrn" in capture["error"]
    assert capture["routing_request"] == {"search_by": "mrn", "search_value": row["patient_mrn"]}


def test_oru_delayed_beyond_six_reads_can_still_pass(monkeypatch, validation_settings, row, detail_record, sent_order):
    validation_settings.update(MAX_ATTEMPTS=60, WAIT_SECONDS=5, TIMEOUT_SECONDS=300)
    clock = [0.0]
    monkeypatch.setattr(case.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(case.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    reads = []
    monkeypatch.setattr(case, "fetch_routed_case_id", lambda *a: "20263293")

    def detail(*args):
        reads.append(clock[0])
        result = copy.deepcopy(detail_record)
        if len(reads) <= 6:
            result["other_attachments"] = []
        return result

    monkeypatch.setattr(case, "fetch_case_detail_record", detail)
    capture = {}
    case.verify_case_updates(row, 1, 2072260, {"request_payload": sent_order}, {"request_payload": {"Reports": [{"FileDescription": "SAMPLE"}]}}, capture)
    assert capture["status"] == "Successfully updated"
    assert capture["attempts"] == 7
    assert capture["elapsed_seconds"] == 30
    assert capture["ORM"] == "Successfully updated"
    assert capture["ORU"] == "Successfully updated"
    assert "error" not in capture


def test_missing_oru_stops_at_time_budget_without_false_pass(monkeypatch, validation_settings, row, detail_record, sent_order):
    validation_settings.update(MAX_ATTEMPTS=60, WAIT_SECONDS=5, TIMEOUT_SECONDS=12)
    clock = [0.0]
    monkeypatch.setattr(case.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(case.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(case, "fetch_routed_case_id", lambda *a: "20263293")
    detail_record["other_attachments"] = []
    reads = []
    monkeypatch.setattr(case, "fetch_case_detail_record", lambda *a: reads.append(clock[0]) or detail_record)
    capture = {}
    with pytest.raises(AssertionError, match="timed out.*ORU attachment pending"):
        case.verify_case_updates(row, 1, 2072260, {"request_payload": sent_order}, {"request_payload": {"Reports": [{"FileDescription": "SAMPLE"}]}}, capture)
    assert reads == [0, 5, 10]
    assert clock[0] == 12
    assert capture["status"] == "FAIL"
    assert capture["ORM"] == "Successfully updated"
    assert "ORU attachment pending" in capture["ORU"]


# Offline pytest checks originally in test_existing_workflow.py.

"""Existing mode must never anonymize, upload DICOM, or create a case."""
import csv
import copy
from pathlib import Path

import pytest
import requests

import case_create as case
import orm_workflow as orm
import oru_workflow as oru


@pytest.fixture(autouse=True)
def block_live_network(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError('Offline test attempted a live API')
    monkeypatch.setattr(requests.sessions.Session, 'request', reject)


@pytest.fixture
def primary():
    return {'case_id': 123, 'case_number': 456, 'patent_id': 'MRN-EXISTING',
            'assession_number': 'ACC-EXISTING', 'patent_name': 'Old patient name',
            'study_instance_id': '1.2.3', 'study_date': '2026-11-30',
            'modality': 'CT', 'patent_gender': 'Female', 'status': 'unassigned'}


@pytest.mark.parametrize('entrypoint', ['case', 'orm', 'oru'])
@pytest.mark.parametrize('orm_mode,oru_mode', [('Existing', 'Existing'), ('Existing', ''), ('', 'Existing'), ('Before', 'Existing'), ('After', 'Existing'), ('Simultaneous', 'Existing'), ('Existing', 'Before'), ('Existing', 'After'), ('Existing', 'Simultaneous')])
def test_existing_runs_only_enabled_integrations(tmp_path, monkeypatch, primary, entrypoint, orm_mode, oru_mode):
    sheet = tmp_path / 'orm_oru_workflow_input.csv'
    with sheet.open('w', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['Patient_MRN', 'Patient_Name', 'Patient_Accession', 'HL7_Order', 'oru_check'])
        writer.writerow(['MRN-EXISTING', 'CSV patient name', 'ACC-EXISTING', orm_mode, oru_mode])
    monkeypatch.setattr(case, 'INPUT_SHEET_PATH', str(sheet))
    monkeypatch.setattr(case, 'OUTPUT_RESULT_PATH', str(tmp_path))
    monkeypatch.setattr(case, 'Sample_studies_path', str(tmp_path / 'missing-sources'))
    monkeypatch.setattr(case, 'Anonymized_studies_targetpath', str(tmp_path / 'not-created'))
    calls = []
    def forbidden(*args, **kwargs):
        pytest.fail('Existing mode invoked new-case/DICOM logic')
    for name in ('anonymize_primary_study', 'read_studies_from_output_folders', 'check_study_in_docpanel',
                 'upload_study_to_dcm4chee', 'verify_study_in_dcm4chee', 'create_case', 'delete_output_folders'):
        monkeypatch.setattr(case, name, forbidden)
    def routing(row, capture):
        assert row['patient_mrn'] == 'MRN-EXISTING'
        calls.append('routing')
        return [primary]
    monkeypatch.setattr(case, 'fetch_routing_primaries', routing)
    def settings(capture):
        calls.append('settings')
        return 1
    monkeypatch.setattr(orm, 'apply_orm_matched_state', settings)
    def order(row, studies, timing, capture):
        assert row['patient_mrn'] == 'MRN-EXISTING'
        assert row['patient_accession'] == 'ACC-EXISTING'
        assert row['patient_name'] == 'CSV patient name'
        assert studies[0]['study_instance_uid'] == '1.2.3'
        assert studies[0]['study_date'] == '20261130'
        assert studies[0]['patient_sex'] == 'F'
        calls.append('ORM')
        return {'success': True, '_http_status_code': 200}
    def report(row, timing, capture):
        assert row['patient_name'] == 'CSV patient name'
        calls.append('ORU')
        return {'success': True, '_http_status_code': 200}
    monkeypatch.setattr(orm, 'send_hl7_request', order)
    monkeypatch.setattr(oru, 'send_report_request', report)
    def verify(row, case_id, number, order_capture, report_capture, capture):
        assert case_id == '123' and number == '456'
        assert ('ORM' in calls) == (orm_mode == 'Existing')
        assert ('ORU' in calls) == (oru_mode == 'Existing')
        assert 'orm_matched_state' not in order_capture
        calls.append('validation')
        capture['status'] = 'Successfully updated'
    monkeypatch.setattr(case, 'verify_case_updates', verify)
    runner = {'case': case.run_case_workflow, 'orm': orm.run_orm_workflow, 'oru': oru.run_oru_workflow}[entrypoint]
    results, path = runner()
    case.assert_workflow_results(results, path)
    assert calls.count('settings') == 0
    assert calls.count('routing') == 1
    assert calls[-1] == 'validation'
    assert results[0]['Case Mode'] == 'Existing'
    assert results[0]['Case Number'] == '456'
    assert results[0]['Case create response'] == 'Skipped (Existing case)'
    assert Path(path).with_suffix('.html').exists()
    assert not (tmp_path / 'not-created').exists()


@pytest.mark.parametrize('candidate_mode', ['missing', 'wrong_accession', 'ambiguous', 'wrong_mrn'])
def test_existing_lookup_requires_unique_mrn_and_accession(monkeypatch, primary, candidate_mode):
    candidates = [primary]
    if candidate_mode == 'missing':
        candidates = []
    elif candidate_mode == 'wrong_accession':
        primary['assession_number'] = 'OTHER'
    elif candidate_mode == 'wrong_mrn':
        primary['patent_id'] = 'OTHER'
    else:
        candidates.append(copy.deepcopy(primary))
    monkeypatch.setattr(case, 'fetch_routing_primaries', lambda *a: candidates)
    with pytest.raises(AssertionError, match='requires exactly one case'):
        case.resolve_existing_case({'patient_mrn': 'MRN-EXISTING', 'patient_accession': 'ACC-EXISTING', 'hl7_order': 'Existing'}, {})


def test_existing_oru_only_does_not_require_study_metadata(monkeypatch, primary):
    for key in ('study_instance_id', 'modality', 'study_date'):
        del primary[key]
    monkeypatch.setattr(case, 'fetch_routing_primaries', lambda *a: [primary])
    result = case.resolve_existing_case({'patient_mrn': 'MRN-EXISTING', 'patient_accession': 'ACC-EXISTING', 'hl7_order': 'No ORM'}, {})
    assert result == ('123', '456', [])


@pytest.mark.parametrize('orm_mode,oru_mode', [('Existing', 'After'), ('Before', 'Existing'), ('Existing', 'Simultaneous')])
def test_existing_ignores_other_column_timing(tmp_path, monkeypatch, orm_mode, oru_mode):
    sheet = tmp_path / 'orm_oru_workflow_input.csv'
    sheet.write_text('Patient_MRN,Patient_Name,Patient_Accession,HL7_Order,oru_check\nM,N,A,{},{}\n'.format(orm_mode, oru_mode))
    monkeypatch.setattr(case, 'INPUT_SHEET_PATH', str(sheet))
    row = case.load_hl7_input_sheet()[0]
    assert row['hl7_order'] == ('Existing' if orm_mode == 'Existing' else 'No ORM')
    assert row['oru_order'] == ('Existing' if oru_mode == 'Existing' else 'No ORU')


@pytest.mark.parametrize('value', ['existing', 'Existing', ' EXISTING '])
def test_existing_value_is_case_insensitive(value):
    assert case.normalize_hl7_order(value) == 'Existing'
    assert case.normalize_oru_check(value, 'No ORM') == 'Existing'


def test_mixed_csv_applies_setting_only_to_new_case_rows(tmp_path, monkeypatch):
    sheet = tmp_path / 'mixed.csv'
    sheet.write_text('Patient_MRN,Patient_Name,Patient_Accession,HL7_Order,oru_check\nNEW,Name,A,After,\nOLD,Name,B,Existing,\n')
    monkeypatch.setattr(case, 'INPUT_SHEET_PATH', str(sheet))
    monkeypatch.setattr(case, 'Sample_studies_path', str(tmp_path))
    monkeypatch.setattr(case, 'Anonymized_studies_targetpath', str(tmp_path / 'dicom'))
    monkeypatch.setattr(case, 'OUTPUT_RESULT_PATH', str(tmp_path))
    settings_calls = []
    monkeypatch.setattr(orm, 'apply_orm_matched_state', lambda capture: settings_calls.append('settings') or 1)
    monkeypatch.setattr(case, 'anonymize_primary_study', lambda row: [])
    monkeypatch.setattr(case, 'read_studies_from_output_folders', lambda folders: [])
    monkeypatch.setattr(case, 'create_case', lambda *a: {'caseId': 1, 'caseNumber': 2})
    monkeypatch.setattr(case, 'resolve_existing_case', lambda *a: ('123', '456', []))
    monkeypatch.setattr(orm, 'send_hl7_request', lambda *a: {'success': True, '_http_status_code': 200})
    verified = []
    def verify(row, case_id, number, orm_capture, report_capture, capture):
        verified.append(row['patient_mrn'])
        if row['patient_mrn'] == 'NEW':
            assert orm_capture['orm_matched_state'] == 1
        else:
            assert 'orm_matched_state' not in orm_capture
        capture['status'] = 'Successfully updated'
    monkeypatch.setattr(case, 'verify_case_updates', verify)
    results, path = case.run_case_workflow()
    case.assert_workflow_results(results, path)
    assert settings_calls == ['settings']
    assert verified == ['NEW', 'OLD']
    assert results[1]['ORM Matched State'] == 'Skipped (Existing case)'
    assert results[1]['Dashboard Validation'] == 'Skipped (Existing case)'
    assert results[1]['ORM Settings Response'] == 'Skipped (Existing case)'


# Offline pytest checks originally in test_logging_privacy.py.

"""Regression checks for both persistent log sinks, without live API calls."""
import io
import json
import logging

import pytest
import requests

import case_create as case
from case_create import PrivacyFormatter, api_metadata


SECRETS = ['PATIENT_PRIVATE_NAME', 'MRN_PRIVATE_123', 'ACCESSION_PRIVATE_456',
           'PRIVATE_TOKEN_ABC', 'PDF_PRIVATE_BASE64', 'PRIVATE_PATH_789']


def test_formatter_discards_messages_arguments_tracebacks_and_stack():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(PrivacyFormatter())
    logger = logging.Logger('privacy-test')
    logger.addHandler(handler)
    try:
        raise ValueError(' '.join(SECRETS))
    except ValueError:
        logger.exception('Patient %s', SECRETS, stack_info=True,
                         extra={'safe_event': SECRETS[0], 'method': SECRETS[1]})
    output = stream.getvalue()
    assert not any(secret in output for secret in SECRETS)
    data = json.loads(output)
    assert data['level'] == 'ERROR'
    assert data['event'] == 'workflow_event'
    assert 'Traceback' not in output
    assert 'method' not in data


@pytest.mark.parametrize('status', [200, 400])
def test_api_file_logs_contain_metadata_only(tmp_path, monkeypatch, status):
    main = tmp_path / 'main.log'
    api = tmp_path / 'api.jsonl'
    handler = logging.FileHandler(main, encoding='utf-8')
    handler.setFormatter(PrivacyFormatter())
    logger = logging.getLogger()
    logger.addHandler(handler)
    monkeypatch.setattr(case, 'API_RESPONSE_LOG_FILE', str(api))
    monkeypatch.setattr(case, '_REPORT_API_CALLS', None)
    payload = {'PatientName': SECRETS[0], 'MRN': SECRETS[1], 'Accession': SECRETS[2],
               'Content': SECRETS[4], 'unknown': {'unlabelled': SECRETS}}

    class Response:
        status_code = status
        text = json.dumps(payload)
        def raise_for_status(self):
            if status >= 400:
                raise requests.HTTPError(' '.join(SECRETS), response=self)

    def request(**kwargs):
        # Privacy changes must not modify the actual API request.
        assert kwargs['json'] == payload
        assert kwargs['headers']['Authorization'] == SECRETS[3]
        return Response()

    monkeypatch.setattr(requests, 'request', request)
    try:
        kwargs = dict(headers={'Authorization': SECRETS[3]}, json_payload=payload,
                      data=' '.join(SECRETS))
        url = 'https://example.invalid/' + SECRETS[5] + '?mrn=' + SECRETS[1]
        if status >= 400:
            with pytest.raises(requests.HTTPError):
                case.api_request('POST', url, **kwargs)
        else:
            assert case.api_request('POST', url, **kwargs).text == json.dumps(payload)
        # Arbitrary library/free-text messages also reach these handlers safely.
        logger.warning(' '.join(SECRETS))
        handler.flush()
        combined = main.read_text() + api.read_text()
        assert not any(secret in combined for secret in SECRETS)
        for line in api.read_text().splitlines():
            record = json.loads(line)
            assert set(record) == {'timestamp', 'method', 'status_code', 'elapsed_seconds'}
            assert record['method'] == 'POST' and record['status_code'] == status
        events = [json.loads(line)['event'] for line in main.read_text().splitlines()]
        assert ('api_failure' if status >= 400 else 'api_response') in events
    finally:
        logger.removeHandler(handler)
        handler.close()


def test_json_writer_rejects_unknown_fields_and_untyped_metadata(tmp_path, monkeypatch):
    path = tmp_path / 'api.jsonl'
    monkeypatch.setattr(case, 'API_RESPONSE_LOG_FILE', str(path))
    case.write_api_response_log({'timestamp': SECRETS[0], 'method': SECRETS[1],
                                 'status_code': SECRETS[2], 'elapsed_seconds': float('nan'),
                                 'headers': {'Authorization': SECRETS[3]},
                                 'response_text': SECRETS[4], 'error': SECRETS[5]})
    assert set(json.loads(path.read_text())) == {'timestamp'}
    assert not any(secret in path.read_text() for secret in SECRETS)
    assert set(api_metadata({'status_code': True, 'elapsed_seconds': True})) == {'timestamp'}


def test_progress_output_does_not_print_patient_identifiers(capsys):
    case.write_stdout(' '.join(SECRETS))
    captured = capsys.readouterr()
    assert not any(secret in captured.out + captured.err for secret in SECRETS)


# Offline pytest checks originally in test_output_cleanup.py.

"""Retain report history and clean up only verified study uploads."""
from datetime import datetime
from pathlib import Path

import pytest

import case_create as case


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    sheet = tmp_path / 'orm_oru_workflow_input.csv'
    sheet.write_text('Patient_MRN,Patient_Name,Patient_Accession,HL7_Order,oru_check\nM,N,A,,\n')
    monkeypatch.setattr(case, 'INPUT_SHEET_PATH', str(sheet))
    monkeypatch.setattr(case, 'OUTPUT_RESULT_PATH', str(tmp_path))
    monkeypatch.setattr(case, 'CASE_DETAILS_EXCEL', str(tmp_path / 'custom_summary.xlsx'))
    monkeypatch.setattr(case, 'Sample_studies_path', str(tmp_path))
    monkeypatch.setattr(case, 'Anonymized_studies_targetpath', str(tmp_path / 'anonymous'))
    monkeypatch.setattr(case, 'anonymize_primary_study', lambda row: [])
    monkeypatch.setattr(case, 'read_studies_from_output_folders', lambda folders: [])
    monkeypatch.setattr(case, 'create_case', lambda *a: {'caseId': 1, 'caseNumber': 2})
    return tmp_path


def test_run_preserves_all_existing_outputs_and_unrelated_files(workflow):
    names = [
        'case_execution_results_20261130_123000_123456.xlsx',
        'orm_execution_results_20261130_123000_123456.html',
        'oru_execution_results_20261130_123000.xlsx',
        'orm_execution_results_20261130_123000_123456.xlsx.tmp.xlsx',
        'orm_execution_results_20261130_123000_123456.html.tmp',
        'update_only_validation_20261130_123000.json',
        'custom_summary.xlsx', 'notes.txt', 'orm_oru_config.json',
    ]
    for name in names:
        (workflow / name).write_bytes(b'original contents')
    logs = workflow / 'logs'
    logs.mkdir()
    (logs / names[0]).write_bytes(b'original log')
    case.run_case_workflow()
    assert all((workflow / name).read_bytes() == b'original contents' for name in names)
    assert (logs / names[0]).read_bytes() == b'original log'


def test_each_run_retains_previous_reports_even_with_identical_clock(workflow, monkeypatch):
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(2026, 11, 30, 12, 30)
            return value if tz is None else value.replace(tzinfo=tz)
    monkeypatch.setattr(case, 'datetime', FrozenDatetime)
    first, first_path = case.run_case_workflow()
    original_excel = Path(first_path).read_bytes()
    original_html = Path(first_path).with_suffix('.html').read_bytes()
    second, second_path = case.run_case_workflow()
    assert first[0]['Execution Status'] == second[0]['Execution Status'] == 'PASS'
    assert first_path != second_path
    assert Path(first_path).read_bytes() == original_excel
    assert Path(first_path).with_suffix('.html').read_bytes() == original_html
    assert Path(second_path).exists()
    assert Path(second_path).with_suffix('.html').exists()


def test_setup_failure_retains_previous_reports(workflow, monkeypatch):
    _, path = case.run_case_workflow()
    original = Path(path).read_bytes()
    def fail():
        raise ValueError('Invalid input sheet')
    monkeypatch.setattr(case, 'load_hl7_input_sheet', fail)
    with pytest.raises(ValueError, match='Invalid input sheet'):
        case.run_case_workflow()
    assert Path(path).read_bytes() == original
    assert Path(path).with_suffix('.html').exists()


def test_run_does_not_follow_existing_report_symlinks(workflow):
    target = workflow / 'notes.txt'
    target.write_text('original notes')
    link = workflow / 'orm_execution_results_20261130_123000.html'
    link.symlink_to(target)
    case.run_case_workflow()
    assert link.is_symlink()
    assert target.read_text() == 'original notes'


@pytest.mark.parametrize('outcome', ['success', 'case_failure', 'upload_failure',
                                     'partial_upload', 'verify_failure', 'disabled'])
def test_study_cleanup_happens_after_verified_upload(workflow, monkeypatch, outcome):
    import requests

    def block_network(*args, **kwargs):
        raise AssertionError('Offline test must not call live APIs')

    monkeypatch.setattr(requests.sessions.Session, 'request', block_network)
    source = workflow / 'samples'
    source.mkdir()
    original = source / 'original.dcm'
    original.write_bytes(b'original study')
    folder = workflow / 'anonymous' / 'Primary-test'
    folder.mkdir(parents=True)
    dicom = folder / 'image.dcm'
    dicom.write_bytes(b'anonymized study')
    unrelated = folder.parent / 'keep.txt'
    unrelated.write_text('keep')
    study = {'study_instance_uid': '1.2.3', 'image_count': 1,
             'folder_path': str(folder), 'dicom_files': [str(dicom)]}
    monkeypatch.setattr(case, 'Sample_studies_path', str(source))
    monkeypatch.setattr(case, 'DELETE_ANONYMIZED_FOLDER_AFTER_SUCCESS', outcome != 'disabled')
    monkeypatch.setattr(case, 'POST_UPLOAD_STUDY_SETTLE_SECONDS', 0)
    monkeypatch.setattr(case, 'anonymize_primary_study', lambda row: [str(folder)])
    monkeypatch.setattr(case, 'read_studies_from_output_folders', lambda folders: [study])
    monkeypatch.setattr(case, 'check_study_in_docpanel', lambda uid: None)

    def upload(study):
        assert dicom.exists()
        if outcome == 'upload_failure':
            raise RuntimeError('Upload failed')
        return 0 if outcome == 'partial_upload' else 1

    def verify(uid):
        assert dicom.exists()
        if outcome == 'verify_failure':
            raise RuntimeError('Verification failed')

    def create(*args):
        assert folder.exists() == (outcome == 'disabled')
        if outcome == 'case_failure':
            raise RuntimeError('Case creation failed after upload')
        return {'caseId': 1, 'caseNumber': 2}

    monkeypatch.setattr(case, 'upload_study_to_dcm4chee', upload)
    monkeypatch.setattr(case, 'verify_study_in_dcm4chee', verify)
    monkeypatch.setattr(case, 'create_case', create)
    results, _ = case.run_case_workflow()
    assert results[0]['Execution Status'] == (
        'PASS' if outcome in ('success', 'disabled') else 'FAIL')
    assert folder.exists() == (outcome in (
        'upload_failure', 'partial_upload', 'verify_failure', 'disabled'))
    assert original.read_bytes() == b'original study'
    assert unrelated.read_text() == 'keep'


# Offline pytest checks originally in test_workflow_report.py.

import json
from html.parser import HTMLParser

import pytest
import requests

import case_create as case
from case_create import report_value, write_results_html


class ParsedReport(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def test_html_report_contains_evidence_and_escapes_untrusted_text(tmp_path):
    attack = '<script>alert("payload")</script>'
    row = {'Case Number': '42', '_patient_mrn': 'TEST-MRN', 'Execution Status': 'FAIL',
           'Error Details': attack, 'Order Type': 'After', 'ORU Type': 'No ORU',
           '_api_calls': [{'method': 'POST', 'url': 'https://example.invalid/order', 'status_code': 400,
                           'elapsed_seconds': 1.25, 'headers': {'Authorization': 'PRIVATE-TOKEN'},
                           'json_payload': {'Notes': attack}, 'response_text': json.dumps({'message': attack})}]}
    path = tmp_path / 'report.html'
    write_results_html([row], path)
    html = path.read_text()
    assert attack not in html
    assert '&lt;script&gt;' in html
    assert 'PRIVATE-TOKEN' not in html
    assert 'HTTP 400' in html and 'TEST-MRN' in html and '1.25s' in html
    parser = ParsedReport()
    parser.feed(html)
    assert len([tag for tag, attrs in parser.tags if tag == 'script']) == 1
    assert not any(tag == 'script' and 'src' in attrs for tag, attrs in parser.tags)
    assert any(tag == 'details' and attrs.get('class') == 'operation post' for tag, attrs in parser.tags)
    assert not path.with_suffix('.html.tmp').exists()


def test_report_omits_pdf_payload_and_redacts_signed_urls():
    value = report_value({'Reports': [{'ContentType': 'PDFBASE64', 'Content': 'A' * 1000}],
                          'url': 'https://example.invalid/file?X-Amz-Signature=secret-signature&part=2'})
    assert '1000 characters' in value['Reports'][0]['Content']
    assert 'secret-signature' not in value['url']
    assert 'part=2' in value['url']


@pytest.mark.parametrize('http_status', [200, 500])
def test_api_capture_records_http_call_once_even_on_error(monkeypatch, http_status):
    class Response:
        status_code = http_status
        text = '{"message":"test"}'
        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError('Server failed', response=self)
    capture = []
    monkeypatch.setattr(case, '_REPORT_API_CALLS', capture)
    monkeypatch.setattr(case, 'write_api_response_log', lambda *a: None)
    monkeypatch.setattr(requests, 'request', lambda **kw: Response())
    if http_status == 500:
        with pytest.raises(requests.HTTPError):
            case.api_request('POST', case.ROUTING_URL, headers={'Authorization': 'secret'}, json_payload={'search_by': 'mrn'})
    else:
        case.api_request('POST', case.ROUTING_URL, headers={'Authorization': 'secret'}, json_payload={'search_by': 'mrn'})
    assert len(capture) == 1
    assert capture[0]['status_code'] == http_status
    assert capture[0]['response_text'] == {'message': 'test'}
    assert capture[0]['headers']['Authorization'] == '[REDACTED]'


def test_report_refresh_replaces_previous_results(tmp_path):
    path = tmp_path / 'report.html'
    write_results_html([{'Case Number': 'FIRST', 'Execution Status': 'FAIL'}], path)
    write_results_html([{'Case Number': 'SECOND', 'Execution Status': 'PASS'}], path)
    html = path.read_text()
    assert 'FIRST' not in html and 'Case SECOND' in html


# Offline pytest checks originally in test_workflow_routing.py.

"""Offline regression checks; no DICOM uploads or live API requests."""
import csv
import threading
from datetime import timedelta

import pytest
import requests

import case_create as case
import orm_workflow as orm
import oru_workflow as oru


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError("Offline tests must not call a live API")
    monkeypatch.setattr(requests.sessions.Session, "request", reject)


@pytest.mark.parametrize("value", [None, "", " ", "null", "NULL", "None", float("nan"), "empty"])
def test_blank_columns_skip_their_own_integration(value):
    assert case.normalize_hl7_order(value) == "No ORM"
    assert case.normalize_oru_check(value, "Before") == "No ORU"


def test_explicit_same_as_hl7():
    assert case.normalize_oru_check("same as hl7", "After") == "After"
    assert case.normalize_oru_check("same as hl7", "No ORM") == "No ORU"


@pytest.mark.parametrize("entrypoint", ["case", "orm", "oru"])
@pytest.mark.parametrize("orm_timing", ["", "Before", "After", "Simultaneous"])
@pytest.mark.parametrize("oru_timing", ["null", "Before", "After", "Simultaneous"])
def test_csv_routing_and_timing(tmp_path, monkeypatch, entrypoint, orm_timing, oru_timing):
    input_path = tmp_path / "orm_oru_workflow_input.csv"
    with input_path.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["Patient_MRN", "Patient_Name", "Patient_Accession", "HL7_Order", "oru_check"])
        writer.writerow(["test-mrn", "test-name", "test-accession", orm_timing, oru_timing])
    monkeypatch.setattr(case, "INPUT_SHEET_PATH", str(input_path))
    monkeypatch.setattr(case, "Sample_studies_path", str(tmp_path))
    monkeypatch.setattr(case, "Anonymized_studies_targetpath", str(tmp_path / "dicom"))
    monkeypatch.setattr(case, "OUTPUT_RESULT_PATH", str(tmp_path))
    monkeypatch.setattr(case, "POST_UPLOAD_STUDY_SETTLE_SECONDS", 0)
    monkeypatch.setattr(case, "DELETE_ANONYMIZED_FOLDER_AFTER_SUCCESS", False)
    events = []
    study = {"study_instance_uid": "1.2.3", "image_count": 1}
    monkeypatch.setattr(case, "anonymize_primary_study", lambda row: ["generated"])
    monkeypatch.setattr(case, "read_studies_from_output_folders", lambda folders: [study])
    monkeypatch.setattr(case, "check_study_in_docpanel", lambda uid: None)
    monkeypatch.setattr(case, "upload_study_to_dcm4chee", lambda study: events.append("upload") or 1)
    monkeypatch.setattr(case, "verify_study_in_dcm4chee", lambda uid: None)
    simultaneous_count = 1 + (orm_timing == "Simultaneous") + (oru_timing == "Simultaneous")
    barrier = threading.Barrier(simultaneous_count)

    def record(name, timing):
        events.append(name)
        if timing == "Simultaneous" or (name == "case" and simultaneous_count > 1):
            barrier.wait(timeout=5)

    def create(studies, capture):
        record("case", "")
        response = {"caseId": 1, "caseNumber": "TEST-1"}
        capture.update(status_code=200, response=response)
        return response

    def send_order(row, studies, timing, capture):
        record("orm", orm_timing)
        response = {"success": True, "_http_status_code": 200}
        capture.update(status_code=200, response=response)
        return response

    def send_report(row, timing, capture):
        record("oru", oru_timing)
        response = {"success": True, "_http_status_code": 200}
        capture.update(status_code=200, response=response, job_status="UNVERIFIED")
        return response

    def apply_settings(capture):
        events.append("orm_settings")
        capture["response"] = {"response": {"error": 0}}
        return 0
    monkeypatch.setattr(orm, "apply_orm_matched_state", apply_settings)

    def verify(row, created_case_id, case_number, orm_capture, report_capture, capture):
        assert events.count("case") == 1
        assert created_case_id == 1 and case_number == "TEST-1"
        if row["hl7_order"] != "No ORM" or row["oru_order"] != "No ORU":
            events.append("validation")
            capture["status"] = "Successfully updated"
    monkeypatch.setattr(case, "verify_case_updates", verify)
    monkeypatch.setattr(case, "create_case", create)
    monkeypatch.setattr(orm, "send_hl7_request", send_order)
    monkeypatch.setattr(oru, "send_report_request", send_report)
    results, report = {"case": case.run_case_workflow, "orm": orm.run_orm_workflow, "oru": oru.run_oru_workflow}[entrypoint]()
    case.assert_workflow_results(results, report)
    from pathlib import Path
    html_report = Path(report).with_suffix(".html")
    assert html_report.is_file()
    assert "Workflow API Report" in html_report.read_text()
    assert events.count("case") == 1
    assert events.count("orm_settings") == (orm_timing != "")
    if orm_timing:
        assert events.index("orm_settings") < events.index("orm")
        assert events.index("orm_settings") < events.index("case")
    for name, timing in [("orm", orm_timing), ("oru", oru_timing)]:
        if timing in ("", "null"):
            assert name not in events
            assert results[0]["ORM Response" if name == "orm" else "ORU Response"].startswith("Skipped")
        else:
            assert events.count(name) == 1
            if timing == "Before":
                assert events.index(name) < events.index("upload") < events.index("case")
            elif timing == "After":
                assert events.index("case") < events.index(name)
            else:
                assert events.index("upload") < events.index(name)
    from openpyxl import load_workbook
    workbook = load_workbook(report)
    assert workbook.active.max_row == 2
    workbook.close()


class ApiResponse:
    status_code = 200
    elapsed = timedelta(milliseconds=1)

    def json(self):
        return {"success": True, "jobId": "test-job"}


def test_extracted_api_functions_build_patient_payloads(monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        calls.append(kwargs["json_payload"])
        return ApiResponse()

    monkeypatch.setattr(orm, "api_request", request)
    monkeypatch.setattr(oru, "api_request", request)
    monkeypatch.setattr(orm, "HL7_REQUEST_URL", "https://example.invalid/orm")
    monkeypatch.setattr(oru, "REPORT_REQUEST_URL", "https://example.invalid/oru")
    monkeypatch.setattr(oru, "report_config", {"REPORT_PAYLOAD": {"Reports": [{"ContentType": "TEXT", "Content": "test report"}]}})
    row = {"patient_mrn": "test-mrn", "patient_name": "test-name", "patient_accession": "test-accession"}
    studies = [{"is_primary": True, "study_date": "20261130", "modality": "CT", "study_instance_uid": "1.2.3"}]
    orm_capture, oru_capture = {}, {}
    orm.assert_hl7_order_updated(orm.send_hl7_request(row, studies, response_capture=orm_capture))
    oru.assert_report_post_updated(oru.send_report_request(row, response_capture=oru_capture))
    assert orm_capture["request_payload"] == calls[0]
    assert oru_capture["request_payload"] == calls[1]
    assert orm_capture["request_payload"] is not calls[0]
    assert oru_capture["request_payload"] is not calls[1]
    assert calls[0]["PatientMrn"] == "test-mrn"
    assert "test-accession" in calls[0]["ORMMessage"]
    assert calls[1]["Reports"][0]["PatientName"] == "test-name"
    assert calls[1]["Reports"][0]["PatientMrn"] == "test-mrn"
    assert calls[1]["Reports"][0]["AccessionNumber"] == "test-accession"
    assert "PatientMrn" not in oru.report_config["REPORT_PAYLOAD"]["Reports"][0]
