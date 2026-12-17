"""OPEN_001–006 and OPEN_008: getfilecontent and dashboard case attachment APIs.

Inputs live in input_data.OPEN_DOCUMENT_CONFIG. These tests only read documents;
they do not attach files or modify cases. Run from ic_modules:
    ../.venv/bin/python -m pytest -p swagger_report -p no:cacheprovider -c /dev/null --rootdir=. --browser chromium --output=test-results/artifacts IC_modules_API_tests/test_open_in_new_tab.py -v -s --tb=short
"""

import base64
import hashlib
import json
import re
import uuid
from copy import deepcopy
from html import escape
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, quote, urlsplit

import pytest


def require_test_data(condition, reason):
    if not condition:
        pytest.skip("Test data unavailable: " + reason)


pytestmark = pytest.mark.usefixtures("capture_swagger_http")
from playwright.sync_api import expect
from pytest_html import extras as html_extras

from input_data import BEARER_TOKEN, MARKETPLACE_API_URL, OPEN_DOCUMENT_CASE_NUMBER
from input_data import (
    OPEN_DOCUMENT_CONFIG,
    load_case_instruction_config,
    load_rta_config,
)
from ui_login import login_imaging_center


# Response assertions are local to this API test module.
import json as _response_json
import re as _response_re
from time import perf_counter as _response_clock

_MAX_RESPONSE_MS = 45_000
_MAX_RESPONSE_BYTES = 10_485_760
_NO_ERROR = (None, False, 0, '0', '', [], {})
_SERVER_EXCEPTION = _response_re.compile(
    r'Traceback \(most recent call last\)|Fatal error:|Unhandled exception|'
    r'System\.[A-Za-z.]*Exception\s*:|SQLSTATE\[', _response_re.I)


def assert_no_response_errors(value, label='$', *, allow_business_errors=False):
    """Inspect nested dictionaries/arrays; diagnostic empty strings are valid."""
    if isinstance(value, list):
        for index, child in enumerate(value):
            assert_no_response_errors(child, f'{label}[{index}]',
                                      allow_business_errors=allow_business_errors)
    elif isinstance(value, dict):
        for key, child in value.items():
            field = _response_re.sub(r'[^a-z0-9]', '', str(key).lower())
            path = f'{label}.{key}'
            if field in {'exception', 'exceptions', 'stacktrace'}:
                assert child in _NO_ERROR, f'Exceptions or errors inside response: {path}'
            if not allow_business_errors:
                if field in {'error', 'errors'}:
                    assert child in _NO_ERROR, f'Exceptions or errors inside response: {path}'
                if field == 'success':
                    assert child not in (False, 0, '0', 'false'), f'Response contents assertion: {path}=false'
                if field == 'status':
                    assert str(child).lower() not in {'error', 'failed', 'failure'}, (
                        f'Response contents assertion: failure status at {path}')
            assert_no_response_errors(child, path, allow_business_errors=allow_business_errors)


def assert_success_body(body, label='$', *, allow_empty=False):
    assert isinstance(body, (dict, list)), f'Response pattern: {label} must be a JSON object/array'
    if not allow_empty:
        assert body, f'Null or empty: {label}'
    assert_no_response_errors(body, label)
    return body


def assert_required_fields(body, fields, label='$'):
    """Require all named fields without rejecting unrelated optional null fields."""
    assert isinstance(body, dict), f'Response pattern: {label} must be an object'
    for field in fields:
        assert field in body, f'Response pattern: missing {label}.{field}'
        value = body[field]
        assert value is not None and value not in ('', [], {}), f'Null or empty: {label}.{field}'
        if isinstance(value, str):
            assert value.strip(), f'Null or empty: {label}.{field}'


