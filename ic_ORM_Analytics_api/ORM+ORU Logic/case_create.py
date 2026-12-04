"""Case creation APIs, shared DICOM helpers, and CSV-driven workflow orchestration."""
import sys

# Keep one shared module when launched with `python case_create.py`.
if __name__ == "__main__":
    sys.modules.setdefault("case_create", sys.modules[__name__])

import os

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


def write_results_html(results, destination):
    """Write atomically after every row; report renders offline without dependencies."""
    passed = sum(row.get('Execution Status') == 'PASS' for row in results)
    failed = sum(row.get('Execution Status') == 'FAIL' for row in results)
    cards = []
    checks = ('Case Mode', 'Case Update Validation', 'ORM Field Validation', 'ORU Display Name Validation',
              'ORM Matched State', 'Expected Dashboard', 'Routing Status', 'Dashboard Validation', 'ORU Job ID', 'ORU Job Status', 'ORU Job Checked At', 'ORU Job Check Error')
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
<h2>Case {case}</h2><p>{mrn} · ORM: {orm} · ORU: {oru}</p></div><span class="duration">{elapsed}s total</span></header>
{error}<details class="checks" open><summary>Validation results</summary><table>{assertions}</table>{evidence}</details>
<h3>API requests <span class="muted">({count})</span></h3>{apis}</article>'''.format(
            status=_text(status), case=_text(label), mrn=_text(mrn), orm=_text(row.get('Order Type', '')),
            oru=_text(row.get('ORU Type', '')), elapsed=_text(row.get('Total Workflow Time (seconds)', '—')),
            error=error, assertions=assertions, evidence=evidence, count=len(apis), apis=api_html))
    template = '''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DocPanel Workflow API Report</title><style>