def assert_response_pattern(actual, expected, path='$'):
    """Require every expected element, including every nested array position.

    Inputs are the existing scenario's normalized values, so documented PHP/C#
    naming, ordering and role differences remain handled by that scenario.
    """
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f'Response pattern: {path} must be an object'
        for key, child in expected.items():
            assert key in actual, f'Response pattern: missing {path}.{key}'
            assert_response_pattern(actual[key], child, f'{path}.{key}')
    elif isinstance(expected, (list, tuple)):
        assert type(actual) is type(expected), f'Response pattern: array type differs at {path}'
        assert len(actual) == len(expected), f'Response pattern: element count differs at {path}'
        for index, child in enumerate(expected):
            assert_response_pattern(actual[index], child, f'{path}[{index}]')
    elif expected is None:
        assert actual is None, f'Response pattern: expected null at {path}'
    elif isinstance(expected, bool) or isinstance(actual, bool):
        assert type(actual) is type(expected), f'Response pattern: boolean type differs at {path}'
    elif isinstance(expected, (str, int, float)):
        # JSON integers/floats are both numbers; normalized IDs remain strings.
        valid_type = isinstance(actual, (int, float)) if isinstance(expected, (int, float)) else isinstance(actual, str)
        assert valid_type, f'Response pattern: scalar type differs at {path}'


def assert_expected_response(actual, expected, *, label=None):
    """Assert both full expected pattern and contents, preserving scenario diagnostics."""
    try:
        assert_response_pattern(actual, expected)
        assert actual == expected, 'Response contents assertion: actual differs from expected'
    except AssertionError as error:
        context = label() if callable(label) else label
        raise AssertionError(f'{error}' + (f' — {context}' if context else '')) from None
    return True


def assert_transport_response(response, duration_ms, method='GET', *,
                              allow_business_errors=False, allow_empty=False):
    """Validate the full decoded body (not truncated report previews)."""
    status = getattr(response, 'status', getattr(response, 'status_code', None))
    assert isinstance(status, int) and 200 <= status < 500, (
        f'Response code: unexpected HTTP {status}; 5xx server failures are not valid responses')
    assert 0 <= duration_ms <= _MAX_RESPONSE_MS, (
        f'Response duration assertion: {duration_ms:.1f} ms outside 0–{_MAX_RESPONSE_MS} ms')
    raw = response.body() if callable(getattr(response, 'body', None)) else response.content
    # HEAD, no-content, redirects and HTTP error responses may have no body.
    # Their specific status/body contracts are still checked by the scenario.
    minimum = 0 if allow_empty or method.upper() == 'HEAD' or status in (204, 205, 304) or 300 <= status < 500 else 1
    assert minimum <= len(raw) <= _MAX_RESPONSE_BYTES, (
        f'Response size assertion: {len(raw)} bytes outside {minimum}–{_MAX_RESPONSE_BYTES}')
    if minimum:
        assert raw.strip(), 'Null or empty: response body is whitespace'
    media = response.headers.get('content-type', '').lower()
    if not raw or not any(part in media for part in ('json', 'text', 'xml', 'html')):
        return
    text = raw.decode('utf-8', errors='replace')
    assert not _SERVER_EXCEPTION.search(text), 'Exceptions or errors inside response: server exception/stack trace'
    if 'json' in media:
        try:
            body = _response_json.loads(text)
        except ValueError:
            raise AssertionError('Response pattern: invalid JSON response') from None
        if body is None and allow_empty:
            return
        assert isinstance(body, (dict, list)), 'Response pattern: expected a JSON object/array'
        if not allow_empty:
            assert body, 'Null or empty: JSON response'
        # Some negative scenarios intentionally return business errors with HTTP 200.
        # Their callers assert the specific rejection and absence of state changes.
        assert_no_response_errors(
            body, allow_business_errors=allow_business_errors or status >= 300)
    elif 'event-stream' in media:
        chunks, lines = [], []
        for line in text.splitlines() + ['']:
            if line.startswith('data:'):
                lines.append(line[5:].lstrip())
            elif not line:
                if lines:
                    chunks.append('\n'.join(lines))
                    lines = []
        assert chunks or allow_empty, 'Null or empty: event-stream has no data events'
        data_events = 0
        for chunk in chunks:
            if chunk.strip() == '[DONE]':
                continue
            try:
                body = _response_json.loads(chunk)
            except ValueError:
                raise AssertionError('Response pattern: invalid event-stream JSON') from None
            data_events += 1
            assert isinstance(body, (dict, list)), 'Response pattern: expected a JSON event object/array'
            assert body or allow_empty, 'Null or empty: event-stream data'
            assert_no_response_errors(
                body, allow_business_errors=allow_business_errors or status >= 300)
        assert data_events or allow_empty, 'Null or empty: event-stream has no JSON data events'



def checked_api_call(send, *args, allow_business_errors=False, allow_empty=False, **kwargs):
    """Measure and validate this file's actual HTTP request, including body read."""
    started = _response_clock()
    response = send(*args, **kwargs)
    if callable(getattr(response, 'body', None)):
        response.body()
    else:
        _ = response.content
    method = kwargs.get('method', getattr(send, '__name__', 'GET')).upper()
    request = getattr(response, 'request', None)
    method = getattr(request, 'method', method)
    assert_transport_response(response, (_response_clock() - started) * 1000, method,
                              allow_business_errors=allow_business_errors, allow_empty=allow_empty)
    return response




OPEN_SCENARIOS = [
    ("OPEN_001", "Open valid document", "Document content is returned successfully"),
    ("OPEN_002", "Open PDF document", "PDF opens or downloads correctly"),
    ("OPEN_003", "Open another supported file type", "Supported file opens or downloads correctly"),
    ("OPEN_004", "Retrieve document from configured dashboard case", "Configured case document is returned"),
    ("OPEN_005", "Open document with missing reference", "API reports missing input; no unrelated file returned"),
    ("OPEN_006", "Open document with invalid reference", "API returns appropriate not-found or validation response"),
    ("OPEN_008", "Open document without authentication", "Protected document access is denied"),
]

CASE_STATUS_TABS = {
    "unassigned": "Unassigned Cases",
    "readytoassign": "Ready to Assign",
}


@pytest.fixture(scope="module")
def open_settings():
    settings = deepcopy(OPEN_DOCUMENT_CONFIG)
    settings["case"] = load_case_instruction_config()
    settings["case_number"] = str(OPEN_DOCUMENT_CASE_NUMBER).strip()
    require_test_data(settings["reference_location"] in ("json", "query"), "Configure reference_location as json/query")
    require_test_data(settings["method"] in ("GET", "POST"), "Configure supported method GET/POST")
    require_test_data(settings["reference_field"], "Configure reference_field")
    assert settings["reference_field"] not in settings["extra_params"], "Keep document reference out of extra_params so OPEN_005 omits it"
    return settings


@pytest.fixture(scope="module")
def open_contexts(playwright):
    if not BEARER_TOKEN:
        pytest.skip("Set BEARER_TOKEN in ic_modules/.env")
    token = BEARER_TOKEN.strip()
    token = token if token.lower().startswith("bearer ") else "Bearer " + token
    api = playwright.request.new_context(extra_http_headers={"Authorization": token}, timeout=30000)
    # Do not forward the API bearer token to attachment storage hosts.
    files = playwright.request.new_context(timeout=30000)
    try:
        yield api, files
    finally:
        api.dispose()
        files.dispose()


def file_extension(url):
    return Path(urlsplit(url).path).suffix.lower().lstrip(".")


def document_bytes(response, settings):
    return decode_document_bytes(response.body(), response.headers, settings)


def decode_document_bytes(content, headers, settings):
    """Never accept an HTTP 200 error envelope as document content."""
    media = headers.get("content-type", "").lower()
    if "json" in media:
        path = settings["base64_content_path"]
        assert path, "API returned JSON; inspect its contract and configure base64_content_path if it contains a file"
        value = json.loads(content)
        for key in path.split("."):
            assert isinstance(value, dict) and key in value, "Missing configured file content path"
            value = value[key]
        assert isinstance(value, str) and value, "Expected non-empty base64 file content"
        if value.startswith("data:"):
            value = value.split(",", 1)[1]
        content = base64.b64decode(value, validate=True)
    assert content, "Document response is empty"
    return content


def get_content(api, settings, url=None):
    options = {"params": deepcopy(settings["extra_params"]), "max_redirects": 0,
               "timeout": settings["timeout_ms"]}
    reference = {settings["reference_field"]: url} if url is not None else {}
    if settings["reference_location"] == "json":
        options["data"] = reference
    else:
        options["params"].update(reference)
    response = checked_api_call(api.fetch,settings["endpoint"], allow_business_errors=True, method=settings["method"], **options)
    assert response.status != 405, (
        f"getfilecontent rejected {settings['method']}; server Allow="
        f"{response.headers.get('allow', '[not provided]')}. Check OPEN_DOCUMENT_CONFIG.method"
    )
    return response