:root{font-family:system-ui,-apple-system,Segoe UI,sans-serif;color:#24313d;background:#f4f6f8}*{box-sizing:border-box}body{margin:0}
.top{background:#162c3b;color:white;padding:28px max(24px,calc((100vw - 1200px)/2))}.top small{color:#8bddb1;font-weight:700;letter-spacing:2px}h1{margin:8px 0;font-size:30px}.top p{color:#c5d2dd;margin:8px 0}
main{max-width:1248px;margin:auto;padding:24px}.stats{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:20px}.stat{background:white;border:1px solid #dce4e9;border-radius:8px;padding:14px 24px;min-width:140px}.stat b{font-size:28px;display:block}.toolbar{display:flex;gap:12px;flex-wrap:wrap;margin:18px 0}input,select,button{font:inherit;padding:10px 14px;background:white;border:1px solid #bdcad3;border-radius:6px}input{flex:1;min-width:180px}button{cursor:pointer}.case{background:white;border:1px solid #dce4e9;border-radius:10px;margin:18px 0;padding:22px}.case>header{display:flex;justify-content:space-between;gap:16px}.case h2{display:inline;font-size:20px;margin-left:10px}.case header p{color:#647587}h3{font-size:16px;margin:22px 0 12px}h4{font-size:13px;margin:10px 0}.duration,.muted{color:#657789;font-size:13px}.badge{font-size:12px;font-weight:800;padding:5px 9px;border-radius:5px;background:#e7ebef}.PASS{background:#d9f5e7;color:#087643}.FAIL{background:#ffdfdf;color:#a22121}.error{background:#fff2f2;color:#9f2424;padding:14px;border-radius:6px;margin:12px 0}
summary{cursor:pointer}details.checks{margin-top:16px}table{border-collapse:collapse;width:100%;margin:10px 0}th,td{text-align:left;border-bottom:1px solid #e7ecf0;padding:8px;font-size:13px;vertical-align:top}th{width:32%;font-weight:600}.operation{border:1px solid #49a77b;background:#edf8f2;border-radius:5px;margin:10px 0}.operation.get{border-color:#61a0d8;background:#edf5fd}.operation>summary{display:flex;align-items:center;gap:12px;padding:12px;flex-wrap:wrap}.verb{background:#27865c;color:white;border-radius:4px;font-size:12px;font-weight:800;min-width:64px;text-align:center;padding:7px}.get .verb{background:#367eb9}.endpoint{flex:1;font:13px ui-monospace,monospace;overflow-wrap:anywhere;min-width:180px}.http{font-size:12px;font-weight:700}.operation-body{padding:0 16px 16px}.json-grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}.json-grid>section{min-width:0}pre{background:#132630;color:#d9e9ed;padding:14px;border-radius:5px;font:12px/1.6 ui-monospace,monospace;white-space:pre-wrap;overflow-wrap:anywhere;max-height:420px;overflow:auto}.error pre{background:transparent;color:inherit;padding:0;max-height:220px}footer{color:#6c7d89;font-size:12px;padding:20px 0}[hidden]{display:none!important}@media(max-width:720px){.json-grid{grid-template-columns:1fr}.case{padding:14px}.case>header{flex-direction:column}.stat{min-width:100px;padding:10px 16px}}@media print{.toolbar{display:none}pre{max-height:none}.case{break-inside:avoid}}
</style></head><body><div class="top"><small>DOCPANEL · API EXECUTION</small><h1>Workflow API Report</h1><p>Case creation, ORM, ORU and persisted-field validation</p><p>Generated @@TIME@@</p></div><main>
<div class="stats"><div class="stat">Cases<b>@@TOTAL@@</b></div><div class="stat">Passed<b>@@PASS@@</b></div><div class="stat">Failed<b>@@FAIL@@</b></div></div>
<div class="toolbar"><input id="search" type="search" placeholder="Search case number, MRN, endpoint or response" aria-label="Search cases"><select id="filter" aria-label="Filter result"><option value="all">All results</option><option>PASS</option><option>FAIL</option></select><button id="expand">Expand APIs</button><button id="collapse">Collapse APIs</button></div>
<p id="visible" class="muted"></p>@@CARDS@@<footer>Workflow PASS requires enabled validation checks to match. HTTP acceptance and ORU job status are reported separately. Shared center-setting calls appear as evidence in each applicable case. PDF Base64 content is omitted from this view.</footer></main>
<script>
const cases = [...document.querySelectorAll('.case')];
function filter(){const q=document.getElementById('search').value.toLowerCase();const status=document.getElementById('filter').value;let count=0;cases.forEach(c=>{c.hidden=!(c.textContent.toLowerCase().includes(q)&&(status==='all'||c.dataset.status===status));if(!c.hidden)count++});document.getElementById('visible').textContent=`Showing ${count} of ${cases.length} cases`}
document.getElementById('search').addEventListener('input',filter);document.getElementById('filter').addEventListener('change',filter);
document.getElementById('expand').onclick=()=>document.querySelectorAll('.case:not([hidden]) details.operation').forEach(d=>d.open=true);
document.getElementById('collapse').onclick=()=>document.querySelectorAll('details.operation').forEach(d=>d.open=false);filter();
</script></body></html>'''
    html = template.replace('@@TIME@@', _text(datetime.now().astimezone().isoformat(timespec='seconds'))).replace('@@TOTAL@@', str(len(results))).replace('@@PASS@@', str(passed)).replace('@@FAIL@@', str(failed)).replace('@@CARDS@@', ''.join(cards))
    os.makedirs(os.path.dirname(os.path.abspath(destination)), exist_ok=True)
    temporary = str(destination) + '.tmp'
    with open(temporary, 'w', encoding='utf-8') as stream:
        stream.write(html)
    os.replace(temporary, destination)


_REPORT_API_CALLS = None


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

Sample_studies_path = paths_config.get("Sample_studies_path", "")
Anonymized_studies_targetpath = paths_config.get("Anonymized_studies_targetpath", "")
INPUT_SHEET_PATH = paths_config.get("HL7_INPUT_SHEET_PATH", paths_config.get("INPUT_SHEET_PATH", ""))

OUTPUT_RESULT_PATH = paths_config.get(
    "OUTPUT_RESULT_PATH",
    "/home/docpanel/Automation/python_code/tests/ORM_logic/output result"
)
ensure_dir(OUTPUT_RESULT_PATH)

ic_id = api_config.get("ic_id", "")

AVAILABLE_MODALITIES = dicom_config.get("AVAILABLE_MODALITIES", [])
MAX_UPLOAD_WORKERS = int(dicom_config.get("MAX_UPLOAD_WORKERS", 5))
DEFAULT_MODALITY = dicom_config.get("DEFAULT_MODALITY", "RANDOM")

CASE_DETAILS_EXCEL = os.path.join(
    OUTPUT_RESULT_PATH,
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
assert INPUT_SHEET_PATH, "INPUT_SHEET_PATH or HL7_INPUT_SHEET_PATH missing in orm_oru_config.json under paths."
assert ic_id, "ic_id missing in orm_oru_config.json under api."
assert AVAILABLE_MODALITIES, "AVAILABLE_MODALITIES missing or empty in orm_oru_config.json under dicom."


# ============================================================
# LOG FILES
# ============================================================

LOG_DIR = os.path.join(OUTPUT_RESULT_PATH, "logs")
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
        if _REPORT_API_CALLS is not None and not url.startswith(DCM4CHEE_BASE_URL):
            record = request_log.copy()
            record.update(status_code=response.status_code if response is not None else None,
                          response_text=response.text if response is not None else None,
                          elapsed_seconds=round(time.time() - start_time, 3))
            if report_error:
                record["error"] = report_error
            _REPORT_API_CALLS.append(report_value(record))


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
    """Load ORM and ORU timing conditions from the input sheet."""
    assert os.path.isfile(INPUT_SHEET_PATH), "Input sheet not found: {}".format(INPUT_SHEET_PATH)
    if INPUT_SHEET_PATH.lower().endswith(".csv"):
        df = pd.read_csv(INPUT_SHEET_PATH, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    elif INPUT_SHEET_PATH.lower().endswith((".xlsx", ".xls")):
        df = pd.read_excel(INPUT_SHEET_PATH, dtype=str, keep_default_na=False)
    else:
        raise AssertionError("Input sheet must be CSV/XLSX/XLS")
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
            raise ValueError("Required patient data missing in CSV row {}".format(row_no))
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
        "PatientBirthDate": "20000101",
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
    "ORU Performance Time (seconds)", "Total Workflow Time (seconds)",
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


def write_results_excel(results, destination):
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
    widths = [10, 20, 18, 16, 18, 85, 85, 85, 24, 16, 65, 34, 34, 28, 34, 34, 28, 30, 65, 18]
    for idx, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(idx)].width = width
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=(cell.column in (6, 7, 8, 11)))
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

def run_case_workflow(entrypoint="case"):
    """Create or reuse a case and run each integration enabled by its CSV column.

    Existing reuses the case matched by CSV MRN/accession and skips all DICOM work.
    Before, After and Simultaneous retain the case-creation timing behavior.
    """
    global _REPORT_API_CALLS
    from orm_workflow import send_hl7_request, assert_hl7_order_updated, get_hl7_response_message, apply_orm_matched_state
    from oru_workflow import send_report_request, assert_report_post_updated

    rows = load_hl7_input_sheet()
    if any(not uses_existing_case(row) for row in rows):
        assert os.path.isdir(Sample_studies_path), "Sample studies missing: {}".format(Sample_studies_path)
        ensure_dir(Anonymized_studies_targetpath)
    # Retain every previous run, including failed runs. A random run ID also
    # prevents collisions between concurrent runs or identical clock readings.
    run_id = "{}_{}".format(datetime.now().strftime("%Y%m%d_%H%M%S_%f"), uuid.uuid4().hex)
    report_path = os.path.join(OUTPUT_RESULT_PATH, "{}_execution_results_{}.xlsx".format(entrypoint, run_id))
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
                            "Error Details": str(error), "_api_calls": list(_REPORT_API_CALLS)})
            _REPORT_API_CALLS = None
            write_results_excel(results, report_path)
            write_results_html(results, html_report_path)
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
                orm_response = send_hl7_request(row, studies, order_timing, orm_capture)
                orm_status = orm_response.get("_http_status_code", "")
                response_message = get_hl7_response_message(orm_response)
                assert_hl7_order_updated(orm_response)

            def send_oru():
                nonlocal report_response
                report_response = send_report_request(row, report_timing, report_capture)
                assert_report_post_updated(report_response)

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
                        futures = {pool.submit(create_case, studies, create_capture): "CASE"}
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
                    create_response = create_case(studies, create_capture)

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
            # For successful 2xx ORM, use its status. For failures with no HTTP response,
            # leave status blank rather than inventing one.
            # Each endpoint retains its actual response even if a later step fails.
            # For example, the ORM acknowledgement is still recorded if case creation fails.
            results.append({
                "S.No": index,
                "_patient_mrn": row["patient_mrn"],
                "_api_calls": list(_REPORT_API_CALLS),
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
                "Total Workflow Time (seconds)": workflow_elapsed,
            })
            _REPORT_API_CALLS = None
            write_results_excel(results, report_path)
            write_results_html(results, html_report_path)
            logging.info("Progress %s/%s | Report: %s", index, len(rows), report_path)

    failures = sum(1 for item in results if item["Execution Status"] == "FAIL")
    write_stdout("HTML report: {} | Rows: {} | Failed: {}".format(html_report_path, len(results), failures))
    write_stdout("Excel report: {}".format(report_path))
    return results, report_path


def assert_workflow_results(results, report_path):
    failed = [item for item in results if item["Execution Status"] == "FAIL"]
    assert not failed, "{} of {} cases failed. HTML report: {}".format(len(failed), len(results), os.path.splitext(report_path)[0] + ".html")


def test_case_create():
    """Check case creation plus every API enabled in the input sheet."""
    assert_workflow_results(*run_case_workflow())


if __name__ == "__main__":
    test_case_create()