def source_bytes(files, url, settings):
    assert urlsplit(url).scheme in ("http", "https"), "Attachment must have an HTTP(S) URL"
    response = checked_api_call(files.get,url, timeout=settings["timeout_ms"])
    if response.status in (401, 403):
        return None  # Private storage may be accessible only through getfilecontent.
    assert response.status == 200, f"Source attachment is not accessible: HTTP {response.status}"
    content = response.body()
    assert content, "Source attachment is empty"
    return content


def check_file(content, url):
    extension = file_extension(url)
    if extension == "pdf":
        assert content.startswith(b"%PDF-"), "Expected a PDF file signature"
    elif extension == "png":
        assert content.startswith(b"\x89PNG\r\n\x1a\n"), "Expected a PNG signature"
    elif extension in ("jpg", "jpeg"):
        assert content.startswith(b"\xff\xd8\xff"), "Expected a JPEG signature"
    elif extension in ("xlsx", "docx"):
        assert content.startswith(b"PK\x03\x04"), "Expected an Office ZIP-container signature"
    elif extension == "gif":
        assert content.startswith((b"GIF87a", b"GIF89a")), "Expected a GIF signature"


def assert_file_error(response, authorization=False):
    """Require a genuine input/access error, never an unrelated file or HTTP 5xx."""
    statuses = (200, 401, 403) if authorization else (200, 400, 404, 410, 422)
    assert response.status in statuses, f"Unexpected HTTP {response.status} for document rejection"
    if authorization and response.status in (401, 403) and not response.body():
        return
    body = response.json()
    assert isinstance(body, dict) and body, "Expected a JSON error, not file content"
    envelope = body.get("response", body)
    assert isinstance(envelope, dict), "Expected error envelope"
    error = envelope.get("error")
    if response.status == 200:
        assert type(error) is int and error != 0, "Request incorrectly reported business success"
    assert body.get("content") in (None, [], {}, ""), "Rejected request returned content"
    assert not any(body.get(key) for key in ("file", "filecontent", "data")), "Rejected request returned a file payload"
    if response.status == 200:
        message = " ".join(str(envelope.get(key, "")) for key in ("message", "sys_msg", "error_description")).lower()
        words = ("unauthor", "forbidden", "permission", "access denied", "authentication", "token", "login") if authorization else (
            "invalid", "not found", "not exist", "missing", "unavailable", "unable", "failed", "fileurl")
        assert any(word in message for word in words), "Business error does not establish the expected rejection"


def verify_negative_document(scenario_id, api, settings, request, record_property):
    url = settings["pdf_url"]
    # A successful authenticated control proves the document is accessible.
    control = get_content(api, settings, url)
    assert control.status == 200, "Authenticated control could not open the document"
    check_file(document_bytes(control, settings), url)
    if scenario_id == "OPEN_006":
        response = get_content(api, settings, settings["invalid_reference"])
        assert_file_error(response)
    else:
        assert_expected_response(scenario_id, "OPEN_008", label=lambda: ("Unexpected negative-document scenario"))
        if not settings["authentication_required"]:
            pytest.skip("Endpoint is configured as public; authentication-denial precondition does not apply")
        playwright = request.getfixturevalue("playwright")
        context = playwright.request.new_context(timeout=settings["timeout_ms"])
        try:
            response = get_content(context, settings, url)
            assert_file_error(response, authorization=True)
        finally:
            context.dispose()
    record_property("actual_status_code", response.status)
    record_property("expected_status", "401/403 or explicit authorization error" if scenario_id == "OPEN_008" else "400/404/410/422 or explicit business error")
    record_property("actual_result", "Request rejected without returning document content")


def attachments(api, settings, timeout=None):
    case = settings["case"]
    cid = str(settings["case_id"])
    assert cid.isdecimal() and int(cid) > 0, "Case number lookup returned an invalid case ID"
    response = checked_api_call(api.get,MARKETPLACE_API_URL + "/case/" + cid,
                       params=case["detail_params"], max_redirects=0,
                       timeout=timeout or settings["timeout_ms"])
    assert response.status == 200, f"Case GET returned HTTP {response.status}"
    body = response.json()
    assert_expected_response(body.get("response", {}).get("error"), 0, label=lambda: ("Case GET reported a business error"))
    rows = body.get("content")
    assert isinstance(rows, list) and rows, "Case GET returned no studies"
    documents = {}
    statuses = set()
    for row in rows:
        assert_expected_response(str(row.get("case_id")), cid, label=lambda: ("GET returned another case"))
        assert_expected_response(str(row.get("img_center_id")), str(case["img_center_id"]), label=lambda: ("Case belongs to another IC"))
        status = str(row.get("case_status", "")).strip().lower()
        assert status in CASE_STATUS_TABS, f"Unsupported case status for UI detail tab: {status!r}"
        assert_expected_response(
            status,
            settings["case_status"],
            label=lambda: (f"Case detail status differs from {settings['case_status']} dashboard"),
        )
        statuses.add(status)
        values = row.get("other_attachments") or []
        if isinstance(values, str):
            values = json.loads(values)
        assert isinstance(values, list), "Expected attachment array"
        document_groups = row.get("documents") or {}
        if isinstance(document_groups, str):
            document_groups = json.loads(document_groups)
        assert isinstance(document_groups, dict), "Expected document groups object"
        for group in document_groups.values():
            if isinstance(group, str):
                group = json.loads(group)
            if isinstance(group, dict):
                group = [group]
            if group:
                assert isinstance(group, list), "Expected document group array"
                values.extend(group)
        for value in values:
            if isinstance(value, dict) and value.get("url"):
                documents[value["url"]] = value
    for value in walk_response_dicts(body):
        document_url = value.get("url")
        if (
            isinstance(document_url, str)
            and document_url.startswith(("http://", "https://"))
            and any(value.get(field) for field in ("name", "display_name", "source"))
        ):
            documents[document_url] = value
    assert len(statuses) == 1, f"Case studies returned inconsistent statuses: {sorted(statuses)}"
    settings["case_status"] = statuses.pop()
    return list(documents.values())


@pytest.fixture(scope="module")
def open_attachment_pool():
    return {"cases": {}, "case_ids": {}}


def walk_response_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_response_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_response_dicts(child)


def resolve_case_id_by_number(api, case_number):
    require_test_data(
        case_number.isdecimal() and int(case_number) > 0,
        "Set a positive OPEN_DOCUMENT_CASE_NUMBER in ic_config.json",
    )
    settings = load_rta_config()
    sources = (
        ("unassigned", settings["case_source"]),
        ("readytoassign", settings["ready_case_source"]),
    )
    for status, source in sources:
        response = checked_api_call(
            api.get,
            source["url"],
            params=source.get("params", {}),
            max_redirects=0,
        )
        assert response.status == 200, (
            f"{status} dashboard GET returned HTTP {response.status}"
        )
        media = response.headers.get("content-type", "").lower()
        if "event-stream" in media:
            documents, data_lines = [], []
            for line in response.text().splitlines() + [""]:
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
                elif not line and data_lines:
                    chunk = "\n".join(data_lines)
                    data_lines = []
                    if chunk.strip() != "[DONE]":
                        documents.append(json.loads(chunk))
        else:
            assert "json" in media, f"{status} dashboard GET did not return JSON"
            documents = [response.json()]
        # A valid empty dashboard is unavailable test data; continue to the next tab.
        case_ids = set()
        for record in walk_response_dicts(documents):
            fields = {
                re.sub(r"[^a-z0-9]", "", str(key).lower()): value
                for key, value in record.items()
            }
            returned_number = fields.get("casenumber", fields.get("caseno"))
            case_id = fields.get("caseid")
            returned_status = fields.get("casestatus", fields.get("status"))
            if (
                str(returned_number or "").strip() == str(case_number).strip()
                and str(case_id or "").strip().isdigit()
                and int(case_id) > 0
                and (not returned_status or re.sub(r"[^a-z0-9]", "", str(returned_status).lower()) == status)
            ):
                case_ids.add(str(int(case_id)))
        if case_ids:
            assert len(case_ids) == 1, (
                f"Case number {case_number} resolved to multiple IDs in {status}: "
                f"{sorted(case_ids)}"
            )
            print(f"OPEN | Resolved case number {case_number} from {status} dashboard", flush=True)
            return case_ids.pop(), status
    require_test_data(False, f"Configured case {case_number} was not found in Unassigned or Ready to Assign dashboards (OPEN_DOCUMENT_CASE_NUMBER)")


def find_attachment(api, settings, pool, non_pdf=False):
    """Read attachments for the case resolved from the configured case number."""
    def matches(doc):
        return not non_pdf or file_extension(doc["url"]) in settings["supported_extensions"]

    case_number = settings["case_number"]
    if case_number not in pool["case_ids"]:
        pool["case_ids"][case_number] = resolve_case_id_by_number(api, case_number)
    case_id, case_status = pool["case_ids"][case_number]
    settings["case_id"] = case_id
    settings["case_status"] = case_status
    if case_id not in pool["cases"]:
        pool["cases"][case_id] = attachments(api, settings)
    return next((document for document in pool["cases"][case_id] if matches(document)), None)


def request_matches_document(request, settings, url):
    if request.method not in ("GET", settings["method"]):
        return False
    if request.url == url:
        return True
    if request.url.split("?")[0] != settings["endpoint"]:
        return False
    reference = parse_qs(urlsplit(request.url).query).get(settings["reference_field"], [None])[0]
    if reference is None and request.post_data:
        try:
            reference = request.post_data_json.get(settings["reference_field"])
        except (ValueError, AttributeError):
            reference = parse_qs(request.post_data).get(settings["reference_field"], [None])[0]
    return reference == url


def capture_document_route(route, settings, url, captured):
    """Buffer real upstream bytes before Chromium can evict its network cache."""
    if not request_matches_document(route.request, settings, url):
        route.continue_()
        return
    upstream = checked_api_call(route.fetch,timeout=settings["timeout_ms"])
    try:
        content = upstream.body()
        # Forward the actual server response, without substituting fixture data.
        route.fulfill(response=upstream, body=content)
        captured.append((upstream.status, dict(upstream.headers), content))
    finally:
        upstream.dispose()


def blob_document_hash(page, url=None):
    """Read the opened blob in its creating page; return only its SHA256."""
    assert url is None or url.startswith(("blob:", "data:")), "Only inline document URLs may use blob verification"
    return page.evaluate("""async url => {
        if (!url) {
            const sources = [location.href, ...Array.from(document.querySelectorAll('iframe,embed,object'),
                el => el.getAttribute('src') || el.getAttribute('data') || '')];
            url = sources.find(value => value.startsWith('blob:') || value.startsWith('data:'));
            if (!url) return null;
        }
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 10000);
        try {
            const response = await fetch(url, {signal: controller.signal});
            if (!response.ok) throw new Error('Inline document fetch failed');
            const bytes = await response.arrayBuffer();
            if (!bytes.byteLength) throw new Error('Inline document is empty');
            const hash = await crypto.subtle.digest('SHA-256', bytes);
            return Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join('');
        } finally { clearTimeout(timer); }
    }""", url)


def document_heading(page, settings, url):
    """Find the real document by its Angular URL binding, not its edited label."""
    marker = uuid.uuid4().hex
    page.wait_for_function("""({rootSelector, headingSelector, url, marker}) => {
        const root = document.querySelector(rootSelector);
        if (!root || !window.angular) return false;
        for (const heading of root.querySelectorAll(headingSelector)) {
            let element = heading.closest('[ng-repeat]');
            while (element) {
                const scope = window.angular.element(element).scope();
                const boundDocument = scope && Object.keys(scope)
                    .map(key => scope[key])
                    .find(value => value && typeof value === 'object' && value.url === url);
                if (boundDocument) {
                    heading.setAttribute('data-open-document-target', marker);
                    heading.setAttribute('data-open-document-url', boundDocument.url);
                    return true;
                }
                element = element.parentElement;
            }
        }
        return false;
    }""", arg={"rootSelector": settings["ui"]["case_root"],
               "headingSelector": settings["ui"]["attachment_heading"],
               "url": url, "marker": marker}, timeout=settings["timeout_ms"])
    heading = page.locator(f'[data-open-document-target="{marker}"]')
    expect(heading).to_be_visible(timeout=settings["timeout_ms"])
    return heading


def verify_ui(request, settings, document, expected, extras):
    browser = request.getfixturevalue("browser")
    context = browser.new_context(accept_downloads=True)
    page = context.new_page()
    opened, downloads, captured = [], [], []
    ui = settings["ui"]
    url = document["url"]
    expected_hash = hashlib.sha256(expected).hexdigest()
    inline_attempts = set()
    inline_errors = []

    try:
        print("OPEN_004 | Logging in to IC UI", flush=True)
        login_imaging_center(page, wait_for_dashboard=False)
        print(f"OPEN_004 | Opening case {settings['case_id']}", flush=True)
        detail_url = settings["case"]["ui"]["detail_url"].format(case_id=settings["case_id"])
        detail_url = detail_url.rsplit("/", 1)[0] + "/" + quote(CASE_STATUS_TABS[settings["case_status"]])
        page.goto(detail_url, wait_until="domcontentloaded")
        root = page.locator(ui["case_root"])
        expect(root).to_be_visible(timeout=settings["timeout_ms"])
        heading = document_heading(page, settings, url)
        print("OPEN_004 | Matched attachment by bound URL; UI label: " + heading.inner_text().strip(), flush=True)
        bound_url = heading.get_attribute("data-open-document-url")
        assert_expected_response(bound_url, url, label=lambda: ("Visible document row is bound to a different file"))
        def track_popup(popup):
            opened.append(popup)
            popup.on("download", lambda download: downloads.append(download))

        context.on("page", track_popup)
        context.route(
            lambda request_url: request_url == url or request_url.split("?")[0] == settings["endpoint"],
            lambda route: capture_document_route(route, settings, url, captured),
        )
        page.on("download", lambda download: downloads.append(download))
        print("OPEN_004 | Opening attachment preview", flush=True)
        heading.click()
        if ui["open_in_new_tab_selector"]:
            action = page.locator(ui["open_in_new_tab_selector"])
            expect(action).to_be_visible(timeout=settings["timeout_ms"])
            print("OPEN_004 | Clicking Open in New tab", flush=True)
            action.click(timeout=settings["timeout_ms"])
        else:
            # Some deployments show a preview with a separate open-document action.
            action = page.locator("a:visible,button:visible").filter(
                has_text=re.compile(r"^\s*(Open (?:Document|in (?:a )?new tab))\s*$", re.I))
            if not opened and not downloads and action.count() == 1:
                action.click()
        deadline = monotonic() + settings["timeout_ms"] / 1000
        while monotonic() < deadline:
            if downloads:
                download = downloads[0]
                assert download.failure() is None, "Document download failed"
                assert_expected_response(Path(download.path()).read_bytes(), expected, label=lambda: ("Downloaded a different document"))
                return
            if opened and captured:
                for status, headers, content in captured:
                    if status == 200:
                        assert_expected_response(decode_document_bytes(content, headers, settings), expected, label=lambda: ("UI opened different document content"))
                        print("OPEN_004 | New tab and document bytes verified", flush=True)
                        return
            for popup in opened:
                if popup.is_closed():
                    continue
                inline_url = popup.url
                if inline_url.startswith(("blob:", "data:")) and inline_url not in inline_attempts:
                    inline_attempts.add(inline_url)
                    try:
                        actual_hash = blob_document_hash(page, inline_url)
                    except Exception as error:
                        # Do not print a data URL or signed URL from browser errors.
                        inline_errors.append(type(error).__name__)
                    else:
                        assert_expected_response(actual_hash, expected_hash, label=lambda: ("New tab contains a different inline document"))
                        print("OPEN_004 | New inline-document tab SHA256 verified", flush=True)
                        return
                elif not inline_url.startswith(("blob:", "data:")):
                    # A new about:blank/HTML tab may contain an inline PDF frame.
                    try:
                        embedded_hash = blob_document_hash(popup)
                    except Exception:
                        embedded_hash = None
                    if embedded_hash:
                        assert_expected_response(embedded_hash, expected_hash, label=lambda: ("New tab embeds a different document"))
                        print("OPEN_004 | Embedded inline-document SHA256 verified", flush=True)
                        return
            page.wait_for_timeout(100)
        schemes = [urlsplit(popup.url).scheme for popup in opened if not popup.is_closed()]
        statuses = [(status, len(content)) for status, _, content in captured]
        pytest.fail(f"Could not verify opened document: tabs={len(opened)}, tab_schemes={schemes}, "
                    f"downloads={len(downloads)}, captured_status_and_bytes={statuses}, "
                    f"inline_read_errors={inline_errors}")
    finally:
        try:
            encoded = base64.b64encode(page.screenshot(full_page=True)).decode("ascii")
            extras.append(html_extras.html('<h3>OPEN_004 document UI</h3><p>' + escape(str(settings["case_id"]))
                                          + '</p><img src="data:image/png;base64,' + encoded + '" />'))
        except Exception:
            pass
        context.close()


@pytest.mark.parametrize("scenario_id,label,expected_result", [
    pytest.param(*scenario, id=scenario[0] + "_" + scenario[1].replace(" ", "_"))
    for scenario in OPEN_SCENARIOS
])
def test_open_document(scenario_id, label, expected_result, open_contexts, open_settings,
                       request, record_property, open_attachment_pool):
    api, files = open_contexts
    settings = deepcopy(open_settings)
    record_property("scenario", label)
    record_property("expected_result", expected_result)
    if scenario_id in ("OPEN_006", "OPEN_008"):
        verify_negative_document(scenario_id, api, settings, request, record_property)
        return
    if scenario_id == "OPEN_005":
        response = get_content(api, settings)
        record_property("actual_status_code", response.status)
        record_property("expected_status", "400/422 or HTTP 200 business error")
        assert response.status in (200, 400, 422), "Missing reference must return input validation, not auth/routing/server failure"
        body = response.json()
        assert isinstance(body, dict) and body, "Expected a JSON missing-input error, not file bytes"
        error = body.get("response", {}).get("error")
        if response.status == 200:
            assert type(error) is int and error != 0, "Missing reference was accepted as business success"
        assert body.get("content") in (None, [], {}, ""), "Missing-reference response returned content"
        message = json.dumps(body).lower()
        assert any(word in message for word in ("fileurl", "required", "missing", "empty", "invalid")), "Error does not identify invalid/missing input"
        return
    document = None
    url = settings["pdf_url"]
    if scenario_id == "OPEN_003":
        url = settings["non_pdf_url"]
        if not url:
            document = find_attachment(api, settings, open_attachment_pool, non_pdf=True)
            if document is None:
                pytest.skip("No supported non-PDF attachment found for OPEN_DOCUMENT_CASE_NUMBER; set OPEN_NON_PDF_URL")
            url = document["url"]
        require_test_data(file_extension(url) in settings["supported_extensions"], "Configure a supported non-PDF URL")
    elif scenario_id == "OPEN_004":
        document = find_attachment(api, settings, open_attachment_pool)
        if document is None:
            pytest.skip("No attachment found for OPEN_DOCUMENT_CASE_NUMBER; configure a case number with an attachment")
        url = document["url"]
        record_property("document_case_id", settings["case_id"])
    require_test_data(url, "Configure a document URL")
    if scenario_id == "OPEN_002":
        assert_expected_response(file_extension(url), "pdf", label=lambda: ("OPEN_002 requires a PDF attachment"))
    response = get_content(api, settings, url)
    record_property("actual_status_code", response.status)
    record_property("expected_status", 200)
    assert response.status == 200, f"getfilecontent returned HTTP {response.status}"
    actual = document_bytes(response, settings)
    check_file(actual, url)
    digest = hashlib.sha256(actual).hexdigest()
    known_hash = settings["expected_sha256"].get(url)
    if known_hash:
        assert_expected_response(digest, known_hash, label=lambda: ("Returned file does not match its configured source hash"))
    expected = source_bytes(files, url, settings)
    if expected is not None:
        assert_expected_response(actual, expected, label=lambda: ("getfilecontent returned content different from the requested source document"))
        record_property("content_verification", "Exact comparison with source file")
    elif known_hash:
        record_property("content_verification", "Exact comparison with known source SHA256; source storage is private")
    else:
        record_property("content_verification", "Non-empty API file and type signature verified; source access denied, independent identity comparison unavailable")
    record_property("document_sha256", digest)
    record_property("actual_result", "API file content validated; see content_verification for comparison coverage")
