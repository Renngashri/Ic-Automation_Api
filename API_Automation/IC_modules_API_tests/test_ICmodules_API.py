"""Compare PHP/C# IC APIs; inputs in ic_modules/input_data.py and credentials in .env.

Includes Login, Move-to-RTA, Split Case, Case Instruction and Attachments tests.
Configuration and data requirements: docs/ic_rta_api_tests.md and docs/ic_split_api_tests.md.
"""

import base64
import hashlib
import json
import random
import re
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, BrokenBarrierError

import requests
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from html import escape
from itertools import combinations, islice
from pathlib import Path
from time import monotonic
from urllib.parse import quote, parse_qsl, urlencode, urlsplit, urlunsplit

import pytest

pytestmark = pytest.mark.usefixtures("capture_swagger_http")
from playwright.sync_api import Playwright, expect, Error as PlaywrightError, TimeoutError as PlaywrightTimeout
from pytest_html import extras as html_extras

from input_data import (
    BASE_URL, BEARER_TOKEN, IC_EMAIL, IC_PASSWORD,
    PROJECT_ROOT, read_saved_settings, redact_sensitive_text,
)
from settings_loader import NAVIGATION_TIMEOUT, RESULTS_DIR

from input_data import (
    LOGIN_API_CONFIG, load_rta_config, load_split_case_config, split_case_scope,
    load_case_instruction_config, get_setting, CASE_COUNTS, SPLIT_EXPECTED_RESULTS,
    SPLIT_SCENARIOS,
)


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



def assert_browser_response(response):
    """Use browser network timing so UI loading time does not inflate API duration."""
    assert response.finished() is None, 'Exceptions or errors inside response: browser request failed'
    duration_ms = response.request.timing['responseEnd']
    assert_transport_response(response, duration_ms, response.request.method)
    return response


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




# Login API | PTC_001–PTC_009
LOGIN_BASE_URL = LOGIN_API_CONFIG["base_url"]
GATEWAY_BASE_URL = LOGIN_API_CONFIG["gateway_url"]
REGISTRATION_COUNTER_PATH = (
    PROJECT_ROOT / ".local-state" / "registration-counters.sqlite3"
)


def auth0_login_token():
    """Prefer UC3's saved token over stale terminal exports."""
    saved = read_saved_settings()
    name = "LOGIN_PTC_003_AUTH_TOKEN"
    if saved.get(name) and saved[name].strip():
        return saved[name], name, "private settings"
    for name in ("LOGIN_PTC_003_AUTH_TOKEN", "LOGIN_AUTH_TOKEN"):
        if get_setting(name):
            return get_setting(name), name, "runtime/settings"
    return "", "storage_state", "none"


@pytest.fixture
def api_context(playwright: Playwright, request):
    """Give each test its own cookie/session storage."""
    options = {"extra_http_headers": {"Accept": "application/json"}}
    token = BEARER_TOKEN
    storage = None
    if request.node.name == "test_PTC_003_auth0_login":
        token, _, _ = auth0_login_token()
        storage = get_setting("LOGIN_PTC_003_STORAGE_STATE")
        if not token and not storage:
            pytest.skip(
                "Auth0 login requires LOGIN_PTC_003_AUTH_TOKEN, LOGIN_AUTH_TOKEN, "
                "or LOGIN_PTC_003_STORAGE_STATE; email/role alone returned HTTP 401"
            )
    elif request.node.name == "test_PTC_002_auth0_token":
        token = None  # Auth0 code exchange uses its own code/PKCE credentials.
    elif request.node.name == "test_PTC_004_password_login":
        storage = get_setting("LOGIN_PTC_004_STORAGE_STATE")
    elif request.node.name in (
        "test_PTC_007_social_register",
        "test_PTC_008_logout",
        "test_PTC_009_gateway_auth0_login",
    ):
        case = request.node.name.split("_")[2]
        token = get_setting(f"LOGIN_PTC_{case}_AUTH_TOKEN") or get_setting("LOGIN_GATEWAY_AUTH_TOKEN")
        storage = get_setting(f"LOGIN_PTC_{case}_STORAGE_STATE")
    if token and token.strip():
        token = token.strip()
        options["extra_http_headers"]["Authorization"] = (
            token if token.lower().startswith("bearer ") else f"Bearer {token}"
        )
    if storage:
        options["storage_state"] = storage
    context = playwright.request.new_context(
        **options,
        timeout=30000,
    )
    try:
        yield context
    finally:
        context.dispose()


def response_diagnostic(body):
    """Expose only error/message fields, redacting configured secrets."""
    messages = []
    if isinstance(body, dict):
        for key, value in body.items():
            if key in ("error", "message", "error_description", "msg") and isinstance(value, (str, int)):
                messages.append(f"{key}={value}")
            elif isinstance(value, dict):
                messages.append(response_diagnostic(value))
    text = "; ".join(filter(None, messages))
    text = redact_sensitive_text(text)
    text = re.sub(r"[\w.+-]+@[\w.-]+", "[EMAIL]", text)
    if "invalid_grant" in text:
        text += "; supply a fresh unused AUTH0_CODE and its matching AUTH0_CODE_VERIFIER"
    return text[:1000]


def verify_response(response, record_property, failure_hint=""):
    """Validate HTTP and explicit API errors without logging credentials/tokens."""
    record_property("actual_status_code", response.status)
    record_property("expected_status", 200)
    try:
        body = response.json()
    except ValueError:
        body = None
    diagnostic = response_diagnostic(body)
    if failure_hint:
        diagnostic = f"{diagnostic}; {failure_hint}"
    assert response.status == 200, (
        f"Expected HTTP 200, received HTTP {response.status}. {diagnostic}"
    )
    assert "json" in response.headers.get("content-type", "").lower(), (
        "Expected a JSON response"
    )
    if body is None:
        pytest.fail("The API returned invalid JSON", pytrace=False)

    assert isinstance(body, (dict, list)) and body, "Expected a non-empty JSON response"
    if isinstance(body, dict):
        # The API can return an application error inside an HTTP 200 envelope.
        envelopes = [body]
        if isinstance(body.get("response"), dict):
            envelopes.append(body["response"])
        for envelope in envelopes:
            if "error" in envelope:
                assert envelope["error"] in (None, False, 0, "0", ""), (
                    f"The API reported an error. {diagnostic}"
                )
            assert envelope.get("success") not in (False, 0, "0", "false"), (
                f"The API reported success=false. {diagnostic}"
            )
            assert str(envelope.get("status", "")).lower() not in (
                "error", "failed", "failure",
            ), f"The API reported a failure status. {diagnostic}"
    assert_success_body(body, "verify_response")
    return body


def password_login_payload():
    """Use the same IC credentials for API and browser login."""
    email = get_setting("IC_EMAIL", "").strip()
    password = get_setting("IC_PASSWORD", "")
    role = get_setting("LOGIN_ROLE", LOGIN_API_CONFIG["password_role"]).strip()
    if not email or not password:
        pytest.skip("Set IC_EMAIL and IC_PASSWORD in ic_modules/.env")
    if not role:
        pytest.fail("LOGIN_ROLE must be non-empty", pytrace=False)
    return {"email": email, "password": password, "role": role}


# PTC_001 - Login: list roles (GET query parameter)
def test_PTC_001_list_roles(api_context, record_property):
    response = checked_api_call(api_context.get,
        f"{LOGIN_BASE_URL}/login/list_roles",
        params={"email": LOGIN_API_CONFIG["role_lookup_email"]},
    )
    verify_response(response, record_property)


# PTC_002 - Auth0: exchange a fresh authorization code and matching PKCE verifier
def test_PTC_002_auth0_token(api_context, record_property):
    payload = {
        "code": get_setting("AUTH0_CODE", ""),
        "code_verifier": get_setting("AUTH0_CODE_VERIFIER", ""),
    }
    if any(not isinstance(value, str) or not value.strip() for value in payload.values()):
        pytest.skip("Provide a fresh AUTH0_CODE and matching AUTH0_CODE_VERIFIER in .env")

    response = checked_api_call(api_context.post,
        f"{LOGIN_BASE_URL}/get_auth0_tocken_from_authorization_code",
        data=payload,
    )
    body = verify_response(
        response, record_property,
        failure_hint=(
            "PTC_002 needs a fresh unused AUTH0_CODE and its matching "
            "AUTH0_CODE_VERIFIER; captured codes "
            "cannot be reused after exchange"
        ),
    )
    # Configure a dotted path if the API wraps its token, e.g. content.access_token.
    token = body
    for part in get_setting("LOGIN_TOKEN_PATH", LOGIN_API_CONFIG["token_path"]).split("."):
        token = token.get(part) if isinstance(token, dict) else None
    assert isinstance(token, str) and token.strip(), "Expected a non-empty access token"


# PTC_003 - Auth0 login (POST JSON)
def auth0_configuration_diagnostic():
    """Compare runtime and saved private credentials without exposing either token."""
    token, source, origin = auth0_login_token()
    token = token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    fingerprint = hashlib.sha256(token.encode()).hexdigest()[:12] if token else "none"
    file_values = read_saved_settings()
    file_token = (file_values.get(source) or "").strip() if source else ""
    if file_token.lower().startswith("bearer "):
        file_token = file_token[7:].strip()
    return (
        f"auth_source={source}; auth_origin={origin}; token_sha256={fingerprint}; "
        f"matches_saved_settings={token == file_token}; "
        f"storage_state_configured={bool(get_setting('LOGIN_PTC_003_STORAGE_STATE'))}"
    )


def test_PTC_003_auth0_login(api_context, record_property):
    diagnostic = auth0_configuration_diagnostic()
    record_property("auth_configuration", diagnostic)
    response = checked_api_call(api_context.post,
        f"{LOGIN_BASE_URL}/auth0_login",
        data={"email": LOGIN_API_CONFIG["auth0_email"], "role": LOGIN_API_CONFIG["auth0_role"]},
    )
    verify_response(response, record_property, failure_hint=diagnostic)


# PTC_004 - Password login (POST JSON)
def test_PTC_004_password_login(api_context, record_property):
    response = checked_api_call(api_context.post,
        f"{LOGIN_BASE_URL}/login",
        data=password_login_payload(),
    )
    verify_response(
        response, record_property,
        failure_hint=(
            "Check IC_EMAIL / IC_PASSWORD and LOGIN_ROLE. HTTP 200 alone does "
            "not mean login succeeded"
        ),
    )


# PTC_005 - Reset code: retrieve notification options (POST JSON)
def test_PTC_005_get_notify_options(api_context, record_property):
    response = checked_api_call(api_context.post,
        f"{LOGIN_BASE_URL}/login/get_notify_options",
        data={"email": LOGIN_API_CONFIG["verification_email"], "role": LOGIN_API_CONFIG["verification_role"]},
    )
    verify_response(response, record_property)


# PTC_006 - Login: check account verification (GET path parameters, no body)
def test_PTC_006_check_account_verify(api_context, record_property):
    response = checked_api_call(api_context.get,
        f"{LOGIN_BASE_URL}/login/check_account_verify/{quote(LOGIN_API_CONFIG['verification_email'], safe='')}/{LOGIN_API_CONFIG['verification_role']}",
    )
    verify_response(response, record_property)


def social_registration_email():
    """Reserve the next persistent plus-address number for this mailbox."""
    email = get_setting("LOGIN_PTC_007_EMAIL", LOGIN_API_CONFIG["registration_email"]).strip()
    local, separator, domain = email.partition("@")
    if not separator or not local or not domain or "@" in domain:
        pytest.fail("Set LOGIN_PTC_007_EMAIL to a valid test mailbox", pytrace=False)
    local = local.split("+", 1)[0]
    if not local or len(local) + 2 > 64:
        pytest.fail("LOGIN_PTC_007_EMAIL local part cannot accommodate a unique alias", pytrace=False)
    REGISTRATION_COUNTER_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(REGISTRATION_COUNTER_PATH), timeout=30)
    try:
        with connection:
            # Serialize parallel runs so they cannot reserve the same number.
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS counters (mailbox TEXT PRIMARY KEY, last_number INTEGER NOT NULL)"
            )
            mailbox = f"{local}@{domain}".casefold()
            row = connection.execute(
                "SELECT last_number FROM counters WHERE mailbox = ?", (mailbox,)
            ).fetchone()
            number = row[0] + 1 if row else 1
            alias = f"{local}+{number}"
            if len(alias) > 64:
                pytest.fail("Registration alias exceeds the email local-part limit", pytrace=False)
            connection.execute(
                "INSERT OR REPLACE INTO counters (mailbox, last_number) VALUES (?, ?)",
                (mailbox, number),
            )
    finally:
        connection.close()
    return f"{alias}@{domain}"


# PTC_007 - Consumer social registration (POST JSON)
def test_PTC_007_social_register(api_context, record_property):
    email = social_registration_email()
    record_property("registration_email", email)
    print(f"Registration email: {email}")
    response = checked_api_call(api_context.post,
        f"{GATEWAY_BASE_URL}/php/api/v2/consumer/social_register",
        data={
            "email_id": email,
            "registration_source": LOGIN_API_CONFIG["registration_source"],
        },
    )
    verify_response(
        response, record_property,
        failure_hint=(
            "Gateway authentication: set LOGIN_PTC_007_AUTH_TOKEN or "
            "LOGIN_PTC_007_STORAGE_STATE from the successful Postman/browser request; "
            "LOGIN_GATEWAY_AUTH_TOKEN is the shared gateway fallback. "
            "A fresh plus-address email is generated for every request. "
            "If the API says Consumer mail already exists, check whether the "
            "server treats plus aliases as the same mailbox"
        ),
    )


# PTC_008 - Gateway logout (server Allow header specifies POST, no body)
def test_PTC_008_logout(api_context, record_property):
    response = checked_api_call(api_context.post,
        f"{GATEWAY_BASE_URL}/api/auth/logout", max_redirects=0,
    )
    record_property("actual_status_code", response.status)
    record_property("expected_status", "200/204/302/303")
    assert response.status in (200, 204, 302, 303), (
        f"Expected logout success, received HTTP {response.status}. "
        "Check LOGIN_PTC_008_AUTH_TOKEN or LOGIN_PTC_008_STORAGE_STATE; "
        f"server Allow={response.headers.get('allow', '[not provided]')}"
    )
    if response.status in (302, 303):
        assert response.headers.get("location"), "Expected logout redirect Location header"
    elif response.status == 200:
        if "json" in response.headers.get("content-type", "").lower():
            verify_response(response, record_property)
        else:
            marker = get_setting("LOGIN_PTC_008_RESPONSE_CONTAINS", "")
            assert marker, "Set LOGIN_PTC_008_RESPONSE_CONTAINS to a confirmed logout success marker"
            assert marker in response.text(), "Expected logout success marker in response"


# PTC_009 - Consumer Auth0 login success (POST JSON)
def test_PTC_009_gateway_auth0_login(api_context, record_property):
    response = checked_api_call(api_context.post,
        f"{GATEWAY_BASE_URL}/php/api/v3/auth0_login",
        data={"email": LOGIN_API_CONFIG["consumer_email"], "role": LOGIN_API_CONFIG["consumer_role"]},
    )
    body = verify_response(
        response, record_property,
        failure_hint=(
            "Gateway authentication: set LOGIN_PTC_009_AUTH_TOKEN or "
            "LOGIN_PTC_009_STORAGE_STATE for the patient account; "
            "LOGIN_GATEWAY_AUTH_TOKEN is the shared gateway fallback"
        ),
    )
    content = body.get("content") if isinstance(body, dict) else None
    assert isinstance(content, dict), "Expected login content object"
    assert_expected_response(content.get("email_id"), LOGIN_API_CONFIG["consumer_email"], label=lambda: ("Unexpected login account"))
    assert_expected_response(content.get("role"), "consumer", label=lambda: ("Expected consumer login role"))
    assert_expected_response(content.get("status"), 1, label=lambda: ("Expected active consumer account"))
    assert isinstance(content.get("consumer_guid"), str) and content["consumer_guid"].strip(), (
        "Expected non-empty consumer GUID"
    )


# Move to RTA comparison
@pytest.fixture(scope="module")
def rta_config():
    settings = load_rta_config()
    assert isinstance(settings, dict), "RTA_CONFIG must be a dictionary"
    assert type(settings.get("img_center_id")) is int and settings["img_center_id"] > 0, "Configure img_center_id"
    for backend in ("php", "csharp"):
        assert isinstance(settings.get("endpoints", {}).get(backend), str), f"Configure endpoints.{backend}"
    source = settings.get("case_source", {})
    required = ("url", "records_path", "id_field", "center_field", "status_field", "unassigned_status")
    missing = [key for key in required if source.get(key) is None or (key != "records_path" and source.get(key) == "")]
    if missing:
        pytest.skip("Configure Unassigned case-list API in ic_modules/input_data.py under RTA_CONFIG: " + ", ".join(missing))
    assert source.get("backend") in ("php", "csharp"), "case_source.backend must be php or csharp"
    assert source.get("method", "GET").upper() in ("GET", "POST"), "Case-list method must be GET or POST"
    return settings


def json_path(value, path):
    for part in path.split(".") if path else []:
        assert isinstance(value, dict) and part in value, f"Case-list response missing configured path: {path}"
        value = value[part]
    return value


def case_list_documents(response):
    """Keep all finite SSE frames, including rows before a final empty frame."""
    content_type = response.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        documents, data_lines = [], []
        for line in response.text().splitlines() + [""]:
            if not line:
                if data_lines:
                    data = "\n".join(data_lines)
                    data_lines = []
                    if data.strip() != "[DONE]":
                        documents.append(json.loads(data))
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
        assert documents, "Unassigned case-list returned no JSON events"
    else:
        assert "json" in content_type, "Case-list API must return JSON or SSE"
        documents = [response.json()]
    for body in documents:
        if isinstance(body, dict):
            result = body.get("response", body)
            assert isinstance(result, dict), "Invalid case-list response envelope"
            if "error" in result:
                assert type(result["error"]) is int and result["error"] == 0, "Case-list API reported an application error"
            assert body.get("success") is not False and result.get("success") is not False, "Case-list API reported failure"
    return documents


def eligible_case_ids(body, settings):
    """Only select cases confirmed Unassigned and owned by the configured IC."""
    source = settings["case_source"]
    records = json_path(body, source["records_path"])
    assert isinstance(records, list), "case_source.records_path must point to a JSON array"
    ids = []
    seen = set()
    for record in records:
        center = json_path(record, source["center_field"])
        status = json_path(record, source["status_field"])
        if str(center) != str(settings["img_center_id"]) or str(status).casefold() != str(source["unassigned_status"]).casefold():
            continue
        cid = json_path(record, source["id_field"])
        assert not isinstance(cid, bool) and str(cid).isdigit() and int(cid) > 0, "Case-list API returned an invalid case ID"
        cid = int(cid)
        if cid not in seen:
            seen.add(cid)
            ids.append(cid)
    return ids


def allocate_cases(ids, settings, selected):
    """Allocate complete scenarios; a small pool must not skip the whole module."""
    data = {}
    offset = 0
    # Reserve required API scenarios before the optional DB-only scenario.
    for name, count in sorted(CASE_COUNTS.items(), key=lambda item: item[0] == "RTA_005"):
        if name not in selected or len(ids) - offset < count * 2:
            continue
        data[name] = {
            "img_center_id": settings["img_center_id"],
            "endpoints": settings["endpoints"],
            "php": ids[offset:offset + count],
            "csharp": ids[offset + count:offset + count * 2],
        }
        offset += count * 2
    return data


def rta_auth_token(backend):
    """Both backends use the single common UAT token."""
    token = BEARER_TOKEN.strip()
    return token[7:].strip() if token.lower().startswith("bearer ") else token


def response_details(response):
    text = response.text()
    for secret in (rta_auth_token("php"), rta_auth_token("csharp"), BEARER_TOKEN):
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text[:2000]


def validate_case_source_token(token, variable_name):
    """Check JWT timing locally for diagnostics; the API validates the signature."""
    if not token:
        pytest.fail(f"Set {variable_name} in .env for the case-list API", pytrace=False)
    try:
        segment = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    except (ValueError, IndexError, UnicodeError):
        return  # Opaque tokens are validated by the server.
    if not isinstance(claims, dict):
        return
    now = datetime.now(timezone.utc).timestamp()
    for claim, invalid, reason in (
        ("exp", lambda value: value <= now, "expired"),
        ("nbf", lambda value: value > now, "is not valid yet"),
    ):
        value = claims.get(claim)
        if type(value) in (int, float) and invalid(value):
            pytest.fail(
                f"{variable_name} {reason}. Update {variable_name} in .env with a fresh "
                "UAT token authorized for the configured imaging center and rerun. "
                "No case-list request was sent.",
                pytrace=False,
            )


def fetch_case_documents(settings, contexts, source=None):
    source = source if source is not None else settings["case_source"]
    center = str(settings["img_center_id"])

    def render(value):
        if isinstance(value, str):
            return value.replace("{img_center_id}", center)
        if isinstance(value, dict):
            return {key: render(item) for key, item in value.items()}
        if isinstance(value, list):
            return [render(item) for item in value]
        return value

    options = {"params": render(source.get("params", {})), "max_redirects": 0}
    if source.get("token_env"):
        token = get_setting(source["token_env"], "").strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        validate_case_source_token(token, source["token_env"])
        options["params"].update(token=token, correlationId=str(uuid.uuid4()))
    if source.get("body") is not None:
        options["data"] = render(source["body"])
    try:
        response = checked_api_call(contexts[source["backend"]].fetch,
            render(source["url"]), method=source.get("method", "GET").upper(), **options
        )
    except PlaywrightError:
        # Playwright errors may include the query token; never echo their URL.
        pytest.fail("Case-list request failed; check network access and source token", pytrace=False)
    status = response.status
    if status != 200:
        credential = source.get("token_env") or "BEARER_TOKEN"
        detail = (
            f" Update {credential} in .env with a valid UAT token authorized for "
            "the configured imaging center."
            if status in (401, 403) else " Check the configured case-list endpoint."
        )
        # Assertion rewriting can expose response.url, including its query token.
        pytest.fail(f"Case-list API expected HTTP 200, got {status}.{detail}", pytrace=False)
    return case_list_documents(response)


def case_rows(settings, contexts, source=None):
    source = source if source is not None else settings["case_source"]
    rows = []
    for body in fetch_case_documents(settings, contexts, source):
        records = json_path(body, source["records_path"])
        assert isinstance(records, list), "Case-list records must be an array"
        rows.extend(records)
    return rows


def eligible_case_pool(settings, contexts, minimum, excluded=()):
    """Page through the live list only until enough independent cases exist."""
    source = deepcopy(settings["case_source"])
    params = source.setdefault("params", {})
    if "fetch_sequence" in params:
        params["fetch_sequence"] = "false"  # Honor limit/offset instead of streaming the full list.
    maximum = int(params.get("limit", 5000))
    page_size = min(100, maximum)
    assert page_size > 0, "Case-list limit must be positive"
    start = int(params.get("offset", 0))
    excluded = {identifier(cid) for cid in excluded}
    cases = {}
    for offset in range(start, start + maximum, page_size):
        params.update(limit=min(page_size, start + maximum - offset), offset=offset)
        documents = fetch_case_documents(settings, contexts, source)
        count = 0
        for body in documents:
            rows = json_path(body, source["records_path"])
            count += len(rows)
            eligible = set(eligible_case_ids(body, settings))
            for row in rows:
                cid = json_path(row, source["id_field"])
                if str(cid).isdigit() and int(cid) in eligible and identifier(cid) not in excluded:
                    cases[int(cid)] = row.get("case_number")
        if len(cases) >= minimum or count < params["limit"]:
            break
    ids = list(cases)
    random.shuffle(ids)
    return ids, cases


@pytest.fixture(scope="module")
def rta_data(rta_config, rta_contexts, request):
    started = monotonic()
    selected = {"_".join(item.name.split("_")[1:3]) for item in request.session.items if item.path == request.node.path}
    needed = sum(count * 2 for name, count in CASE_COUNTS.items() if name in selected)
    ids, case_numbers = eligible_case_pool(rta_config, rta_contexts, needed)
    print(f"Unassigned API: {len(ids)} eligible cases in {monotonic() - started:.2f}s", flush=True)
    data = allocate_cases(ids, rta_config, selected)
    for name, scenario in data.items():
        scenario["case_numbers"] = case_numbers
        print(f"{name} automatically selected: PHP={scenario['php']}; C#={scenario['csharp']}")
    for name in CASE_COUNTS:
        if name in selected and name not in data and name != "RTA_005":
            print(f"{name}: no allocation; needs {CASE_COUNTS[name] * 2} fresh cases after earlier selected scenarios")
    return data


@pytest.fixture(scope="module")
def rta_ui_page(browser, browser_context_args, request):
    from ui_login import login_imaging_center

    assert IC_EMAIL and IC_PASSWORD, "Configure IC_EMAIL and IC_PASSWORD in .env for real worklist screenshots"
    context = browser.new_context(**browser_context_args)
    try:
        page = context.new_page()
        # Each evidence helper waits for its own tab or case detail.
        login_imaging_center(page, wait_for_dashboard=False)
        yield page
    finally:
        context.close()


@pytest.fixture
def rta_evidence(request, extras, record_property):

    # Resolve the browser lazily so insufficient-data and DB-only skips stay cheap.
    def checkpoint(name, backend, phase, ids, case_numbers):
        page = request.getfixturevalue("rta_ui_page")
        evidence = RtaWorklistEvidence(
            page, extras, RESULTS_DIR / "artifacts" / "ic-rta" / request.node.name,
            record_property,
        )
        evidence(name, backend, phase, ids, case_numbers)

    return checkpoint


@pytest.fixture(scope="module")
def rta_contexts(rta_config, playwright):
    contexts = {}
    try:
        for backend in ("php", "csharp"):
            headers = {"Accept": "application/json"}
            token = rta_auth_token(backend)
            if token:
                headers["Authorization"] = token if token.lower().startswith("bearer ") else f"Bearer {token}"
            options = {}
            storage = get_setting(f"RTA_{backend.upper()}_STORAGE_STATE")
            if storage:
                options["storage_state"] = storage
            contexts[backend] = playwright.request.new_context(
                extra_http_headers=headers, timeout=30000, **options
            )
        yield contexts
    finally:
        for context in contexts.values():
            context.dispose()


def successful_case_ids(body, backend):
    """Read per-case acknowledgements; never infer updates from HTTP 200 alone."""
    found = []

    def visit(value):
        if isinstance(value, list):
            for child in value:
                visit(child)
        elif isinstance(value, dict):
            if "error" in value:
                assert value["error"] in (None, False, 0, "0", ""), f"{backend}: API reported an error"
            if "success" in value:
                assert value["success"] not in (False, 0, "0", "false"), f"{backend}: API reported failure"
            cid = value.get("case_id", value.get("caseId"))
            if cid is not None:
                assert type(cid) is int or (isinstance(cid, str) and cid.isdecimal()), f"{backend}: invalid case ID in acknowledgement"
                assert int(cid) > 0, f"{backend}: case ID must be positive"
                assert_expected_response(str(value.get("status", "")).casefold(), "success", label=lambda: (f"{backend}: case {cid} did not report Success"))
                found.append(int(cid))
            for child in value.values():
                if isinstance(child, (dict, list)):
                    visit(child)

    visit(body)
    assert found, f"{backend}: no case_id/caseId + status acknowledgements; confirm response schema"
    assert len(found) == len(set(found)), f"{backend}: duplicate case acknowledgements"
    return set(found)


def assert_rta_response(body, backend, requested_ids):
    """Validate the confirmed response envelope as well as every case outcome."""
    assert isinstance(body, dict), f"{backend}: expected a JSON response object"
    envelope = body.get("response")
    assert isinstance(envelope, dict), f"{backend}: missing response object"
    assert type(envelope.get("error")) is int and envelope["error"] == 0, f"{backend}: response.error must be integer 0"
    content = body.get("content")
    assert isinstance(content, dict), f"{backend}: missing content object"
    rows = content.get("result")
    assert isinstance(rows, list) and rows, f"{backend}: content.result must be a non-empty array"
    for section, value in (("content", content), ("response", envelope)):
        message = value.get("message")
        assert isinstance(message, str) and message.strip(), f"{backend}: missing {section}.message"
    for row in rows:
        assert isinstance(row, dict) and ("case_id" in row or "caseId" in row), f"{backend}: result row missing case ID"
    actual = successful_case_ids(body, backend)
    assert len(rows) == len(requested_ids), f"{backend}: result count does not match requested case count"
    assert_expected_response(actual, set(requested_ids), label=lambda: (f"{backend}: successful case IDs do not match the request"))
    assert_success_body(body, "assert_rta_response")
    return actual


def compare_rta(name, data, contexts, record_property, db_reader=None, evidence=None, timestamp_reader=None):
    if name not in data:
        pytest.skip(f"{name} needs {CASE_COUNTS[name] * 2} fresh Unassigned cases; insufficient cases remain after earlier selected scenarios")
    scenario = data[name]
    center = scenario["img_center_id"]
    assert type(center) is int and center > 0, f"{name}: imaging center ID must be a positive integer"
    for backend in ("php", "csharp"):
        ids = scenario[backend]
        assert len(ids) == CASE_COUNTS[name], f"{name} | {backend}: incorrect number of input cases"
        assert all(type(cid) is int and cid > 0 for cid in ids), f"{name} | {backend}: input case IDs must be positive integers"
        assert len(ids) == len(set(ids)), f"{name} | {backend}: duplicate input case IDs"
    assert set(scenario["php"]).isdisjoint(scenario["csharp"]), f"{name}: PHP and C# must use different fresh cases"
    record_property("expected_status", 200)
    record_property("expected_result", "Both APIs acknowledge every requested case as Success")
    counts = []
    observed = []
    results = {}
    for backend in ("php", "csharp"):
        template = scenario["endpoints"][backend]
        ids = scenario[backend]
        if evidence:
            evidence(name, backend, "before", ids, scenario.get("case_numbers", {}))
        if db_reader:
            before = db_reader(backend, ids)
            assert_expected_response(set(before), set(ids), label=lambda: (f"{backend}: DB snapshot missing cases"))
            assert all(row["img_center_id"] == center and row["status"] == get_setting("RTA_DB_UNASSIGNED_STATUS") for row in before.values()), f"{backend}: cases must start Unassigned in the requested center"
        timestamp_before = timestamp_reader(backend, ids, "before") if timestamp_reader else None
        payload = {"case_list": ids} if backend == "php" else {"imgCenterId": center, "case_list": ids}
        started_at = datetime.now(timezone.utc)
        response = checked_api_call(contexts[backend].post,template.format(img_center_id=center), data=payload, max_redirects=0)
        finished_at = datetime.now(timezone.utc)
        record_property(f"{backend}_status_code", response.status)
        observed.append(f"{backend.upper()}={response.status}")
        record_property("actual_status_code", "; ".join(observed))
        details = response_details(response)
        print(f"{name} | {backend.upper()} | HTTP {response.status} | Response: {details}")
        assert response.status == 200, (
            f"{backend}: expected HTTP 200, got {response.status}. Response: {details}"
        )
        assert "json" in response.headers.get("content-type", "").lower(), f"{backend}: expected JSON"
        body = response.json()
        actual = assert_rta_response(body, backend, ids)
        counts.append(len(actual))
        results[backend] = {"status": response.status, "body": body, "requested_ids": ids}
        if timestamp_reader:
            results[backend].update(
                timestamp_before=timestamp_before,
                timestamp_after=timestamp_reader(backend, ids, "after"),
                started_at=started_at, finished_at=finished_at,
            )
        if db_reader:
            after = db_reader(backend, ids)
            assert_expected_response(set(after), set(ids), label=lambda: (f"{backend}: DB snapshot missing updated cases"))
            assert all(row["img_center_id"] == center and row["status"] == get_setting("RTA_DB_READY_STATUS") for row in after.values()), f"{backend}: DB status did not change to RTA"
        if evidence:
            evidence(name, backend, "after", ids, scenario.get("case_numbers", {}))
        print(f"{name} | {backend.upper()} | HTTP 200 | {len(actual)} successful case acknowledgements")
    assert_expected_response(counts[0], counts[1], label=lambda: ("PHP and C# successful case counts differ"))
    record_property("actual_status_code", "PHP=200; C#=200")
    return results


def test_RTA_001_single_unassigned_case(rta_data, rta_contexts, record_property, rta_evidence):
    compare_rta("RTA_001", rta_data, rta_contexts, record_property, evidence=rta_evidence)


def test_RTA_002_multiple_unassigned_cases(rta_data, rta_contexts, record_property, rta_evidence):
    compare_rta("RTA_002", rta_data, rta_contexts, record_property, evidence=rta_evidence)


def test_RTA_003_valid_ic_case(rta_data, rta_contexts, record_property, rta_evidence):
    compare_rta("RTA_003", rta_data, rta_contexts, record_property, evidence=rta_evidence)


def test_RTA_004_same_imaging_center_counts(rta_data, rta_contexts, record_property, rta_evidence):
    compare_rta("RTA_004", rta_data, rta_contexts, record_property, evidence=rta_evidence)


@pytest.fixture
def rta_db_reader():
    """Override with a real read-only DB reader after DB details are supplied.

    Callable contract: reader(backend, case_ids) ->
    {case_id: {"img_center_id": int, "status": str}}.
    """
    pytest.skip("RTA_005 requires the real DB connection/query; API acknowledgements are not DB proof")


def test_RTA_005_verify_database_status(rta_db_reader, rta_data, rta_contexts, record_property, rta_evidence):
    for name in ("RTA_DB_UNASSIGNED_STATUS", "RTA_DB_READY_STATUS"):
        assert get_setting(name), f"Configure {name} using actual DB status values"
    compare_rta("RTA_005", rta_data, rta_contexts, record_property, db_reader=rta_db_reader, evidence=rta_evidence)


def assert_cases_absent(rows, ids, source):
    remaining = {int(json_path(row, source["id_field"])) for row in rows}
    assert set(ids).isdisjoint(remaining), "Moved cases still appear in the Unassigned worklist"


def test_RTA_006_cases_disappear_from_unassigned(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    results = compare_rta("RTA_006", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    rows = case_rows(rta_config, rta_contexts)
    for backend, result in results.items():
        assert_cases_absent(rows, result["requested_ids"], rta_config["case_source"])
        rta_evidence("RTA_006", backend, "removed", result["requested_ids"], rta_data["RTA_006"]["case_numbers"])
    record_property("expected_result", "Both backends' moved cases disappear from Unassigned API and UI worklists")


def test_RTA_007_cases_appear_in_rta_worklist(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    # The mandatory after checkpoint asserts each exact ID / Case # in the RTA UI.
    results = compare_rta("RTA_007", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    source = rta_config["ready_case_source"]
    rows = {int(json_path(row, source["id_field"])): row for row in case_rows(rta_config, rta_contexts, source)}
    statuses = {}
    for backend, result in results.items():
        ids = result["requested_ids"]
        assert set(ids).issubset(rows), f"{backend}: moved cases missing from RTA worklist API"
        for cid in ids:
            assert_expected_response(str(json_path(rows[cid], source["center_field"])), str(rta_config["img_center_id"]), label=lambda: (f"{backend}: RTA worklist has wrong IC"))
        statuses[backend] = [json_path(rows[cid], source["status_field"]) for cid in ids]
        assert all(status == rta_config["timestamp_contract"]["ready_status"] for status in statuses[backend]), f"{backend}: RTA worklist status differs"
    assert_expected_response(statuses["php"], statuses["csharp"], label=lambda: ("PHP/C# worklist statuses differ"))
    record_property("expected_result", "Every PHP/C# requested case appears with readytoassign status in RTA API and UI worklists")


def response_structure(value):
    """Compare field names and types without comparing different case IDs."""
    if isinstance(value, dict):
        return {key: response_structure(child) for key, child in value.items()}
    if isinstance(value, list):
        return [response_structure(child) for child in value]
    return type(value).__name__


def test_RTA_008_successful_response_structure(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    results = compare_rta("RTA_008", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    assert_expected_response(response_structure(results["php"]["body"]), response_structure(results["csharp"]["body"]), label=lambda: ("PHP and C# response fields/types differ"))
    assert results["php"]["status"] == results["csharp"]["status"] == 200
    contract = rta_config["migration_contract"]
    assert_expected_response(migration_message_meanings(results["php"]["body"], contract), migration_message_meanings(results["csharp"]["body"], contract), label=lambda: ("PHP and C# success message meanings differ"))
    record_property("expected_result", "Equivalent HTTP status, success message meanings, response fields and types")


def test_RTA_009_bulk_eligible_ic_cases(rta_data, rta_contexts, record_property, rta_evidence):
    results = compare_rta("RTA_009", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    outcomes = {backend: migration_business_result(result["body"], result["requested_ids"])
                for backend, result in results.items()}
    assert_expected_response(outcomes["php"], outcomes["csharp"], label=lambda: ("Bulk success counts/statuses differ"))
    assert_expected_response(outcomes["php"]["successful_cases"], CASE_COUNTS["RTA_009"])
    record_property("expected_result", "All three eligible IC cases per backend succeed with equivalent counts/statuses")


@pytest.fixture
def rta_timestamp_reader(rta_config, rta_contexts):
    contract = rta_config["timestamp_contract"]
    assert contract["field"], "Configure the real RTA timestamp field"

    def read(backend, ids, phase):
        source = rta_config["case_source"] if phase == "before" else rta_config["ready_case_source"]
        records = {int(json_path(row, source["id_field"])): row
                   for row in case_rows(rta_config, rta_contexts, source)
                   if int(json_path(row, source["id_field"])) in ids}
        assert_expected_response(set(records), set(ids), label=lambda: (f"{backend}: timestamp snapshot missing requested cases"))
        expected_status = source["unassigned_status"] if phase == "before" else contract["ready_status"]
        for row in records.values():
            assert_expected_response(str(json_path(row, source["center_field"])), str(rta_config["img_center_id"]), label=lambda: (f"{backend}: timestamp snapshot has wrong IC"))
            assert json_path(row, source["status_field"]) == expected_status, f"{backend}: unexpected snapshot case status"
            assert contract["field"] in row, f"{backend}: timestamp field missing from case record"
        return {cid: row[contract["field"]] for cid, row in records.items()}

    return read


def assert_update_timestamps(result, contract):
    tolerance = timedelta(seconds=contract["clock_tolerance_seconds"])
    offsets = []
    for cid in result["requested_ids"]:
        raw = result["timestamp_after"][cid]
        assert isinstance(raw, str) and raw.strip(), f"Case {cid}: status update timestamp not recorded"
        try:
            timestamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            raise AssertionError(f"Case {cid}: invalid status update timestamp") from None
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone(timedelta(minutes=contract["naive_timezone_offset_minutes"])))
        timestamp = timestamp.astimezone(timezone.utc)
        assert result["started_at"] - tolerance <= timestamp <= result["finished_at"] + tolerance, f"Case {cid}: status update timestamp is outside this API execution window"
        assert raw != result["timestamp_before"][cid], f"Case {cid}: status update timestamp did not change"
        offsets.append((timestamp - result["started_at"]).total_seconds())
    return offsets


def test_RTA_010_case_status_update_timestamp(rta_data, rta_contexts, rta_config, record_property, rta_evidence, rta_timestamp_reader):
    results = compare_rta("RTA_010", rta_data, rta_contexts, record_property,
                          evidence=rta_evidence, timestamp_reader=rta_timestamp_reader)
    contract = rta_config["timestamp_contract"]
    offsets = {backend: assert_update_timestamps(result, contract) for backend, result in results.items()}
    for php, csharp in zip(offsets["php"], offsets["csharp"]):
        assert abs(php - csharp) <= contract["backend_timing_tolerance_seconds"], "PHP/C# timestamp timing behavior differs beyond tolerance"
    for backend, result in results.items():
        record_property(f"{backend}_status_update_timestamps", json.dumps(result["timestamp_after"]))
    record_property("expected_result", "New persisted RTA timestamps fall within each execution window; compare relative timing, allowing execution-time differences")


# Move to RTA continued — PHP/C# comparisons use equivalent valid requests.
def migration_business_result(body, requested_ids):
    """Ignore distinct fixture IDs while requiring every requested case to succeed."""
    assert isinstance(body, dict), "Expected a response object"
    envelope = json_path(body, "response")
    assert type(envelope.get("error")) is int and envelope["error"] == 0, "Expected business success"
    actual = successful_case_ids(body, "migration")
    assert_expected_response(actual, set(requested_ids), label=lambda: ("Business response does not match requested cases"))
    return {"error": envelope["error"], "successful_cases": len(actual), "case_status": "success"}


def migration_message_meanings(body, contract):
    """Compare explicit accepted meanings, rather than guessing from 'success' substrings."""
    def normalize(message):
        assert isinstance(message, str) and message.strip(), "Missing success message"
        return re.sub(r"[\W_]+", " ", message.casefold()).strip()

    aliases = {normalize(message): meaning for meaning, messages in contract["success_messages"].items()
               for message in messages}
    meanings = {}
    for path in ("content.message", "response.message"):
        message = json_path(body, path)
        normalized = normalize(message)
        assert normalized in aliases, f"Unrecognized success message at {path}; confirm its business meaning"
        meanings[path] = aliases[normalized]
    return meanings


def test_RTA_011_http_status_code_comparison(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    results = compare_rta("RTA_011", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    record_property("expected_result", "PHP and C# statuses match the approved API contract")
    expected = rta_config["migration_contract"]["status_codes"]
    for backend, result in results.items():
        assert_expected_response(result["status"], expected[backend], label=lambda: (f"{backend}: HTTP status differs from the approved contract"))
    print("PASS: RTA_011 | Both HTTP statuses match the approved contract")


def test_RTA_012_response_body_comparison(rta_data, rta_contexts, record_property, rta_evidence):
    results = compare_rta("RTA_012", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    normalized = {backend: migration_business_result(result["body"], result["requested_ids"])
                  for backend, result in results.items()}
    assert_expected_response(normalized["php"], normalized["csharp"], label=lambda: ("PHP and C# business results differ"))
    record_property("expected_result", "Equivalent business results for distinct valid cases")
    print(f"PASS: RTA_012 | Equivalent business results: {normalized['php']}")


def test_RTA_013_success_message_comparison(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    results = compare_rta("RTA_013", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    meanings = {backend: migration_message_meanings(result["body"], rta_config["migration_contract"])
                for backend, result in results.items()}
    assert_expected_response(meanings["php"], meanings["csharp"], label=lambda: ("Success messages have different business meanings"))
    record_property("expected_result", "Equivalent success message meanings; wording may differ")
    print("PASS: RTA_013 | Success messages have equivalent meaning")


# Split response and persisted-data checks



def split_success_messages(body):
    """Read actual message fields without inventing an undocumented envelope."""
    messages = {}

    def visit(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = f"{path}.{key}" if path else key
                if key.casefold() == "message":
                    assert isinstance(child, str) and child.strip(), f"Missing success message at {child_path}"
                    messages[child_path] = child
                elif isinstance(child, (dict, list)):
                    visit(child, child_path)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f"{path}[{index}]")

    visit(body, "")
    assert messages, "Split API response contains no success message fields"
    return messages


def assert_split_response_comparison(name, results, settings):
    if name not in {"POS-14", "POS-17", "POS-18", "POS-19", "POS-20"}:
        return
    assert_expected_response(set(results), {"php", "csharp"}, label=lambda: ("Both split API responses are required"))
    for backend, result in results.items():
        contract = settings["backends"][backend]["response_contract"]
        assert_expected_response(result["status_code"], contract["status_code"], label=lambda: (f"{backend}: split HTTP status differs from configured contract"))
        success(result["body"], contract)
    php, csharp = results["php"], results["csharp"]
    if name == "POS-18":
        assert_expected_response(php["status_code"], csharp["status_code"], label=lambda: ("PHP/C# split HTTP status codes differ"))
    elif name == "POS-19":
        assert_expected_response(json.dumps(php["body"], sort_keys=True), json.dumps(csharp["body"], sort_keys=True), label=lambda: ("PHP/C# split response bodies differ"))
    elif name == "POS-20":
        assert_expected_response(split_success_messages(php["body"]), split_success_messages(csharp["body"]), label=lambda: ("PHP/C# split success messages differ"))


class DuplicateResourceError(AssertionError):
    """Ambiguous resource identity: reject input candidates, fail split results."""


def field(value, path):
    for key in path.split(".") if path else []:
        if isinstance(value, list):
            assert key.isdecimal() and int(key) < len(value), f"Missing array path: {path}"
            value = value[int(key)]
        else:
            assert isinstance(value, dict) and key in value, f"Missing JSON path: {path}"
            value = value[key]
    return value


def identifier(value):
    assert not isinstance(value, bool) and str(value).isdecimal() and int(value) > 0, "Expected positive case/study ID"
    return str(int(value))


def success(body, contract):
    actual = field(body, contract["error_path"])
    expected = contract["error_value"]
    assert type(actual) is type(expected) and actual == expected, "API reported business failure"
    assert_success_body(body, "success")


def snapshot(body, contract, cid):
    success(body, contract)
    assert_expected_response(identifier(field(body, contract["case_id_path"])), identifier(cid), label=lambda: ("Detail returned a different case"))
    rows = field(body, contract["studies_path"])
    assert isinstance(rows, list), "Studies must be an array"
    studies = {}
    for row in rows:
        if contract.get("row_case_id_path"):
            assert_expected_response(identifier(field(row, contract["row_case_id_path"])), identifier(cid), label=lambda: ("Study belongs to a different case"))
        sid = identifier(field(row, contract["study_id_path"]))
        assert sid not in studies, "Duplicate study ID"
        studies[sid] = {}
        for kind in ("scan", "attachment"):
            values = field(row, contract[kind + "s_path"])
            if values is None and contract.get("null_resources_empty"):
                values = []
            assert isinstance(values, list), f"{kind} records must be an array"
            ids = [field(value, contract[kind + "_id_path"]) for value in values]
            assert all(isinstance(v, (str, int)) and not isinstance(v, bool) and str(v) for v in ids), "Invalid resource ID"
            ids = [str(v) for v in ids]
            if len(ids) != len(set(ids)):
                raise DuplicateResourceError(f"Duplicate {kind} IDs")
            fingerprints = contract.get(kind + "_fingerprint_paths")
            studies[sid][kind] = sorted(json.dumps([field(value, path) for path in fingerprints])
                                       for value in values) if fingerprints else sorted(ids)
    return studies


def assert_split_effect(before, after, destinations, selected, flags):
    selected = set(selected)
    assert selected <= set(before), "Requested study absent before split"
    assert_expected_response(set(after), set(before) - selected, label=lambda: ("Source did not retain exactly the unselected studies"))
    assert all(after[sid] == before[sid] for sid in after), "Unselected study resources changed"
    moved = {}
    for destination in destinations:
        assert destination, "Empty destination case"
        assert not set(moved).intersection(destination), "Study appears in multiple destinations"
        moved.update(destination)
    assert_expected_response(set(moved), selected, label=lambda: ("Destination studies differ from selected studies"))
    for sid in selected:
        for kind in ("scan", "attachment"):
            if flags[kind]:
                assert_expected_response(moved[sid][kind], before[sid][kind], label=lambda: (f"Selected {kind} records were not preserved"))
    return moved


@pytest.fixture(scope="module")
def split_settings():
    return load_split_case_config()


@pytest.fixture(scope="module")
def split_contexts(playwright, split_settings, request):

    contexts = {}
    try:
        for backend, settings in split_settings["backends"].items():
            token = get_setting(settings["token_env"], "").strip()
            token = token[7:].strip() if token.lower().startswith("bearer ") else token
            assert token, f"Set {settings['token_env']} in .env"
            contexts[backend] = playwright.request.new_context(
                extra_http_headers={"Accept": "application/json", "Content-Type": "application/json",
                                    "Authorization": "Bearer " + token}, timeout=split_settings["timeout_ms"])
        for scope in split_settings.get("data_scopes", {}):
            scoped = split_case_scope(split_settings, scope)
            for backend, settings in scoped["backends"].items():
                token = get_setting(settings["token_env"], "").strip()
                token = token[7:].strip() if token.lower().startswith("bearer ") else token
                if token:
                    contexts[f"{scope}:{backend}"] = playwright.request.new_context(
                        extra_http_headers={"Accept": "application/json", "Content-Type": "application/json",
                                            "Authorization": "Bearer " + token}, timeout=split_settings["timeout_ms"])
        yield contexts
    finally:
        for context in contexts.values():
            context.dispose()


@pytest.fixture
def split_runner(request, split_settings, record_property, extras):
    name = request.node.callspec.params["scenario_id"]
    record_property("expected_status", "2xx (PHP and C#)")
    record_property("expected_result", SPLIT_EXPECTED_RESULTS.get(name, "Exact study movement; enabled scan/attachment records preserved"))
    if split_settings.get("selection", {}).get("mode") == "random":
        selection = request.getfixturevalue("split_selection")
        page = request.getfixturevalue("split_ui_page") if name in selection["scenarios"] else None
        return PriorSplitRunner(name, selection, split_settings,
                                request.getfixturevalue("split_contexts"), page,
                                extras, record_property,
                                request.config.getoption("--split-select-only"))
    if name not in split_settings["scenarios"]:
        pytest.skip(f"{name}: configure fresh PHP/C# cases in SPLIT_CASE_CONFIG_FILE (ic_modules/input_data.py)")
    scenario = split_settings["scenarios"][name]
    used = [identifier(case[backend]["case_id"]) for case in split_settings["scenarios"].values()
            for backend in ("php", "csharp")]
    assert len(used) == len(set(used)), "Use distinct fresh source cases across backends/scenarios"
    assert type(split_settings["timeout_ms"]) is int and split_settings["timeout_ms"] > 0
    for backend in ("php", "csharp"):
        settings = split_settings["backends"][backend]
        for key in ("endpoint", "detail_endpoint"):
            assert "{case_id}" in settings.get(key, ""), f"Configure {backend}.{key} with {{case_id}}"
        required = {
            "detail_contract": ("error_path", "error_value", "case_id_path", "studies_path", "study_id_path",
                                "scans_path", "scan_id_path", "attachments_path", "attachment_id_path"),
            "response_contract": ("error_path", "error_value", "destinations_path", "case_id_path"),
        }
        for key, fields in required.items():
            assert isinstance(settings.get(key), dict) and all(f in settings[key] for f in fields), f"Configure {backend}.{key} from actual API JSON"
            for value in settings[key].values():
                assert not (isinstance(value, str) and "REPLACE_WITH" in value), f"Replace {backend}.{key} placeholder paths"
        assert len(settings["payload_fields"]) == 5 and len(set(settings["payload_fields"])) == 5, "Configure five distinct payload fields"
        assert get_setting(settings["token_env"], "").strip(), f"Set {settings['token_env']} in .env"
        selected = scenario[backend]["study_ids"]
        assert isinstance(selected, list) and selected, "Configure nonempty study_ids"
        normalized = [identifier(v) for v in selected]
        assert len(normalized) == len(set(normalized)), "Duplicate study_ids"
    assert all(type(scenario["flags"][key]) is bool for key in ("scan", "attachment", "collaboration"))
    contexts = request.getfixturevalue("split_contexts")
    page = request.getfixturevalue("page")
    return SplitRunner(name, scenario, split_settings, contexts, page, extras, record_property)


class SplitRunner:
    def __init__(self, name, scenario, settings, contexts, page, extras, record_property):
        self.name, self.scenario, self.settings = name, scenario, settings
        self.contexts, self.page, self.extras = contexts, page, extras
        self.record_property, self.statuses, self.sequence = record_property, [], 0
        self.split_responses = {}

    def fetch(self, backend, phase, url, payload=None, params=None, response_callback=None):
        started = monotonic()
        try:
            response = checked_api_call(self.contexts[backend].fetch,url, allow_business_errors=payload is not None, method="GET" if payload is None else "POST",
                max_redirects=0, params=params, **({} if payload is None else {"data": payload}))
        except PlaywrightError:
            pytest.fail(f"{backend}: request failed; check network/authentication", pytrace=False)
        finally:
            elapsed = monotonic() - started
            self.record_property(f"{backend}_{phase}_duration_seconds", round(elapsed, 3))
            print(f"{self.name} | {backend.upper()} | {phase} | API elapsed {elapsed:.3f}s", flush=True)
        if payload is not None:
            self.statuses.append(f"{backend.upper()}={response.status}")
            self.record_property("actual_status_code", "; ".join(self.statuses))
        if response_callback is not None:
            response_callback(response)
        try:
            body = response.json()
        except ValueError:
            pytest.fail(f"{backend}: expected JSON; HTTP {response.status}", pytrace=False)
        assert 200 <= response.status < 300, f"{backend}: expected 2xx, received {response.status}"
        assert "json" in response.headers.get("content-type", "").lower(), "Expected JSON content type"
        if payload is not None:
            self.split_responses[backend] = {"status_code": response.status, "body": body}
        return body

    def read(self, backend, cid, phase):
        settings = self.settings["backends"][backend]
        body = self.fetch(backend, phase, settings["detail_endpoint"].format(case_id=cid), params=settings.get("detail_params"))
        if phase in ("before-source", "after-source") or phase.startswith("after-destination-"):
            contract = settings["detail_contract"]
            rows = field(body, contract["studies_path"])
            assert isinstance(rows, list) and rows, "Source case must contain studies"
            expected_status = (self.settings["selection"]["case_source"]["unassigned_status"]
                               if phase.startswith("after-destination-") else
                               self.scenario[backend].get("source_status", settings["required_source_status"]))
            assert all(field(row, contract["status_path"]) == expected_status for row in rows), "Case status differs from expected source/destination status"
            selection = self.settings.get("selection", {})
            if selection.get("mode") == "random":
                center_path = selection["case_source"]["center_field"]
                assert all(str(field(row, center_path)) == str(selection["img_center_id"]) for row in rows), "Source case belongs to a different IC"
        result = snapshot(body, settings["detail_contract"], cid)
        if hasattr(self, "detail_metadata"):
            contract = settings["detail_contract"]
            self.detail_metadata[(backend, str(cid), phase)] = {
                identifier(field(row, contract["study_id_path"])):
                    [field(row, path) for path in settings["study_metadata_paths"]]
                for row in field(body, contract["studies_path"])}
        return result

    def run(self):
        flags, before, selected, counts = self.scenario["flags"], {}, {}, []
        for backend in ("php", "csharp"):
            data = self.scenario[backend]
            selected[backend] = [identifier(v) for v in data["study_ids"]]
            before[backend] = self.read(backend, data["case_id"], "before-source")
            assert set(selected[backend]) < set(before[backend]), "Split needs selected studies plus a retained study"
            if self.name == "POS-03":
                assert len(selected[backend]) > 1, "POS-03 requires multiple selected studies"
            else:
                assert len(selected[backend]) == 1, "Scenario requires one selected study"
            if self.name in ("POS-04", "POS-05"):
                kind = "scan" if self.name == "POS-04" else "attachment"
                assert flags[kind], f"{self.name} requires {kind}=true"
                assert all(before[backend][sid][kind] for sid in selected[backend]), f"Needs actual {kind} records"
        def signature(studies, ids):
            return Counter((len(studies[sid]["scan"]), len(studies[sid]["attachment"])) for sid in ids)
        assert len(before["php"]) == len(before["csharp"]), "PHP/C# source study counts differ"
        assert_expected_response(signature(before["php"], selected["php"]), signature(before["csharp"], selected["csharp"]), label=lambda: ("PHP/C# selected study/resource counts differ"))
        for backend in ("php", "csharp"):
            settings, data = self.settings["backends"][backend], self.scenario[backend]
            root, study, scan, attachment, collaboration = settings["payload_fields"]
            payload = {root: [{study: sid, scan: flags["scan"], attachment: flags["attachment"],
                               collaboration: flags["collaboration"]} for sid in selected[backend]]}
            body = self.fetch(backend, "split-response", settings["endpoint"].format(case_id=data["case_id"]), payload)
            contract = settings["response_contract"]
            success(body, contract)
            rows = field(body, contract["destinations_path"])
            assert isinstance(rows, list) and rows, "Missing destination case records"
            ids = [identifier(field(row, contract["case_id_path"])) for row in rows]
            assert len(ids) == len(set(ids)), "Duplicate destination case IDs"
            reserved = {identifier(case[other]["case_id"]) for case in self.settings["scenarios"].values() for other in ("php", "csharp")}
            assert set(ids).isdisjoint(reserved), "Destination must be a new case"
            after = self.read(backend, data["case_id"], "after-source")
            destinations = [self.read(backend, cid, f"after-destination-{i}") for i, cid in enumerate(ids)]
            moved = assert_split_effect(before[backend], after, destinations, selected[backend], flags)
            counts.append(len(moved))
            print(f"{self.name} | {backend.upper()} | verified {len(moved)} split studies")
        assert_expected_response(counts[0], counts[1], label=lambda: ("PHP/C# processed study counts differ"))
        assert_split_response_comparison(self.name, self.split_responses, self.settings)


# Split candidate selection and execution

def prior_snapshot(body, contract):
    success(body, contract)
    rows = field(body, contract["studies_path"])
    assert isinstance(rows, list), "Priors must be a JSON array"
    studies = {}
    for row in rows:
        sid = identifier(field(row, contract["study_id_path"]))
        assert sid not in studies, "Duplicate prior study"
        scans = field(row, contract["scans_path"])
        if scans is None and contract.get("null_scans_empty"):
            scans = []
        assert isinstance(scans, list), "Prior series must be an array"
        fingerprints = [json.dumps([field(scan, path) for path in contract["scan_fingerprint_paths"]]) for scan in scans]
        ids = [field(scan, contract.get("scan_id_path", contract["scan_fingerprint_paths"][0])) for scan in scans]
        if len(ids) != len(set(ids)):
            raise DuplicateResourceError("Duplicate prior scan IDs")
        studies[sid] = {"scan": sorted(fingerprints)}
    return studies


def worklist(settings, contexts, source=None, include_total=False):
    # Reuse the confirmed JSON/SSE reader and query-token redaction.
    selection = settings["selection"]
    config = {"img_center_id": selection["img_center_id"], "case_source": source or selection["case_source"]}
    source = config["case_source"]
    rows = case_rows(config, contexts)
    matched = [row for row in rows
            if str(field(row, source["center_field"])) == str(selection["img_center_id"])
            and str(field(row, source["status_field"])).casefold() == str(source.get("expected_status", source["unassigned_status"])).casefold()]
    return (matched, len(rows)) if include_total else matched


def dashboard_prior_count(value):
    """The dashboard displays positive prior_count values as Yes(n)."""
    if value is None or value == "":
        return 0
    assert not isinstance(value, bool), "Boolean is not a prior count"
    text = str(value).strip()
    if text.casefold() in ("no", "false"):
        return 0
    match = re.fullmatch(r"(?:yes\s*\(\s*(\d+)\s*\)|(\d+))", text, re.IGNORECASE)
    assert match, "Expected prior_count integer or Yes(n) dashboard label"
    return int(match.group(1) or match.group(2))


def candidate_worklists(settings, contexts, cursors=None):
    """Read details only for Priors-positive, Docs=Yes dashboard rows."""
    selection, candidates, counts = settings["selection"], {}, {}
    original_cursors = cursors
    if cursors is not None:
        cursors = deepcopy(cursors)  # Advance pages only when the batch completes.
    for index, configured in enumerate(selection["case_sources"]):
        source = deepcopy(configured)
        if cursors is None:
            rows = worklist(settings, contexts, source)
        else:
            params = source.setdefault("params", {})
            if "fetch_sequence" in params:
                params["fetch_sequence"] = "false"
            start = int(params.get("offset", 0))
            end = start + int(params.get("limit", 5000))
            cursor = cursors.setdefault(str(index), {"offset": start, "end": end})
            if cursor["offset"] >= cursor["end"]:
                continue
            size = min(int(selection.get("discovery_page_size", 100)), cursor["end"] - cursor["offset"])
            assert size > 0, "Split discovery page size must be positive"
            params.update(limit=size, offset=cursor["offset"])
            rows, total = worklist(settings, contexts, source, include_total=True)
            cursor["offset"] += size
            if total < size:
                cursor["end"] = cursor["offset"]
        positive, with_docs = 0, 0
        for row in rows:
            count = dashboard_prior_count(field(row, selection["prior_count_field"]))
            if count <= 0:
                continue
            positive += 1
            if str(field(row, selection.get("docs_field", "attachments"))).strip().casefold() != "yes":
                continue
            with_docs += 1
            cid = identifier(field(row, source["id_field"]))
            candidates[cid] = {"case_id": cid, "listed_prior_count": count,
                               "source_status": field(row, source["status_field"]),
                               "dashboard": source["name"], "backend": source["backend"]}
            if row.get(selection["case_number_field"]) is not None:
                candidates[cid]["case_number"] = identifier(row[selection["case_number_field"]])
        counts[source["name"]] = {"cases": len(rows), "prior_positive": positive,
                                  "prior_positive_docs_yes": with_docs}
        print(f"{source['name']}: {positive} Priors-positive rows; {with_docs} also have Docs=Yes", flush=True)
    if original_cursors is not None:
        original_cursors.clear()
        original_cursors.update(cursors)
    return candidates, counts


class SplitDiscoveryTimeout(TimeoutError):
    """A bounded discovery read failed to complete; never includes credential URLs."""


class SplitDiscoveryContext:
    def __init__(self, context, deadline, request_timeout_ms):
        self.context = context
        self.deadline = deadline
        self.request_timeout_ms = request_timeout_ms

    def check_budget(self):
        remaining_ms = int((self.deadline - monotonic()) * 1000)
        if remaining_ms <= 0:
            raise SplitDiscoveryTimeout("Discovery time budget exhausted")
        return remaining_ms

    def _read(self, operation, *args, **kwargs):
        remaining = self.check_budget()
        request_limit = min(self.request_timeout_ms, kwargs.get("timeout", self.request_timeout_ms))
        if remaining < min(1000, request_limit):
            raise SplitDiscoveryTimeout("Insufficient discovery time left to start another API read")
        kwargs["timeout"] = min(remaining, request_limit)
        try:
            return checked_api_call(getattr(self.context, operation),*args, **kwargs)
        except PlaywrightError as exc:
            # APIRequestContext can report a request timeout as generic Error,
            # rather than TimeoutError. Never forward its credential-bearing log.
            if isinstance(exc, PlaywrightTimeout) or "request timed out" in str(exc).lower():
                raise SplitDiscoveryTimeout("Discovery API read timed out") from None
            raise

    def get(self, *args, **kwargs):
        return self._read("get", *args, **kwargs)

    def fetch(self, *args, **kwargs):
        return self._read("fetch", *args, **kwargs)


def prioritize_split_candidates(ids, listed, selected, selection=None):
    """Reject impossible dashboard rows before fetching any case details."""
    selection = selection or {}
    ids = [cid for cid in ids if any(
        listed[cid].get("listed_prior_count", 0) >= (2 if name == "POS-03" else 1)
        and (not scenario_rule(selection, name).get("source_status")
             or listed[cid].get("source_status") == scenario_rule(selection, name)["source_status"])
        for name in selected)]
    group = lambda cid: (listed[cid].get("source_status"), listed[cid].get("listed_prior_count", 0))
    counts = Counter(group(cid) for cid in ids)
    return sorted(ids, key=lambda cid: (
        -counts[group(cid)],
    ))


def get_json(context, url, params=None):
    try:
        response = checked_api_call(context.get,url, params=params, max_redirects=0)
    except PlaywrightError:
        pytest.fail("Split candidate GET failed; check configured network/authentication", pytrace=False)
    assert response.status == 200, f"Split candidate GET expected HTTP 200, got {response.status}"
    assert "json" in response.headers.get("content-type", "").lower(), "Candidate detail must be JSON"
    return response.json()


def split_case_missing(body):
    envelope = body.get("response", {}) if isinstance(body, dict) else {}
    return envelope.get("error") == 1 and "case not found" in str(envelope.get("message", "")).lower()


def collaboration_snapshot(context, config, cid):
    """Read every page; compare comment content, not newly generated comment IDs."""
    contract, size = config["collaboration_contract"], config["collaboration_page_size"]
    assert type(size) is int and size > 0, "Configure a positive collaboration page size"
    url = config["collaboration_endpoint"].format(case_id=cid, user_id=config["detail_params"]["user_id"])
    comments, offset = [], 0
    seen_pages = set()
    while True:
        body = get_json(context, url, {"limit": size, "offset": offset})
        success(body, contract)
        rows = field(body, contract["records_path"])
        assert isinstance(rows, list), "Collaboration comments must be an array"
        page = [json.dumps([field(row, path) for path in contract["fingerprint_paths"]], sort_keys=True) for row in rows]
        if page:
            fingerprint = json.dumps(rows, sort_keys=True)
            assert fingerprint not in seen_pages, "Collaboration pagination repeated a page"
            seen_pages.add(fingerprint)
        comments.extend(page)
        if len(rows) < size:
            return sorted(comments)
        offset += len(rows)


def scenario_rule(selection, name):
    return selection.get("scenario_rules", {}).get(name, {})


def eligible_option(candidate, ids, name, selection):
    rule = scenario_rule(selection, name)
    if rule.get("source_status") and candidate.get("source_status") != rule["source_status"]:
        return False
    required = set(rule.get("requires", []))
    required.update({"POS-04": ["scan"], "POS-05": ["attachment"]}.get(name, []))
    return (not ("scan" in required and not all(candidate["priors"][sid]["scan"] for sid in ids))
            and not ("attachment" in required and not candidate["attachments"])
            and not ("collaboration" in required and not candidate.get("collaboration")))


def allocate_random(candidates, selected, selection, preferred_ids=()):
    """Prefer the previous pair while keeping backends distinct within a test."""
    rng = random.Random(selection.get("seed"))
    candidates = list(candidates)
    rng.shuffle(candidates)
    preference = {identifier(cid): index for index, cid in enumerate(preferred_ids)}
    candidates.sort(key=lambda case: preference.get(identifier(case["case_id"]), len(preference)))
    allocated, used = {}, set()
    for name in selection["priority"]:
        if name not in selected:
            continue
        count = 2 if name == "POS-03" else 1
        buckets = {}
        pair = None
        for candidate in candidates:
            if candidate["case_id"] in used or len(candidate["priors"]) < count:
                continue
            options = list(islice(combinations(candidate["priors"], count), selection["max_combinations"]))
            rng.shuffle(options)
            for ids in options:
                if not eligible_option(candidate, ids, name, selection):
                    continue
                signature = (candidate.get("source_status", "unassigned"), len(candidate["priors"]), len(candidate["attachments"]),
                             len(candidate.get("collaboration", [])),
                             tuple(sorted(len(candidate["priors"][sid]["scan"]) for sid in ids)))
                previous = buckets.get(signature)
                if previous and previous[0]["case_id"] != candidate["case_id"]:
                    pair = (previous, (candidate, ids))
                    break
                buckets.setdefault(signature, (candidate, ids))
            if pair:
                break
        if pair:
            scenario = {"flags": deepcopy(selection["flags"])}
            scenario["flags"].update(scenario_rule(selection, name).get("flags", {}))
            for backend, (candidate, ids) in zip(("php", "csharp"), pair):
                scenario[backend] = {"case_id": candidate["case_id"], "study_ids": list(ids)}
                scenario[backend].update({key: candidate[key] for key in ("source_status", "dashboard", "listed_prior_count", "case_number") if key in candidate})
                used.add(candidate["case_id"])
            allocated[name] = scenario
    return allocated


def read_selection_plan(filename):
    path = Path(filename).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))["scenarios"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise pytest.UsageError("Cannot load SPLIT_SELECTION_PLAN scenarios") from exc
    assert isinstance(plan, dict), "Selection plan scenarios must be an object"
    return plan


def load_selection_plan(filename, candidates, selected, selection=None):
    """Replay the exact reviewed cases; never silently replace stale inputs."""
    plan = read_selection_plan(filename)
    by_id = {candidate["case_id"]: candidate for candidate in candidates}
    used, scenarios = set(), {}
    for name, scenario in plan.items():
        if name not in selected:
            continue
        assert all(type(scenario["flags"][key]) is bool for key in ("scan", "attachment", "collaboration"))
        for backend in ("php", "csharp"):
            data = scenario[backend]
            cid = identifier(data["case_id"])
            ids = [identifier(value) for value in data["study_ids"]]
            assert cid not in used and cid in by_id, "Reviewed source case is unavailable or reused; do not substitute a different case"
            assert ids and len(ids) == len(set(ids)) and set(ids) <= set(by_id[cid]["priors"]), "Reviewed prior studies are no longer available"
            if selection is not None:
                assert eligible_option(by_id[cid], ids, name, selection), "Reviewed case lacks required scenario resources/status"
                expected_flags = dict(selection["flags"], **scenario_rule(selection, name).get("flags", {}))
                assert_expected_response(scenario["flags"], expected_flags, label=lambda: ("Reviewed flags do not match the requested scenario"))
            if "source_status" in by_id[cid]:
                assert_expected_response(data.get("source_status", by_id[cid]["source_status"]), by_id[cid]["source_status"], label=lambda: ("Reviewed dashboard status changed"))
                data["source_status"] = by_id[cid]["source_status"]
            for key in ("case_number", "dashboard", "listed_prior_count"):
                if key in by_id[cid]:
                    data[key] = by_id[cid][key]
            used.add(cid)
        scenarios[name] = scenario
    return scenarios


def discover_selection(split_settings, split_contexts, request, selected=None, state=None, excluded_ids=None,
                       _deadline=None):
    started = monotonic()
    settings, selection = split_settings, split_settings["selection"]
    timeout_seconds = selection.get("discovery_timeout_seconds", 20)
    if _deadline is not None:
        started = _deadline - timeout_seconds
    deadline = _deadline if _deadline is not None else started + timeout_seconds
    request_timeout_ms = selection.get("discovery_request_timeout_ms", 10000)
    assert type(timeout_seconds) in (int, float) and timeout_seconds > 0, "Configure a positive discovery timeout"
    assert type(request_timeout_ms) is int and request_timeout_ms > 0, "Configure a positive discovery request timeout"
    split_contexts = {name: SplitDiscoveryContext(
        context.context if isinstance(context, SplitDiscoveryContext) else context, deadline, request_timeout_ms)
                      for name, context in split_contexts.items()}
    state = {} if state is None else state
    reuse = selection.get("reuse_source_cases", True) and not selection.get("plan_file")
    if reuse and "listed" in state and _deadline is None:
        # Splitting can change available priors/resources. Keep the list and pair
        # preference, but never reuse a previous test's validation snapshots.
        state.update(candidates=[], inspected=[], rejected=[], checked=set(), prior_cache={})
    if _deadline is None:
        state["attempted"] = set()
    prior_cache = state.setdefault("prior_cache", {})
    excluded_ids = set() if excluded_ids is None else excluded_ids
    if "listed" not in state:
        if selection.get("seed") is None:
            selection["seed"] = str(random.SystemRandom().getrandbits(64))
        cursors = None if selection.get("plan_file") else state.setdefault("worklist_cursors", {})
        listed, counts = candidate_worklists(settings, split_contexts, cursors)
        state.update(listed=listed, dashboard_counts=counts, seed=selection["seed"],
                     candidates=[], inspected=[], rejected=[], checked=set())
    selection["seed"] = state["seed"]
    listed, dashboard_counts = state["listed"], state["dashboard_counts"]
    source = selection["case_source"]
    ids = [cid for cid in listed if cid not in excluded_ids]
    random.Random(selection["seed"]).shuffle(ids)
    limit = selection["max_detail_requests"]
    assert type(limit) is int and limit > 0, "Configure a positive SPLIT_MAX_CANDIDATES"
    if selected is None:
        selected = selected_scenarios(request)
    candidates = [case for case in state["candidates"] if case["case_id"] not in excluded_ids]
    inspected, rejected = state["inspected"], state["rejected"]
    if selection.get("plan_file"):
        plan = read_selection_plan(selection["plan_file"])
        planned_ids = {identifier(data[backend]["case_id"]) for name, data in plan.items()
                       if name in selected for backend in ("php", "csharp")}
        assert planned_ids.isdisjoint(excluded_ids), "Reviewed source case was already reserved for another split scenario"
        assert planned_ids <= set(listed), "Reviewed cases no longer appear with priors in the configured dashboards"
        ids = [cid for cid in ids if cid in planned_ids]
        assert len(ids) <= limit, "Selection plan exceeds SPLIT_MAX_CANDIDATES"
    pending = [cid for cid in ids if cid not in state["checked"] and cid not in state["attempted"]]
    pending = prioritize_split_candidates(pending, listed, selected, selection)
    preferred_ids = state.get("preferred_ids", []) if reuse else []
    preference = {identifier(cid): index for index, cid in enumerate(preferred_ids)}
    pending.sort(key=lambda cid: preference.get(identifier(cid), len(preference)))
    pending = pending[:max(0, limit - len(state["checked"]))]
    if not selection.get("plan_file") and selected <= set(allocate_random(candidates, selected, selection, preferred_ids)):
        pending = []
    needs_comments = bool(selected) and all(
        "collaboration" in scenario_rule(selection, name).get("requires", []) for name in selected)
    minimum_priors = min((2 if name == "POS-03" else 1 for name in selected), default=1)
    needs_scans = bool(selected) and all(
        name == "POS-04" or "scan" in scenario_rule(selection, name).get("requires", [])
        for name in selected)
    print(f"Split discovery: checking up to {len(pending)} new candidates for {', '.join(sorted(selected))}", flush=True)
    for index, cid in enumerate(pending, 1):
        split_contexts[listed[cid]["backend"]].check_budget()
        state["attempted"].add(cid)
        state["checked"].add(cid)
        print(f"Split discovery {index}/{len(pending)} | Case {cid} | Priors Yes({listed[cid]['listed_prior_count']}) | Docs Yes | {monotonic() - started:.1f}s elapsed", flush=True)
        metadata = listed[cid]
        backend = metadata["backend"]
        config = settings["backends"][backend]
        # Comment-only scenarios can reject empty cases with one GET instead
        # of downloading their potentially large priors and detail responses.
        comments = collaboration_snapshot(split_contexts[backend], config, cid) if needs_comments else None
        if needs_comments and not comments:
            continue
        try:
            if cid not in prior_cache:
                prior_body = get_json(split_contexts[backend], config["priors_endpoint"].format(case_id=cid))
                if split_case_missing(prior_body):
                    metadata["listed_prior_count"] = 0
                    continue
                prior_cache[cid] = prior_snapshot(prior_body, config["priors_contract"])
            priors = prior_cache[cid]
        except DuplicateResourceError as exc:
            rejected.append(dict(metadata, reason=str(exc)))
            print(f"Rejected split candidate {cid}: {exc}; checking next case")
            continue
        inspected.append(dict(metadata, selectable_prior_count=len(priors)))
        metadata["listed_prior_count"] = len(priors)
        if len(priors) < minimum_priors:
            if priors:
                state["checked"].discard(cid)  # Still usable by single-prior scenarios.
            print(f"Case {cid}: insufficient selectable priors; next case", flush=True)
            continue
        if needs_scans and sum(bool(study["scan"]) for study in priors.values()) < minimum_priors:
            state["checked"].discard(cid)  # Other scenarios may not require scans.
            print(f"Case {cid}: required prior scans unavailable; next case", flush=True)
            continue
        body = get_json(split_contexts[backend], config["detail_endpoint"].format(case_id=cid), config["detail_params"])
        if split_case_missing(body):
            metadata["listed_prior_count"] = 0
            continue
        try:
            detail = snapshot(body, config["detail_contract"], cid)
        except DuplicateResourceError as exc:
            rejected.append(dict(metadata, reason=str(exc)))
            print(f"Rejected split candidate {cid}: {exc}; checking next case")
            continue
        assert len(detail) == 1, "Expected one current study per source case"
        study_rows = field(body, config["detail_contract"]["studies_path"])
        statuses = {field(row, config["detail_contract"]["status_path"]) for row in study_rows}
        if statuses != {metadata["source_status"]}:
            allowed = {item.get("expected_status") or item.get("unassigned_status")
                       for item in selection["case_sources"]}
            if not reuse or len(statuses) != 1 or not statuses <= allowed:
                continue
            metadata["source_status"] = next(iter(statuses))
        assert all(str(field(row, source["center_field"])) == str(selection["img_center_id"]) for row in study_rows), "Candidate belongs to a different IC"
        # Some account dashboards return the current study in priors[]. It is
        # never a split candidate, even when the endpoint includes it.
        priors = {sid: study for sid, study in priors.items() if sid not in detail}
        metadata["listed_prior_count"] = len(priors)
        if not priors:
            continue
        if comments is None:
            comments = collaboration_snapshot(split_contexts[backend], config, cid)
        candidate = dict(metadata, priors=priors, collaboration=comments,
                         attachments=next(iter(detail.values()))["attachment"])
        candidates.append(candidate)
        state["candidates"].append(candidate)
        if not selection.get("plan_file") and selected <= set(allocate_random(candidates, selected, selection, preferred_ids)):
            break
    scenarios = (load_selection_plan(selection["plan_file"], candidates, selected, selection) if selection.get("plan_file")
                 else allocate_random(candidates, selected, selection, preferred_ids))
    cursors = state.get("worklist_cursors", {})
    if (not selected <= set(scenarios) and not selection.get("plan_file")
            and len(state["checked"]) < limit
            and any(cursor["offset"] < cursor["end"] for cursor in cursors.values())):
        # Fetch another small page only after the current shortlist cannot form
        # a pair. Preserve the original deadline and all reads from this scenario.
        more, counts = candidate_worklists(settings, split_contexts, cursors)
        listed.update(more)
        for name, values in counts.items():
            previous = dashboard_counts.setdefault(name, {})
            for key, value in values.items():
                previous[key] = previous.get(key, 0) + value
        return discover_selection(settings, split_contexts, request, selected, state, excluded_ids,
                                  _deadline=deadline)
    summary = {"mode": "random", "seed": selection.get("seed"), "eligible_worklist_cases": len(ids),
               "dashboard_counts": dashboard_counts,
               "rejected_candidates": rejected,
               "inspected_cases": inspected, "cases_with_selectable_priors": len(candidates),
               "cases_with_collaboration": sum(bool(candidate["collaboration"]) for candidate in candidates),
               "candidate_limit": limit,
               "scenarios": scenarios, "not_allocated": sorted(selected - set(scenarios))}
    print(f"Random split selection: {len(ids)} prior-positive Unassigned/RTA cases; {len(candidates)} confirmed with selectable priors; {monotonic() - started:.1f}s elapsed", flush=True)
    for name, scenario in scenarios.items():
        for backend in ("php", "csharp"):
            data = scenario[backend]
            print(f"{name} | {backend.upper()} | Case {data['case_id']} | Studies: {', '.join(data['study_ids'])}")
    return summary


def selected_scenarios(request):
    return {item.callspec.params["scenario_id"] for item in request.session.items
            if item.path.name == "test_ICmodules_API.py" and item.name.startswith("test_SPLIT_")}


def scope_contexts(contexts, scope):
    assert all(f"{scope}:{name}" in contexts for name in ("php", "csharp")), "Set BEARER_TOKEN in .env"
    return {name: contexts[f"{scope}:{name}"] for name in ("php", "csharp")}


@pytest.fixture(scope="module")
def split_discovery_state():
    return {"scopes": {}, "used": set()}


@pytest.fixture
def split_selection(split_settings, split_contexts, request, split_discovery_state):
    """Discover only this scenario, then let pytest execute its pair immediately."""
    name = request.node.callspec.params["scenario_id"]
    scope = next((scope for scope, values in split_settings.get("data_scopes", {}).items()
                  if name in values["scenarios"]), "default")
    settings = split_settings if scope == "default" else split_case_scope(split_settings, scope)
    contexts = split_contexts if scope == "default" else scope_contexts(split_contexts, scope)
    state = split_discovery_state["scopes"].setdefault(scope, {})
    reuse = settings["selection"].get("reuse_source_cases", True) and not settings["selection"].get("plan_file")
    try:
        summary = discover_selection(settings, contexts, request, {name}, state,
                                     set() if reuse else split_discovery_state["used"])
    except SplitDiscoveryTimeout as exc:
        seconds = settings["selection"].get("discovery_timeout_seconds", 20)
        pytest.fail(
            f"{name} | {scope} | {exc}; discovery budget={seconds}s. "
            "No split POST was sent for this scenario. Configure a prepared case pair "
            "or review the discovery timeout in input_data.py.", pytrace=False,
        )
    scenario = summary["scenarios"].get(name)
    if scenario:
        ids = {identifier(scenario[backend]["case_id"]) for backend in ("php", "csharp")}
        assert len(ids) == 2, "PHP and C# must use different source cases within each test"
        if not reuse:
            assert ids.isdisjoint(split_discovery_state["used"]), "Split source cases must be unused"
        state["preferred_ids"] = [identifier(scenario[backend]["case_id"]) for backend in ("php", "csharp")]
        split_discovery_state["used"].update(ids)
        print(f"{name} | {'Reusable' if reuse else 'Fresh'} pair ready; running this scenario now", flush=True)
    return {"scenarios": summary["scenarios"], "scope_summaries": {scope: summary}}


def assert_prior_split(source_before, source_after, selected_priors, destinations, flags):
    """The UI creates cases from priors; the original current study is retained."""
    assert_expected_response(source_after, source_before, label=lambda: ("Original case study/resources changed during prior split"))
    actual = {}
    for destination in destinations:
        assert len(destination) == 1, "Expected one current study per split destination case"
        assert not set(actual).intersection(destination), "Duplicate split destination study"
        actual.update(destination)
    assert_expected_response(set(actual), set(selected_priors), label=lambda: ("New cases do not contain exactly the selected prior studies"))
    attachments = next(iter(source_before.values()))["attachment"]
    for sid in selected_priors:
        # series[] describes the selected StudyId's existing DICOM data, not a
        # case-level copy list. Splitting that study must not erase its series,
        # including when the UI sends Scan=false. Exact equality also rejects
        # unwanted source-study series and changed image counts.
        assert_expected_response(actual[sid]["scan"], selected_priors[sid]["scan"], label=lambda: ("Selected prior DICOM series/image counts changed or unrelated series were copied"))
        expected_attachments = attachments if flags["attachment"] else []
        assert_expected_response(actual[sid]["attachment"], expected_attachments, label=lambda: ("Split attachments differ from Attachment option"))
    return len(actual)


def assert_collaboration_split(before, after, destinations, enabled):
    assert_expected_response(after, before, label=lambda: ("Original case collaboration changed"))
    expected = before if enabled else []
    for actual in destinations:
        assert_expected_response(actual, expected, label=lambda: ("Split comments differ from Collaboration option"))


class PriorSplitRunner(SplitRunner):
    def __init__(self, name, selection, settings, contexts, page, extras, record_property, select_only):
        for scope, values in settings.get("data_scopes", {}).items():
            if name in values["scenarios"]:
                settings, contexts = split_case_scope(settings, scope), scope_contexts(contexts, scope)
                selection = selection.get("scope_summaries", {}).get(scope, selection)
                break
        else:
            selection = selection.get("scope_summaries", {}).get("default", selection)
        self.selection, self.select_only = selection, select_only
        self.detail_metadata, self.prior_metadata = {}, {}
        super().__init__(name, selection["scenarios"].get(name), settings, contexts, page, extras, record_property)
        self.dialogs = SplitDialogEvidence(page, settings["ui"], extras, record_property, name)

    def read_priors(self, backend, cid):
        config = self.settings["backends"][backend]
        body = self.fetch(backend, "before-priors", config["priors_endpoint"].format(case_id=cid))
        self.prior_metadata[backend] = {
            identifier(field(row, config["priors_contract"]["study_id_path"])):
                [field(row, path) for path in config["study_metadata_paths"]]
            for row in field(body, config["priors_contract"]["studies_path"])}
        return prior_snapshot(body, config["priors_contract"])

    def run(self):
        self.record_property("expected_result", SPLIT_EXPECTED_RESULTS.get(self.name,
            "Selected prior studies/DICOM retained in new Unassigned cases; attachment/comment copies match flags; source retained"))
        if self.scenario is None:
            rule = scenario_rule(self.settings["selection"], self.name)
            requirements = ", ".join(rule.get("requires", [])) or "selectable priors/resources"
            status = rule.get("source_status", "Unassigned/RTA")
            checked = self.selection.get("cases_with_selectable_priors", 0)
            positive = self.selection.get("cases_with_collaboration", 0)
            available = self.selection.get("eligible_worklist_cases", 0)
            pytest.skip(f"{self.name}: insufficient distinct equivalent {status} cases with existing {requirements}; "
                        f"{checked} candidates confirmed from {available} prior-positive dashboard cases; "
                        f"{positive} confirmed candidates have collaboration comments. "
                        "Provide existing comment-bearing cases or increase SPLIT_MAX_CANDIDATES if discovery was limited.")
        if not self.scenario["flags"]["scan"]:
            self.record_property("scan_verification", "Scan=false UI/request verified; selected study DICOM series retained exactly. Separate scan-copy exclusion contract is not available.")
            print("Scan=false: verifying unchanged selected-study DICOM series, not an empty series array; separate scan-copy exclusion is not inferred.")
        before, priors, comments = {}, {}, {}
        for backend in ("php", "csharp"):
            data = self.scenario[backend]
            count = len(data["study_ids"])
            assert count >= 2 if self.name == "POS-03" else count == 1, "Incorrect selected study count for scenario"
            before[backend] = self.read(backend, data["case_id"], "before-source")
            priors[backend] = self.read_priors(backend, data["case_id"])
            priors[backend] = {sid: study for sid, study in priors[backend].items() if sid not in before[backend]}
            comments[backend] = collaboration_snapshot(self.contexts[backend], self.settings["backends"][backend], data["case_id"])
            assert set(data["study_ids"]) <= set(priors[backend]), "Selected priors are no longer available"
            assert set(before[backend]).isdisjoint(data["study_ids"]), "Select prior studies, not the current study"
            candidate = dict(data, priors=priors[backend], attachments=next(iter(before[backend].values()))["attachment"],
                             collaboration=comments[backend])
            assert eligible_option(candidate, data["study_ids"], self.name, self.settings["selection"]), "Selected case no longer meets scenario resource/status requirements"
            if self.name == "POS-04":
                assert self.scenario["flags"]["scan"] and all(priors[backend][sid]["scan"] for sid in data["study_ids"]), "POS-04 needs scan=true and actual prior scans"
            if self.name == "POS-05":
                assert self.scenario["flags"]["attachment"] and next(iter(before[backend].values()))["attachment"], "POS-05 needs attachment=true and actual source attachments"
        def signature(backend):
            return (len(priors[backend]), len(next(iter(before[backend].values()))["attachment"]), len(comments[backend]),
                    Counter(len(priors[backend][sid]["scan"]) for sid in self.scenario[backend]["study_ids"]))
        assert_expected_response(signature("php"), signature("csharp"), label=lambda: ("Selected cases are no longer equivalent"))
        if self.select_only:
            for backend in ("php", "csharp"):
                self.dialogs.prepare(backend, self.scenario[backend], self.scenario["flags"])
            self.record_property("actual_status_code", "GET=200; POST not executed")
            pytest.skip("Selection-only run: real Split Case dialog checkboxes captured; no split POST executed")
        flags, counts = self.scenario["flags"], []
        source = self.settings["selection"]["case_source"]
        study_field = self.settings["selection"]["study_id_field"]
        for backend in ("php", "csharp"):
            config, data = self.settings["backends"][backend], self.scenario[backend]
            previous_ids = {identifier(field(row, source["id_field"])) for row in worklist(self.settings, self.contexts)}
            controls = self.dialogs.prepare(backend, data, flags, keep_open=True)
            payload = payload_from_controls(config["payload_fields"], controls)
            ui_config = self.settings["backends"]["php"]
            ui_endpoint = ui_config["endpoint"].format(case_id=data["case_id"])
            ui_payload = payload_from_controls(ui_config["payload_fields"], controls)
            body = self.dialogs.submit(ui_endpoint, ui_payload, lambda fulfill: self.fetch(
                backend, "split-response", config["endpoint"].format(case_id=data["case_id"]), payload,
                response_callback=fulfill))
            success(body, config["response_contract"])
            self.dialogs.capture_success(backend, data)
            # The deployed UI only consumes response.error. Identify persisted
            # new cases by the exact selected study IDs, excluding all old IDs.
            current = worklist(self.settings, self.contexts)
            selected_ids = set(data["study_ids"])
            rows = [row for row in current if identifier(field(row, source["id_field"])) not in previous_ids
                    and identifier(field(row, study_field)) in selected_ids]
            ids = list(dict.fromkeys(identifier(field(row, source["id_field"])) for row in rows))
            assert len(ids) == len(selected_ids), "New Unassigned case count differs from selected prior count"
            after = self.read(backend, data["case_id"], "after-source")
            destinations = [self.read(backend, cid, f"after-destination-{i}") for i, cid in enumerate(ids)]
            selected = {sid: priors[backend][sid] for sid in selected_ids}
            counts.append(assert_prior_split(before[backend], after, selected, destinations, flags))
            assert_expected_response(self.detail_metadata[(backend, str(data["case_id"]), "after-source")], self.detail_metadata[(backend, str(data["case_id"]), "before-source")], label=lambda: ("Original study metadata changed"))
            for i, cid in enumerate(ids):
                actual_metadata = self.detail_metadata[(backend, str(cid), f"after-destination-{i}")]
                assert_expected_response(actual_metadata, {sid: self.prior_metadata[backend][sid] for sid in actual_metadata}, label=lambda: ("Split study description/date differ from selected prior"))
            after_comments = collaboration_snapshot(self.contexts[backend], config, data["case_id"])
            destination_comments = [collaboration_snapshot(self.contexts[backend], config, cid) for cid in ids]
            assert_collaboration_split(comments[backend], after_comments, destination_comments, flags["collaboration"])
            case_numbers = {int(identifier(field(row, source["id_field"]))):
                            identifier(field(row, self.settings["selection"]["case_number_field"])) for row in rows}
            self.dialogs.capture_created_cases(backend, ids, case_numbers)
            self.record_property(f"{backend}_new_case_ids", ", ".join(ids))
            print(f"{self.name} | {backend.upper()} | verified {counts[-1]} new split cases: {ids}")
        assert_expected_response(counts[0], counts[1], label=lambda: ("PHP/C# split study counts differ"))
        assert_split_response_comparison(self.name, self.split_responses, self.settings)


# Split UI login and evidence

def payload_from_controls(fields, rows):
    root, study, scan, attachment, collaboration = fields
    return {root: [{study: row["study_id"], scan: row["scan"], attachment: row["attachment"],
                   collaboration: row["collaboration"]} for row in rows]}


class SplitRequestRelay:
    """Forward one UI submission and return the real backend response to the app."""
    def __init__(self, expected_payload, send):
        self.expected_payload, self.send = expected_payload, send
        self.attempted, self.bodies, self.errors = False, [], []
        self.done = False

    def __call__(self, route):
        fulfilled = False
        primary = not self.attempted

        def fulfill(response):
            nonlocal fulfilled
            route.fulfill(response=response)
            fulfilled = True

        try:
            assert not self.attempted, "Duplicate UI split request blocked; no second POST sent"
            self.attempted = True
            assert_expected_response(route.request.method, "POST", label=lambda: ("Expected a split POST"))
            assert_expected_response(route.request.post_data_json, self.expected_payload, label=lambda: ("Submitted UI checkboxes differ from the verified selections"))
            self.bodies.append(self.send(fulfill))
        except (Exception, pytest.fail.Exception) as exc:
            self.errors.append(exc)
            if not fulfilled:
                route.abort()
        finally:
            if primary:
                self.done = True

    def wait_for_completion(self, page, timeout_ms):
        # Browser response events may fire while the API body's validation is
        # still pending in the route callback. Pump Playwright until it finishes.
        deadline = monotonic() + timeout_ms / 1000
        while not self.done:
            assert monotonic() < deadline, "Split response validation callback did not finish; POST was not retried"
            page.wait_for_timeout(25)


@pytest.fixture(scope="module")
def split_ui_auth_cache():
    # Keep credentials/cookies in memory only, while isolating each renderer.
    return {}


def save_split_ui_auth(context, page, cache):
    """Save the current account's session, including changes made during a test."""
    session = page.evaluate("""() => ({
        origin: window.location.origin,
        items: Object.fromEntries(Object.entries(window.sessionStorage)),
        local: Object.entries(window.localStorage).map(([name, value]) => ({name, value}))
    })""")
    if session["origin"] != BASE_URL.rstrip("/") or not page.url.startswith(BASE_URL + "/web/#/"):
        return
    if page.url.split("/web/#/", 1)[1].split("?", 1)[0].strip("/") in ("", "login"):
        return
    # storage_state() visits every origin, including slow embedded third-party
    # pages. UI authentication only needs this origin's storage and the cookies.
    storage = {"cookies": context.cookies(),
               "origins": [{"origin": session["origin"], "localStorage": session.pop("local")}]}
    cache.update(storage_state=storage, session_storage=session)


@pytest.fixture
def split_ui_page(browser, browser_context_args, split_ui_auth_cache, request, split_settings):
    from ui_login import login_imaging_center
    scenario = request.node.callspec.params["scenario_id"]
    collaboration = split_settings.get("data_scopes", {}).get("collaboration", {})
    scope = "collaboration" if scenario in collaboration.get("scenarios", []) else "default"
    if scope == "collaboration":
        email, password = get_setting("SPLIT_COLLAB_EMAIL", ""), get_setting("SPLIT_COLLAB_PASSWORD", "")
        assert email and password, "Configure SPLIT_COLLAB_EMAIL and SPLIT_COLLAB_PASSWORD for collaboration UI evidence"
    else:
        email, password = IC_EMAIL, IC_PASSWORD
        assert email and password, "Configure IC_EMAIL and IC_PASSWORD in .env for Split Case UI screenshots"
    # API data scope and UI identity must match; never restore another account.
    split_ui_auth_cache = split_ui_auth_cache.setdefault(scope, {})
    options = dict(browser_context_args)
    if "storage_state" in split_ui_auth_cache:
        options["storage_state"] = split_ui_auth_cache["storage_state"]
    context = browser.new_context(**options)
    page = None
    try:
        session = split_ui_auth_cache.get("session_storage")
        if session:
            # Playwright storage_state omits sessionStorage, which this app
            # needs in addition to cookies/localStorage for authenticated routes.
            context.add_init_script("""(() => {
                const saved = %s;
                if (window.location.origin === saved.origin) {
                    for (const [key, value] of Object.entries(saved.items)) {
                        if (window.sessionStorage.getItem(key) === null) {
                            window.sessionStorage.setItem(key, value);
                        }
                    }
                }
            })();""" % json.dumps(session))
        page = context.new_page()
        page.on("crash", lambda _: print("Split Case browser renderer crashed; the next scenario gets a fresh context.", flush=True))
        restored = False
        if "storage_state" in split_ui_auth_cache:
            try:
                page.goto(BASE_URL + "/web/#/newHomePage", wait_until="commit")
                expect(page.locator("a.tab-padding-left").filter(
                    has_text="Ready to Assign")).to_be_visible(timeout=15000)
                restored = True
            except (PlaywrightError, AssertionError):
                print("Split UI session restore failed; starting a clean login context.", flush=True)
                # The old init script would reinject stale sessionStorage on
                # every navigation. A new context removes scripts and cookies.
                context.close()
                split_ui_auth_cache.clear()
                clean_options = dict(browser_context_args)
                clean_options.pop("storage_state", None)
                context = browser.new_context(**clean_options)
                page = context.new_page()
        if not restored:
            login_imaging_center(page, email=email, password=password)
        save_split_ui_auth(context, page, split_ui_auth_cache)
        yield page
    finally:
        try:
            if page is not None and not page.is_closed():
                save_split_ui_auth(context, page, split_ui_auth_cache)
        except PlaywrightError:
            pass  # A crashed renderer must not mask the original test failure.
        context.close()


class SplitDialogEvidence:
    def __init__(self, page, settings, extras, record_property, scenario):
        self.page, self.settings, self.extras = page, settings, extras
        self.record_property, self.scenario = record_property, scenario

    def capture(self, locator, title, message):
        png = locator.screenshot(timeout=15000)
        encoded = base64.b64encode(png).decode("ascii")
        self.extras.append(html_extras.html(
            f'<section><h3>{escape(title)}</h3><p>{escape(message)}</p>'
            f'<img src="data:image/png;base64,{encoded}" alt="{escape(title, quote=True)}" '
            'style="display:block;max-width:100%;height:auto" /></section>'
        ))

    def close(self):
        modal = self.page.locator(self.settings["modal"])
        if modal.is_visible():
            modal.locator(".modal-header button.close").click()
            expect(modal).to_be_hidden()

    def set_checkbox(self, modal, checkbox, checked):
        if checkbox.is_checked() != checked:
            # The app hides the native checkbox and renders its associated label.
            modal.locator(f'label[for="{checkbox.get_attribute("id")}"]').click()
        expect(checkbox).to_be_checked(checked=checked)

    def prepare(self, backend, data, flags, keep_open=False):
        """Set real controls and return their verified state for the API payload."""
        title = f"{self.scenario} | {backend.upper()} | Split Case selections"
        try:
            self.close()
            tab = self.settings["tabs"][data["source_status"]]
            self.page.goto(self.settings["detail_url"].format(
                case_id=data["case_id"], tab=quote(tab, safe="")), wait_until="domcontentloaded")
            expect(self.page.locator(self.settings["case_root"])).to_be_visible(timeout=NAVIGATION_TIMEOUT)
            self.page.get_by_role("button", name=self.settings["actions_button"], exact=True).click()
            self.page.locator(self.settings["open_split"]).click()
            modal = self.page.locator(self.settings["modal"])
            expect(modal).to_be_visible(timeout=NAVIGATION_TIMEOUT)
            assert data.get("case_number"), "Selected case must include its visible dashboard case number"
            expect(modal.locator(".split-case-table thead th").first).to_have_text(str(data["case_number"]))
            inputs = modal.locator(self.settings["study_checkboxes"])
            expect(inputs.first).to_be_attached(timeout=NAVIGATION_TIMEOUT)
            requested = {str(sid) for sid in data["study_ids"]}
            available = {item.input_value() for item in inputs.all()}
            assert requested <= available, "Requested prior study is missing from the real Split Case dialog"
            self.page.set_viewport_size({"width": 1600, "height": max(1000, min(3000, 600 + inputs.count() * 65))})
            rows = []
            for checkbox in inputs.all():
                sid = checkbox.input_value()
                selected = sid in requested
                self.set_checkbox(modal, checkbox, selected)
                if not selected:
                    continue
                index = checkbox.get_attribute("id")[3:]
                values = {"study_id": sid}
                for kind, prefix in self.settings["copy_prefixes"].items():
                    copy = modal.locator(f'input[id="{prefix}{index}"]')
                    self.set_checkbox(modal, copy, flags[kind])
                    values[kind] = copy.is_checked()
                rows.append(values)
            actual = {checkbox.input_value() for checkbox in inputs.all() if checkbox.is_checked()}
            assert_expected_response(actual, requested, label=lambda: ("UI study selections differ from the API inputs"))
            states = "; ".join(f"{key.title()}: {'checked' if value else 'unchecked'}" for key, value in flags.items())
            message = f"Case # {data['case_number']} (ID {data['case_id']}) | Selected studies: {', '.join(sorted(requested))} | {states}"
            self.capture(modal.locator(".modal-content"), title, message)
            self.record_property(f"{backend}_checkbox_selection", message)
            if not keep_open:
                self.close()
            return rows
        except Exception:
            try:
                self.capture(self.page.locator("body"), title + " — UI verification failed", "Current browser screen at failure")
            except Exception:
                pass
            raise

    def submit(self, ui_endpoint, expected_ui_payload, send):
        """Click the real button; a single chosen-backend request drives the UI."""
        pattern = ui_endpoint + "*"
        relay = SplitRequestRelay(expected_ui_payload, send)
        self.page.route(pattern, relay)
        try:
            try:
                with self.page.expect_response(lambda response: response.url.split("?")[0] == ui_endpoint
                                               and response.request.method == "POST", timeout=NAVIGATION_TIMEOUT) as submitted:
                    self.page.locator(self.settings["modal"]).get_by_role(
                        "button", name=self.settings["submit_button"], exact=True).click()
            except PlaywrightError:
                if relay.attempted:
                    relay.wait_for_completion(self.page, NAVIGATION_TIMEOUT)
                if relay.errors:
                    raise relay.errors[0]
                raise
            relay.wait_for_completion(self.page, NAVIGATION_TIMEOUT)
            if relay.errors:
                raise relay.errors[0]
            assert_browser_response(submitted.value)
            assert len(relay.bodies) == 1, "Expected exactly one split API response"
            return relay.bodies[0]
        finally:
            self.page.unroute(pattern, relay)

    def capture_success(self, backend, data):
        modal = self.page.locator(self.settings["success_modal"])
        expect(modal).to_be_visible(timeout=NAVIGATION_TIMEOUT)
        expect(modal.locator(".modal-body")).to_contain_text(self.settings["success_text"])
        self.capture(modal.locator(".modal-content"),
                     f"{self.scenario} | {backend.upper()} | Split succeeded",
                     f"Source Case # {data['case_number']} (ID {data['case_id']}); the app acknowledged the real split API response.")
        modal.get_by_role("button", name="OK", exact=True).click()
        expect(modal).to_be_hidden()

    def capture_created_cases(self, backend, case_ids, case_numbers):
        owner = self

        class InlineCreatedCaseEvidence(RtaWorklistEvidence):
            def capture(self, filename, title, message):
                owner.capture(owner.page.locator("body"), title, message)

        self.page.set_viewport_size({"width": 1600, "height": 1000})
        evidence = InlineCreatedCaseEvidence(self.page, self.extras, None, self.record_property)
        evidence(self.scenario, backend, "created", [int(cid) for cid in case_ids], case_numbers)


# Split case | IC API row 57 / PlatformWorkspace API row 2 | Unassigned
@pytest.mark.parametrize("scenario_id", SPLIT_SCENARIOS)
def test_SPLIT_case(scenario_id, split_runner):
    """Compare PHP/C# split effects using fresh configured equivalent cases."""
    split_runner.run()


# Case instruction | IC API rows 46/50 | PlatformWorkspace API row 75 | Unassigned
@pytest.fixture(scope="module")
def instruction_settings():
    return load_case_instruction_config()


@pytest.fixture(scope="module")
def instruction_cases(instruction_settings, rta_contexts, request):
    selected = {item.callspec.params["instruction_id"] for item in request.session.items
                if item.path == request.node.path and item.name.startswith("test_INS_")
                and item.callspec.params["instruction_id"] not in {"INS_014", "INS_015", "INS_016"}}
    if INSTRUCTION_EXTRA_INPUTS["max_instruction_length"] is None:
        selected.discard("INS_013")
    reserved = {identifier(cid) for spec in INSTRUCTION_EXTRA_INPUTS["restricted_cases"].values()
                for cid in spec["cases"].values() if cid is not None}
    ids, _ = eligible_case_pool(instruction_settings, rta_contexts, len(selected) * 2, reserved)
    pairs = {}
    for index, name in enumerate(sorted(selected)):
        pair = ids[index * 2:index * 2 + 2]
        if len(pair) == 2:
            pairs[name] = dict(zip(("php", "csharp"), pair))
    print(f"Case instruction: {len(ids)} eligible Unassigned cases; {len(pairs)} independent PHP/C# pairs", flush=True)
    return pairs


def instruction_payload(rows):
    assert isinstance(rows, list) and all(isinstance(row, dict) for row in rows), "Instructions must be an array of objects"
    return {"comments": {"comments": deepcopy(rows)}}


def instruction_rows(value):
    """The case GET stores instructions as either JSON text or an object."""
    if value is None:
        return []
    if isinstance(value, str):
        value = json.loads(value)
    assert isinstance(value, dict) and isinstance(value.get("comments"), list), "Invalid persisted instructions collection"
    rows = value["comments"]
    assert all(isinstance(row, dict) for row in rows), "Invalid persisted instruction row"
    return deepcopy(rows)


def canonical_instruction_rows(rows):
    """Compare author IDs and equivalent ISO timestamps across serializers."""
    normalized = deepcopy(rows)
    for row in normalized:
        value = row.get("UserId")
        if type(value) is int or (isinstance(value, str) and value.isdecimal()):
            row["UserId"] = str(int(value))
        timestamp = row.get("Datetime")
        if isinstance(timestamp, str):
            # Python 3.8 requires 3 or 6 fractional digits; C# may trim to 1/2.
            timestamp = re.sub(r"\.(\d{1,5})(?=Z$|[+-]\d{2}:\d{2}$|$)",
                               lambda match: "." + match.group(1).ljust(6, "0"), timestamp)
            try:
                parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            except ValueError:
                continue
            if parsed.tzinfo is not None:
                row["Datetime"] = parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")
            else:
                # Normalize space/T and fractional precision without assigning
                # a timezone to legacy timestamps that do not specify one.
                row["Datetime"] = parsed.isoformat(timespec="microseconds")
    return json.dumps(normalized, sort_keys=True)


def instruction_snapshot(body, cid, settings):
    success(body, settings["success_contract"])
    contract = settings["detail_contract"]
    rows = field(body, contract["rows_path"])
    assert isinstance(rows, list) and rows, "Instruction case GET returned no study rows"
    collections, guards = [], []
    for row in rows:
        assert_expected_response(identifier(field(row, contract["id_field"])), identifier(cid), label=lambda: ("Instruction GET returned a different case"))
        assert_expected_response(str(field(row, contract["center_field"])), str(settings["img_center_id"]), label=lambda: ("Instruction case belongs to another IC"))
        assert_expected_response(field(row, contract["status_field"]), settings["case_source"]["unassigned_status"], label=lambda: ("Instruction case is no longer Unassigned"))
        collections.append(instruction_rows(field(row, contract["instructions_field"])))
        guards.append({key: field(row, contract[key]) for key in ("id_field", "center_field", "status_field", "study_field")})
    first = canonical_instruction_rows(collections[0])
    assert all(canonical_instruction_rows(rows) == first for rows in collections), "Study rows disagree about case instructions"
    return {"instructions": collections[0], "guard": sorted(json.dumps(row, sort_keys=True) for row in guards)}


def assert_instruction_state(actual, expected, guard, context=""):
    assert_expected_response(actual["guard"], guard, label=lambda: (f"{context} Instruction update changed case/study identity, IC or status"))
    assert_expected_response(canonical_instruction_rows(actual["instructions"]), canonical_instruction_rows(expected), label=lambda: (f"{context} Persisted instructions differ from expected data"))


def instruction_response_outcome(status, body, settings, invalid=False):
    contract = settings["success_contract"]
    if not invalid:
        assert status == contract["status_code"], f"Instruction API expected HTTP {contract['status_code']}, got {status}"
        success(body, contract)
        return {"status": status, "error": field(body, contract["error_path"]), "rejected": False}
    # Compare observed validation behavior without inventing a specific HTTP
    # validation code. Auth, routing, timeout and rate-limit errors are not proof.
    if status == contract["status_code"]:
        error = field(body, contract["error_path"])
        assert type(error) is int and error != contract["error_value"], "Invalid instruction was accepted as business success"
    else:
        assert 400 <= status < 500 and status not in (401, 403, 404, 405, 408, 429), f"HTTP {status} does not establish instruction validation"
        envelope = body.get("response", {}) if isinstance(body, dict) else {}
        error = envelope.get("error") if isinstance(envelope, dict) else None
        if error is not None:
            assert type(error) is int and error != contract["error_value"], "Validation response reports business success"
    return {"status": status, "error": error, "rejected": True}


def instruction_records(settings, texts, show, timestamp):
    assert type(show) is bool, "Instruction Show must be a Boolean"
    return [dict(deepcopy(settings["author"]), Datetime=timestamp, Show=show, Instruction=text) for text in texts]


def record_instruction_data(name, backend, cid, phase, value, record_property, extras=None):
    """Show exactly what was submitted or read back, including missing/null fields."""
    details = redact_sensitive_text(json.dumps(value, ensure_ascii=False, indent=2))
    title = f"{name} | {backend.upper()} | Case {cid} | {phase.replace('_', ' ')}"
    print(f"{title}:\n{details}", flush=True)
    record_property(f"{backend}_{phase}", details)
    if extras is not None:
        extras.append(html_extras.html(
            f"<section><h3>{escape(title)}</h3><pre>{escape(details)}</pre></section>"
        ))


def run_instruction_case(name, pair, settings, contexts, record_property, extras=None, evidence=None):
    scenario = settings["scenarios"][name]
    record_property("expected_result", "Equivalent PHP/C# instruction outcome and persisted data; submitted state retained")
    record_property("expected_status", "Equivalent validation rejection" if scenario.get("invalid") else settings["success_contract"]["status_code"])
    original, outcomes = {}, {}
    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    desired = instruction_records(settings, scenario["texts"], scenario.get("show", True), timestamp)
    baseline = instruction_records(settings, ["Instruction seeded for delete verification"], True, timestamp) if scenario.get("seed_existing") else []

    def send(backend, phase, rows=None):
        cid = pair[backend]
        method = "GET" if rows is None else "PUT"
        url = (settings["detail_endpoint"] if method == "GET" else settings["backends"][backend]["endpoint"]).format(case_id=cid)
        options = {"params": settings["detail_params"]} if method == "GET" else {"data": instruction_payload(rows)}
        if method == "PUT":
            record_instruction_data(name, backend, cid, phase.replace("-", "_") + "_input_payload",
                                    options["data"], record_property, extras)
        started = monotonic()
        try:
            response = checked_api_call(contexts[backend].fetch,url, allow_business_errors=True, method=method, max_redirects=0, timeout=settings["timeout_ms"], **options)
        except PlaywrightError:
            pytest.fail(f"{name} | {backend} | {phase}: instruction request failed; check network/authentication", pytrace=False)
        elapsed = round(monotonic() - started, 3)
        record_property(f"{backend}_{phase}_duration_seconds", elapsed)
        print(f"{name} | {backend.upper()} | {phase} | Case {cid} | {method} | HTTP {response.status} | {elapsed}s", flush=True)
        if phase == "instruction-response":
            details = response_details(response)
            record_property(f"{backend}_status_code", response.status)
            record_property(f"{backend}_instruction_response", details)
            print(f"{name} | {backend.upper()} | Response: {details}", flush=True)
            if extras is not None:
                extras.append(html_extras.html(f'<section><h3>{escape(name)} | {backend.upper()} | Case instruction</h3>'
                    f'<p>Case {cid} | HTTP {response.status} | {elapsed}s</p><pre>{escape(details)}</pre></section>'))
        assert "json" in response.headers.get("content-type", "").lower(), (
            f"{name} | {backend.upper()} | {phase} | Case {cid} | {method}: "
            f"instruction API returned non-JSON HTTP {response.status}; response={response_details(response)}"
        )
        body = response.json()
        if phase == "instruction-response":
            envelope = body.get("response", {}) if isinstance(body, dict) else {}
            message = envelope.get("message") if isinstance(envelope, dict) else None
            record_property(f"{backend}_response_message", message)
            print(f"{name} | {backend.upper()} | Response message: {message}", flush=True)
        if method == "GET":
            try:
                instruction_response_outcome(response.status, body, settings)
                snapshot = instruction_snapshot(body, cid, settings)
                record_instruction_data(name, backend, cid, phase + "_saved_instructions",
                                        snapshot["instructions"], record_property, extras)
                return snapshot
            except AssertionError as exc:
                details = response_details(response)
                context = f"{name} | {backend.upper()} | {phase} | Case {cid} | GET | HTTP {response.status}"
                record_property(f"{backend}_{phase}_failure_response", details)
                print(f"{context} | Response: {details}", flush=True)
                if extras is not None:
                    extras.append(html_extras.html(
                        f"<section><h3>{escape(context)}</h3>"
                        f"<p>{escape(str(exc))}</p><pre>{escape(details)}</pre></section>"
                    ))
                pytest.fail(f"{context}: {exc}; response={details}", pytrace=False)
        return response.status, body

    # Read both independent cases before the first write.
    for backend in ("php", "csharp"):
        original[backend] = send(backend, "before")
    observations = {}
    for backend in ("php", "csharp"):
        if original[backend]["instructions"] != baseline:
            status, body = send(backend, "prepare", baseline)
            instruction_response_outcome(status, body, settings)
            assert_instruction_state(send(backend, "prepared"), baseline, original[backend]["guard"])
        status, body = send(backend, "instruction-response", desired)
        observed = f"{backend.upper()}={status}"
        record_property("actual_status_code", "; ".join([f"{key.upper()}={value[0]}" for key, value in observations.items()] + [observed]))
        # Capture both backends before validating, including a rejection or
        # unexpected acceptance, so the report contains both real responses.
        observations[backend] = (status, body, send(backend, "after"))
    for backend, (status, body, after) in observations.items():
        expected = baseline if scenario.get("invalid") else desired
        matches = canonical_instruction_rows(after["instructions"]) == canonical_instruction_rows(expected)
        record_property(f"{backend}_instruction_state_matches", matches)
        print(f"{name} | {backend.upper()} | Persisted instruction state matches expectation: {matches}", flush=True)
        if extras is not None:
            actual_json = json.dumps(after["instructions"], ensure_ascii=False, indent=2)
            extras.append(html_extras.html(f'<section><h3>{escape(name)} | {backend.upper()} | Persisted instructions</h3>'
                f'<p>Matches expectation: {matches}</p><pre>{escape(actual_json)}</pre></section>'))
    evidence_errors = []
    if evidence is not None:
        for backend, (status, body, after) in observations.items():
            try:
                evidence(name, backend, pair[backend], desired, after["instructions"], scenario)
            except (Exception, pytest.fail.Exception) as exc:
                evidence_errors.append(exc)
    for backend, (status, body, after) in observations.items():
        expected = baseline if scenario.get("invalid") else desired
        assert_instruction_state(after, expected, original[backend]["guard"], context=f"{name} | {backend.upper()}:")
        outcomes[backend] = instruction_response_outcome(status, body, settings, invalid=scenario.get("invalid", False))
    assert_expected_response(outcomes["php"], outcomes["csharp"], label=lambda: ("PHP/C# instruction HTTP/business outcomes differ"))
    if evidence_errors:
        raise evidence_errors[0]
    record_property("actual_result", json.dumps({
        backend: dict(outcome, message=observations[backend][1].get("response", {}).get("message"))
        for backend, outcome in outcomes.items()
    }, sort_keys=True, ensure_ascii=False))


@pytest.mark.parametrize("instruction_id", [
    pytest.param(name, id=f"{name}_{scenario['label']}")
    for name, scenario in load_case_instruction_config()["scenarios"].items()
])
def test_INS_case(instruction_id, instruction_settings, instruction_cases, rta_contexts, record_property, extras, instruction_evidence):
    """Compare instruction PUTs and persisted state on independent Unassigned cases."""
    if instruction_id not in instruction_cases:
        pytest.skip(f"{instruction_id} requires two distinct eligible Unassigned cases")
    pair = instruction_cases[instruction_id]
    assert pair["php"] != pair["csharp"], "PHP/C# instruction cases must be independent"
    record_property("instruction_case_ids", json.dumps(pair))
    run_instruction_case(instruction_id, pair, instruction_settings, rta_contexts, record_property, extras, instruction_evidence)


# Additional instruction inputs stay in this test file; config/.env are unchanged.
INSTRUCTION_EXTRA_INPUTS = {
    "text": "Please compare with the prior study before finalizing the report.",
    "max_instruction_length": None,  # Set the documented character limit; do not guess.
    "restricted_cases": {
        "INS_014": {"cases": {"php": None, "csharp": None}, "statuses": (),
                    "scoped_authorization_verified": False},
        "INS_015": {"cases": {"php": None, "csharp": None}, "statuses": ()},
        "INS_016": {"cases": {"php": None, "csharp": None}, "statuses": ()},
    },
}

INSTRUCTION_ADDITIONAL_SCENARIOS = {
    "INS_011": "missing_instruction_field",
    "INS_012": "null_instruction",
    "INS_013": "exceeds_documented_character_limit",
    "INS_014": "other_imaging_center_access_blocked",
    "INS_015": "completed_case_edit_blocked",
    "INS_016": "assigned_or_in_progress_edit_blocked",
    "INS_017": "preserve_existing_when_adding",
    "INS_018": "delete_preserves_unrelated_case_fields",
    "INS_019": "persisted_update_and_real_ui",
    "INS_020": "successful_response_structure",
    "INS_021": "missing_field_response_handling",
    "INS_022": "simultaneous_instruction_additions",
    "INS_023": "mixed_collection_atomicity",
}


def additional_instruction_pair(name, request):
    inputs = INSTRUCTION_EXTRA_INPUTS
    if name == "INS_013":
        limit = inputs["max_instruction_length"]
        if limit is None:
            pytest.skip("INS_013 needs the documented maximum instruction character length")
        assert type(limit) is int and limit > 0, "Maximum character length must be a positive integer"
    if name in inputs["restricted_cases"]:
        spec = inputs["restricted_cases"][name]
        if not all(spec["cases"].values()) or not spec["statuses"]:
            pytest.skip(f"{name} needs two dedicated case IDs and their documented API workflow statuses in this test file")
        if name == "INS_014" and not spec["scoped_authorization_verified"]:
            pytest.skip("INS_014 needs verified IC-scoped writer authorization; a shared UAT token does not establish this")
        pair = {backend: identifier(cid) for backend, cid in spec["cases"].items()}
        configured = [identifier(cid) for item in inputs["restricted_cases"].values()
                      for cid in item["cases"].values() if cid is not None]
        assert len(configured) == len(set(configured)), "Restricted scenarios must use independent case IDs"
    else:
        pairs = request.getfixturevalue("instruction_cases")
        if name not in pairs:
            pytest.skip(f"{name} requires two distinct eligible Unassigned cases")
        pair = pairs[name]
    assert identifier(pair["php"]) != identifier(pair["csharp"]), "PHP/C# cases must be independent"
    return pair


def additional_instruction_request(name, backend, cid, settings, contexts, record_property,
                                   extras, phase, rows=None):
    method = "GET" if rows is None else "PUT"
    endpoint = settings["detail_endpoint"] if method == "GET" else settings["backends"][backend]["endpoint"]
    options = {"params": settings["detail_params"]} if method == "GET" else {"data": instruction_payload(rows)}
    if method == "PUT":
        record_instruction_data(name, backend, cid, phase + "_input_payload",
                                options["data"], record_property, extras)
    started = monotonic()
    try:
        response = checked_api_call(contexts[backend].fetch,endpoint.format(case_id=cid), allow_business_errors=True, method=method,
            max_redirects=0, timeout=settings["timeout_ms"], **options)
    except PlaywrightError:
        pytest.fail(f"{name} | {backend} | {phase}: request failed; no retry was sent", pytrace=False)
    details = redact_sensitive_text(response_details(response))
    title = f"{name} | {backend.upper()} | {phase} | Case {cid} | {method} | HTTP {response.status}"
    print(f"{title} | {monotonic() - started:.2f}s", flush=True)
    record_property(f"{backend}_{phase}_status", response.status)
    if method == "PUT" or response.status != settings["success_contract"]["status_code"]:
        print(f"{title} | API response: {details}", flush=True)
        record_property(f"{backend}_{phase}_response", details)
        extras.append(html_extras.html(f"<section><h3>{escape(title)}</h3><pre>{escape(details)}</pre></section>"))
    assert "json" in response.headers.get("content-type", "").lower(), f"{title}: expected JSON; {details}"
    try:
        return response.status, response.json()
    except ValueError:
        pytest.fail(f"{title}: response was invalid JSON", pytrace=False)


def stable_instruction_case_fields(value):
    """Ignore only the generated viewer access argument, preserving other case data."""
    if isinstance(value, list):
        return [stable_instruction_case_fields(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key == "study_viewer_link" and isinstance(item, str):
            parts = urlsplit(item)
            query = [(name, "<generated>" if name == "arg" else text)
                     for name, text in parse_qsl(parts.query, keep_blank_values=True)]
            result[key] = urlunsplit((parts.scheme, parts.netloc, parts.path,
                                      urlencode(sorted(query)), parts.fragment))
        else:
            result[key] = stable_instruction_case_fields(item)
    return result


def instruction_case_changed_fields(before, after, path="case"):
    if type(before) is not type(after):
        return [path]
    if isinstance(before, dict):
        changed = []
        for key in sorted(before.keys() | after.keys()):
            if key not in before or key not in after:
                changed.append(f"{path}.{key}")
            else:
                changed.extend(instruction_case_changed_fields(before[key], after[key], f"{path}.{key}"))
        return changed
    if isinstance(before, list):
        if len(before) != len(after):
            return [path + ".length"]
        return [field for index, (left, right) in enumerate(zip(before, after))
                for field in instruction_case_changed_fields(left, right, f"{path}[{index}]")]
    return [] if before == after else [path]


def assert_unrelated_instruction_fields(before, after):
    if before != after:
        paths = instruction_case_changed_fields([json.loads(row) for row in before],
                                               [json.loads(row) for row in after])
        pytest.fail("Unrelated case fields changed: " + ", ".join(paths), pytrace=False)


def assert_optional_instruction_state(actual, expected, guard, context):
    """An omitted optional Instruction may persist as absent or explicit null."""
    normalized_actual, normalized_expected = deepcopy(actual), deepcopy(expected)
    if len(normalized_actual["instructions"]) == len(normalized_expected):
        for saved, sent in zip(normalized_actual["instructions"], normalized_expected):
            if "Instruction" not in sent:
                sent["Instruction"] = None
                saved.setdefault("Instruction", None)
    assert_instruction_state(normalized_actual, normalized_expected, guard, context=context)


def optional_instruction_outcome(status, body, settings):
    success_contract = settings["success_contract"]
    accepted = (status == success_contract["status_code"]
                and type(field(body, success_contract["error_path"])) is int
                and field(body, success_contract["error_path"]) == success_contract["error_value"])
    return instruction_response_outcome(status, body, settings, invalid=not accepted)


def additional_instruction_snapshot(body, cid, settings, name):
    """Validate the requested workflow and retain all unrelated study/case fields."""
    contract = settings["detail_contract"]
    rows = field(body, contract["rows_path"])
    assert isinstance(rows, list) and rows, "Case GET must include study rows"
    scoped = deepcopy(settings)
    center = field(rows[0], contract["center_field"])
    status = field(rows[0], contract["status_field"])
    if name in INSTRUCTION_EXTRA_INPUTS["restricted_cases"]:
        spec = INSTRUCTION_EXTRA_INPUTS["restricted_cases"][name]
        assert status in spec["statuses"], f"{name}: case is not in the required documented workflow state"
        if name == "INS_014":
            assert str(center) != str(settings["img_center_id"]), "INS_014 needs a case belonging to another IC"
        else:
            assert_expected_response(str(center), str(settings["img_center_id"]), label=lambda: ("Restricted-state case belongs to another IC"))
        scoped["img_center_id"] = center
        scoped["case_source"]["unassigned_status"] = status
    snapshot = instruction_snapshot(body, cid, scoped)
    unrelated = deepcopy(rows)
    for row in unrelated:
        row.pop(contract["instructions_field"], None)
    snapshot["unrelated"] = sorted(json.dumps(stable_instruction_case_fields(row), sort_keys=True) for row in unrelated)
    return snapshot


def instruction_response_schema(value):
    if isinstance(value, dict):
        return {key: instruction_response_schema(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        return sorted({json.dumps(instruction_response_schema(item), sort_keys=True) for item in value})
    return type(value).__name__


def assert_additional_instruction_rejection(status, body, settings, name):
    if name in {"INS_014", "INS_015", "INS_016"} and status in (403, 409, 422):
        envelope = body.get("response", {}) if isinstance(body, dict) else {}
        if "error" in envelope:
            assert type(envelope["error"]) is int and envelope["error"] != 0, "Blocked operation reports success"
        return {"status": status, "error": envelope.get("error"), "rejected": True}
    return instruction_response_outcome(status, body, settings, invalid=True)


def concurrent_instruction_updates(name, backend, cid, payloads, settings):
    """Separate HTTP sessions send genuinely overlapping writes to one backend case."""
    barrier = Barrier(2)
    url = settings["backends"][backend]["endpoint"].format(case_id=cid)
    headers = {"Accept": "application/json", "Authorization": "Bearer " + rta_auth_token(backend)}

    def send(rows):
        # Playwright sync contexts are not thread safe; each worker owns its session.
        with requests.Session() as session:
            barrier.wait(timeout=10)
            response = checked_api_call(session.put,url, json=instruction_payload(rows), headers=headers,
                                   timeout=settings["timeout_ms"] / 1000, allow_redirects=False)
            assert "json" in response.headers.get("content-type", "").lower(), "Concurrent update returned non-JSON"
            return response.status_code, response.json()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(send, rows) for rows in payloads]
            return [future.result() for future in futures]
    except (requests.RequestException, ValueError, AssertionError, BrokenBarrierError):
        pytest.fail(f"{name} | {backend}: concurrent update failed; no retry was sent", pytrace=False)


def concurrent_addition_state(before, after, payloads):
    """Accept intact concurrent collections and report replacement versus merging."""
    assert_expected_response(after["guard"], before["guard"], label=lambda: ("Concurrent addition changed case identity/state"))
    actual = canonical_instruction_rows(after["instructions"])
    if any(actual == canonical_instruction_rows(rows) for rows in payloads):
        return "single_complete_collection"
    additions = [rows[-1] for rows in payloads]
    baseline = before["instructions"]
    if any(actual == canonical_instruction_rows(baseline + rows)
           for rows in (additions, list(reversed(additions)))):
        return "both_additions_retained"
    raise AssertionError("Concurrent additions lost existing entries or persisted partial/corrupted data")


@pytest.mark.parametrize("instruction_id", [
    pytest.param(name, id=f"{name}_{label}")
    for name, label in INSTRUCTION_ADDITIONAL_SCENARIOS.items()
])
def test_INS_additional_case(instruction_id, request, instruction_settings, rta_contexts,
                             record_property, extras, instruction_evidence):
    """INS_011–023: validation, workflow protection, preservation and concurrency."""
    name, settings = instruction_id, instruction_settings
    pair = additional_instruction_pair(name, request)
    record_property("instruction_case_ids", json.dumps(pair))
    record_property("expected_result", INSTRUCTION_ADDITIONAL_SCENARIOS[name])
    optional_input = name in {"INS_011", "INS_012", "INS_021", "INS_023"}
    invalid = name in {"INS_013", "INS_014", "INS_015", "INS_016"}
    expected_status = ("Equivalent acceptance or rejection with consistent saved data" if optional_input
                       else "Equivalent documented rejection" if invalid else "Equivalent success")
    record_property("expected_status", expected_status)

    def send(backend, phase, rows=None):
        return additional_instruction_request(name, backend, pair[backend], settings, rta_contexts,
                                              record_property, extras, phase, rows)

    def read(backend, phase):
        status, body = send(backend, phase)
        try:
            instruction_response_outcome(status, body, settings)
            snapshot = additional_instruction_snapshot(body, pair[backend], settings, name)
        except AssertionError as exc:
            record_instruction_data(name, backend, pair[backend], phase + "_read_error",
                                    {"http_status": status, "response": body.get("response"),
                                     "error": str(exc)}, record_property, extras)
            raise
        record_instruction_data(name, backend, pair[backend], phase + "_saved_instructions",
                                snapshot["instructions"], record_property, extras)
        return snapshot

    # Read and verify both independent cases before issuing the first write.
    before = {backend: read(backend, "before") for backend in ("php", "csharp")}
    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    record = instruction_records(settings, [INSTRUCTION_EXTRA_INPUTS["text"]], True, timestamp)[0]
    observations, submitted = {}, {}
    if name == "INS_018":
        for backend in before:
            if not before[backend]["instructions"]:
                status, body = send(backend, "seed_delete", [record])
                instruction_response_outcome(status, body, settings)
                seeded = read(backend, "seeded")
                assert_instruction_state(seeded, [record], before[backend]["guard"])
                before[backend] = seeded

    for backend in ("php", "csharp"):
        desired = deepcopy(before[backend]["instructions"]) + [deepcopy(record)]
        if name in {"INS_011", "INS_021"}:
            bad = deepcopy(record)
            bad.pop("Instruction")
            desired = [bad]
        elif name == "INS_012":
            desired = [dict(record, Instruction=None)]
        elif name == "INS_013":
            desired = [dict(record, Instruction="A" * (INSTRUCTION_EXTRA_INPUTS["max_instruction_length"] + 1))]
        elif name == "INS_018":
            desired = []
        elif name == "INS_023":
            bad = deepcopy(record)
            bad.pop("Instruction")
            desired = [deepcopy(record), bad]
        submitted[backend] = desired
        if name == "INS_022":
            baseline = deepcopy(before[backend]["instructions"])
            payloads = [baseline + [dict(record, Instruction="Concurrent instruction A")],
                        baseline + [dict(record, Instruction="Concurrent instruction B")]]
            for index, payload in enumerate(payloads, 1):
                record_instruction_data(name, backend, pair[backend], f"concurrent_{index}_input_payload",
                                        instruction_payload(payload), record_property, extras)
            responses = concurrent_instruction_updates(name, backend, pair[backend], payloads, settings)
            for index, (status, body) in enumerate(responses, 1):
                record_instruction_data(name, backend, pair[backend], f"concurrent_{index}_api_response",
                                        {"http_status": status, "body": body}, record_property, extras)
            record_property(f"{backend}_concurrent_responses", redact_sensitive_text(json.dumps(responses)))
            after = read(backend, "after_concurrent")
            storage_outcome = concurrent_addition_state(before[backend], after, payloads)
            outcomes = [instruction_response_outcome(status, body, settings) for status, body in responses]
            record_property(f"{backend}_concurrent_storage", storage_outcome)
            persisted = json.dumps(after["instructions"], ensure_ascii=False, indent=2)
            extras.append(html_extras.html(
                f"<section><h3>{name} | {backend.upper()} | Simultaneous additions</h3>"
                f"<p>{escape(storage_outcome)}</p><pre>{escape(persisted)}</pre></section>"
            ))
            observations[backend] = {
                "outcomes": sorted(outcomes, key=lambda value: json.dumps(value, sort_keys=True)),
                "storage_outcome": storage_outcome,
            }
            continue
        status, body = send(backend, "instruction_response", desired)
        after = read(backend, "after")
        observations[backend] = {"status": status, "body": body, "after": after}
        persisted = json.dumps(after["instructions"], ensure_ascii=False, indent=2)
        record_property(f"{backend}_persisted_instructions", persisted)
        extras.append(html_extras.html(
            f"<section><h3>{name} | {backend.upper()} | Persisted instructions</h3>"
            f"<pre>{escape(persisted)}</pre></section>"
        ))

    if name == "INS_022":
        assert_expected_response(observations["php"], observations["csharp"], label=lambda: ("Concurrent business outcomes differ between PHP/C#"))
        record_property("actual_result", "Simultaneous additions succeeded; PHP/C# persistence behavior is equivalent")
        return

    outcomes = {}
    for backend, observation in observations.items():
        status, body, after = observation["status"], observation["body"], observation["after"]
        if optional_input:
            outcome = optional_instruction_outcome(status, body, settings)
        else:
            outcome = (assert_additional_instruction_rejection(status, body, settings, name) if invalid
                       else instruction_response_outcome(status, body, settings))
        expected = before[backend]["instructions"] if outcome["rejected"] else submitted[backend]
        if optional_input and not outcome["rejected"]:
            assert_optional_instruction_state(after, expected, before[backend]["guard"], context=f"{name} | {backend}:")
            record_property(f"{backend}_input_handling", "Accepted and saved the complete submitted collection")
        else:
            assert_instruction_state(after, expected, before[backend]["guard"], context=f"{name} | {backend}:")
        if outcome["rejected"] or name == "INS_018":
            assert_unrelated_instruction_fields(before[backend]["unrelated"], after["unrelated"])
        outcomes[backend] = outcome
        if name == "INS_019":
            instruction_evidence(name, backend, pair[backend], submitted[backend], after["instructions"], {})
        record_property(f"{backend}_response_schema", json.dumps(instruction_response_schema(body), sort_keys=True))
    assert_expected_response(outcomes["php"], outcomes["csharp"], label=lambda: ("PHP/C# HTTP or business outcomes differ"))
    if name in {"INS_020", "INS_021"}:
        assert_expected_response(instruction_response_schema(observations["php"]["body"]), instruction_response_schema(observations["csharp"]["body"]), label=lambda: ("PHP/C# response field names/types differ"))
    record_property("actual_status_code", "; ".join(f"{backend.upper()}={value['status']}" for backend, value in observations.items()))
    record_property("actual_result", json.dumps(outcomes, sort_keys=True))

def visible_instruction_rows(rows):
    return [row for row in rows if row.get('Show') is True or row.get('InstructionType') == 'System']


def instruction_ui_summary(rows, ui):
    visible = visible_instruction_rows(rows)
    text = (visible[-1].get('Instruction') or '') if visible else ''
    return text[:ui['summary_length']] if text.strip() else ui['empty_text']


def instruction_summary_variants(rows, ui):
    visible = visible_instruction_rows(rows)
    text = (visible[-1].get("Instruction") or "") if visible else ""
    full = text if text.strip() else ui["empty_text"]
    return {" ".join(value.split()) for value in (full, instruction_ui_summary(rows, ui))}


def instruction_summary_pattern(rows, ui):
    alternatives = [r"\s+".join(re.escape(word) for word in text.split())
                    for text in instruction_summary_variants(rows, ui)]
    return re.compile(r"^\s*(?:" + "|".join(sorted(alternatives)) + r")\s*$")


class InstructionCaseEvidence:
    """Capture real case-detail instructions after PUT."""
    def __init__(self, page, settings, extras, record_property):
        self.page, self.settings, self.extras, self.record_property = page, settings, extras, record_property

    def capture(self, title, message, target=None):
        if target is not None:
            png = target.screenshot(animations='disabled', timeout=15000)
        else:
            png = self.page.screenshot(full_page=False, animations='disabled', timeout=15000)
        encoded = base64.b64encode(png).decode('ascii')
        self.extras.append(html_extras.html(
            f'<section><h3>{escape(title)}</h3><p>{escape(message)}</p>'
            f'<img src="data:image/png;base64,{encoded}" alt="{escape(title, quote=True)}" '
            'style="display:block;max-width:100%;height:auto" /></section>'))

    def __call__(self, name, backend, cid, submitted, persisted, scenario):
        page, ui = self.page, self.settings['ui']
        title = f'{name} | {backend.upper()} | Case detail — Case Instruction'
        entered = json.dumps([{'Instruction': row.get('Instruction'), 'Show': row.get('Show')} for row in submitted], ensure_ascii=False)
        message = f'Case ID {cid} | Submitted: {entered}'
        captured = False
        try:
            # Discard the previous heavy case-detail document, retaining this
            # logged-in tab's sessionStorage and requesting fresh case data.
            page.goto('about:blank', wait_until='domcontentloaded', timeout=ui['timeout_ms'])
            with page.expect_response(lambda response: response.request.method == 'GET'
                                      and response.url.split('?')[0].endswith(f'/case/{cid}'), timeout=ui['timeout_ms']) as loaded:
                page.goto(ui['detail_url'].format(case_id=cid), wait_until='commit', timeout=ui['timeout_ms'])
            response = assert_browser_response(loaded.value)
            assert response.status == 200, f'{name} | {backend}: UI case GET returned HTTP {response.status}'
            body = response.json()
            browser_state = instruction_snapshot(body, cid, self.settings)
            assert_expected_response(canonical_instruction_rows(browser_state['instructions']), canonical_instruction_rows(persisted), label=lambda: ('UI case GET differs from verified persisted instructions'))
            case_rows = field(body, self.settings['detail_contract']['rows_path'])
            number = str(case_rows[0]['case_number'])
            expect(page.locator(ui['case_root'])).to_be_visible(timeout=ui['timeout_ms'])
            section = page.locator(ui['case_root']).locator(ui['section'])
            expect(section).to_be_visible(timeout=ui['timeout_ms'])
            summary = section.locator(ui['summary'])
            expect(summary).to_have_text(instruction_summary_pattern(persisted, ui), timeout=ui['timeout_ms'])
            section.scroll_into_view_if_needed()
            # Compare the requested display state, but show the genuine current
            # state for invalid-input cases even when the API accepted them.
            expected = persisted if scenario.get('invalid') else submitted
            matches = ' '.join(summary.inner_text().split()) in instruction_summary_variants(expected, ui)
            comparison = 'persisted state' if scenario.get('invalid') else 'requested display'
            message = f'Case # {number} (ID {cid}) | Submitted: {entered} | UI summary: {summary.inner_text()!r} | Matches {comparison}: {matches}'
            self.capture(title, message, section)
            captured = True
            self.record_property(f'{backend}_instruction_ui', message)
            visible = visible_instruction_rows(persisted)
            if len(visible) > 1:
                # The case-detail summary shows only the latest instruction.
                # The real modal is needed to show every record in INS_004.
                section.locator(ui['open_modal']).click()
                modal = page.locator(ui['modal'])
                expect(modal).to_be_visible(timeout=ui['timeout_ms'])
                expect(modal.locator('#divcaseNo')).to_contain_text(number, timeout=ui['timeout_ms'])
                rows = modal.locator(ui['rows'])
                expect(rows).to_have_count(len(visible), timeout=ui['timeout_ms'])
                texts = rows.locator('td:nth-child(3)')
                expect(texts).to_have_text([(row.get('Instruction') or '') for row in visible], timeout=ui['timeout_ms'])
                self.capture(title + ' — all instructions', message, modal.locator('.modal-content'))
                expected_texts = [(row.get('Instruction') or '') for row in visible_instruction_rows(expected)]
                assert_expected_response([' '.join(text.split()) for text in texts.all_inner_texts()], [' '.join(text.split()) for text in expected_texts], label=lambda: (f'{name} | {backend}: instruction modal differs from submitted text'))
            assert matches, f'{name} | {backend}: case-detail instruction text differs from submitted instruction'
            print(f'{name} | {backend.upper()} | Case-detail instruction screenshot captured', flush=True)
        except (Exception, pytest.fail.Exception):
            if not captured:
                try:
                    self.capture(title + ' — verification failed', message)
                except Exception:
                    pass
            raise


@pytest.fixture
def instruction_evidence(request, instruction_settings, extras, record_property):
    def checkpoint(name, backend, cid, submitted, persisted, scenario):
        print(f'{name} | {backend.upper()} | Opening real case-detail UI for screenshot', flush=True)
        page = request.getfixturevalue('rta_ui_page')
        InstructionCaseEvidence(page, instruction_settings, extras, record_property)(
            name, backend, cid, submitted, persisted, scenario)
    return checkpoint


class RtaWorklistEvidence:
    def __init__(self, page, extras, output_dir, record_property):
        self.page = page
        self.extras = extras
        self.output_dir = output_dir
        self.record_property = record_property

    def __call__(self, scenario, backend, phase, ids, case_numbers):
        assert phase in ("before", "after", "removed", "created"), "Unknown evidence phase"
        label = "Unassigned" if phase in ("before", "removed", "created") else "Ready to Assign"
        title = f"{scenario} | {backend.upper()} | {phase.upper()}: {label}"
        try:
            self.open_worklist(label)
            for cid in ids:
                number = str(case_numbers.get(cid, ""))
                assert number.isdecimal(), f"Case ID {cid}: missing UI case_number from Unassigned API"
                # row-id is the internal API ID; the visible Case # is different.
                # Tab transitions can leave the previous grid mounted underneath
                # its replacement. Scope checks to the newest visible center grid.
                grid = self.page.locator('.ag-center-cols-container:visible').last
                row = grid.locator(f'.ag-row[row-id="{cid}"]:visible')
                # Tab activation can replace the grid after the heading appears.
                # Use the common search and reapply it if that replacement clears it.
                for attempt in range(3):
                    search = self.page.locator("#filter-text-box:visible")
                    search.fill("")
                    search.fill(number)
                    try:
                        if phase == "removed":
                            expect(grid.locator('.ag-row:visible')).to_have_count(0, timeout=15000 if attempt < 2 else NAVIGATION_TIMEOUT)
                        else:
                            expect(row).to_be_visible(timeout=15000 if attempt < 2 else NAVIGATION_TIMEOUT)
                        expect(search).to_have_value(number)
                        heading = "Unassigned Cases" if label == "Unassigned" else label
                        expect(self.page.locator("h5:visible").filter(has_text=re.compile(r"^" + re.escape(heading) + r"$"))).to_be_visible()
                        break
                    except AssertionError:
                        if attempt == 2:
                            raise
                if phase != "removed":
                    expect(row.locator('[col-id="case_number"]')).to_have_text(number)
                    row.scroll_into_view_if_needed()
                else:
                    expect(row).to_have_count(0)
                outcome = "absent from" if phase == "removed" else "present in"
                message = f"Case ID {cid} | Case # {number} verified {outcome} {label} worklist"
                self.capture(f"{scenario}_{backend}_{phase}_{cid}", title, message)
                self.record_property(f"{backend}_{phase}_case_{cid}", f"{label}: Case # {number}")
                print(f"UI evidence: {title} | {message}", flush=True)
        except Exception:
            # Keep an honest current failure image, never reuse a passing image.
            try:
                self.capture(f"{scenario}_{backend}_{phase}_failure", title + " — FAILED", "Worklist verification failed; current browser screen.")
            except Exception:
                pass  # Preserve the original verification failure.
            raise

    def open_worklist(self, label):
        page = self.page
        heading = "Unassigned Cases" if label == "Unassigned" else label
        for attempt in range(2):
            try:
                # Reuse an already loaded dashboard. Reload when leaving case
                # detail or recovering a failed renderer; never retry a POST.
                if attempt or not page.url.endswith("/web/#/newHomePage"):
                    page.goto("about:blank", wait_until="domcontentloaded")
                    page.goto(BASE_URL + "/web/#/newHomePage", wait_until="commit")
                tab = page.locator("a.tab-padding-left:visible").filter(has_text=label)
                tab.click(no_wait_after=True, timeout=15000 if attempt == 0 else NAVIGATION_TIMEOUT)
                expect(page.locator("h5:visible").filter(
                    has_text=re.compile(r"^" + re.escape(heading) + r"$")
                )).to_be_visible(timeout=15000 if attempt == 0 else NAVIGATION_TIMEOUT)
                expect(page.locator("#filter-text-box:visible")).to_be_visible(timeout=NAVIGATION_TIMEOUT)
                expect(page.get_by_text("Loading...", exact=True)).to_be_hidden(timeout=NAVIGATION_TIMEOUT)
                return
            except (PlaywrightError, AssertionError):
                if attempt:
                    raise

    def capture(self, filename, title, message):
        self.output_dir.mkdir(parents=True, exist_ok=True)
        path = self.output_dir / (filename + ".png")
        png = self.page.screenshot(path=str(path), full_page=False, animations="disabled", timeout=15000)
        encoded = base64.b64encode(png).decode("ascii")
        self.extras.append(html_extras.html(
            f"<section><p><strong>{escape(title)}</strong><br>{escape(message)}</p>"
            f'<img src="data:image/png;base64,{encoded}" alt="{escape(title, quote=True)}" '
            'style="display:block;max-width:100%;height:auto" /></section>'
        ))
        print(f"Screenshot saved: {path}", flush=True)


# Attachments
# Add Documents | IC API row 47 | Unassigned | PHP endpoint supplied by the use case.
# Select a case from the configured UAT IC's Unassigned list; writes are never retried.
DOCUMENT_INPUTS = {
    "endpoint": "https://uat.docpanel.com/r4r-marketplace-api/public/index.php/api/v1/case/{case_id}",
    "write_method": "PUT",  # /case/{case_id} rejects POST with HTTP 405.
    "document": {
        "url": "https://s3.amazonaws.com/r4r-dev-files/v0.1/files/558015__CWHSP-ReadingForm-28-20211474.pdf",
        "timestamp": "2026-09-21 08:11:25",
        "name": "CWHSP-ReadingForm-28-20211474.pdf",
        "display_name": "UPLOADED CWHSP-ReadingForm-28-20211474.pdf",
        "type": "",
    },
    "timeout_ms": 30000,
    "rename": {
        # The existing attachment contract identifies a file by its URL.
        "identity_field": "url",
        # Optional independent expected value for an exact display-name check.
        "expected_document_url": None,
        "expected_display_name": None,
        "write_field": "user_display_name",  # User label exposed by case-detail API.
    },
}
# Use the uploaded spreadsheet as a distinct second attachment.
DOCUMENT_INPUTS["second_document"] = dict(
    DOCUMENT_INPUTS["document"],
    url="https://s3.amazonaws.com/r4r-dev-files/v0.1/files/693386__SplitCase.xlsx",
    name="SplitCase.xlsx", display_name="UPLOADED SplitCase.xlsx")

DOCUMENT_SCENARIOS = {
    "DOC_001": "Add one valid PDF attachment",
    "DOC_002": "Add multiple attachments in one request",
    "DOC_003": "Add document to case with existing attachments",
    "DOC_004": "Submit without authentication",
    "DOC_005": "Verify document appears in case-detail API other_attachments",
    "DOC_006": "Verify display_name in case-detail API other_attachments",
    "DOC_007": "Read and verify an existing PDF attachment display name",
    "DOC_008": "Reject an empty attachment display name and retain the original",
    "DOC_009": "Validate supported and unsupported special characters in display names",
    "DOC_010": "Verify attachment display names and metadata remain consistent across GET requests",
    "DOC_011": "Rename one attachment and preserve all other attachments",
    "DOC_012": "Verify renamed attachment through refreshed case-detail API",
    "DOC_013": "Completed case rejects adding an attachment and preserves existing attachments",
    "DOC_014": "Verify Completed attachment restriction and unchanged details through API",
    "DOC_015": "Add attachments in Unassigned, Ready to Assign, Posted and In Progress",
}


class DocumentAPIResponse:
    """Expose case API response accessors used by the attachment assertions."""
    def __init__(self, response):
        self.status = response.status_code
        self.headers = response.headers
        self.request = response.request
        self._response = response

    def body(self):
        return self._response.content

    def json(self):
        return self._response.json()

    def text(self):
        return self._response.text


class DocumentAPIContext:
    """Attachment-only HTTP client backed by requests, without Playwright."""
    def __init__(self, authorized=True):
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        if authorized:
            token = rta_auth_token("php")
            assert token, "Configure BEARER_TOKEN for attachment API tests"
            self.session.headers["Authorization"] = "Bearer " + token

    def fetch(self, url, *, method="GET", params=None, data=None, headers=None,
              timeout=None, max_redirects=0):
        options = {"json": data} if isinstance(data, (dict, list)) else {"data": data}
        self.session.max_redirects = max_redirects or 30
        response = self.session.request(method, url, params=params, headers=headers,
            timeout=(timeout or DOCUMENT_INPUTS["timeout_ms"]) / 1000,
            allow_redirects=max_redirects != 0, **options)
        return DocumentAPIResponse(response)

    def get(self, url, **kwargs):
        return self.fetch(url, method="GET", **kwargs)

    def dispose(self):
        self.session.close()


@pytest.fixture(scope="module")
def document_api_contexts():
    context = DocumentAPIContext()
    try:
        yield {"php": context}
    finally:
        context.dispose()


@pytest.fixture(scope="module")
def document_case_id(instruction_settings, document_api_contexts):
    """Choose a random live Unassigned case using internal IDs from the list API."""
    return discover_document_case(instruction_settings, document_api_contexts)


def discover_document_case(instruction_settings, document_api_contexts, require_pdf=False, minimum_attachments=0,
                           allow_missing=False):
    """Rename scenarios require an existing PDF, including when run by themselves."""
    ids = []
    source = deepcopy(instruction_settings["case_source"])
    params = source.setdefault("params", {})
    if "fetch_sequence" in params:
        params["fetch_sequence"] = "false"
    page_size = min(int(params.get("limit", 100)), 100)
    maximum = int(params.get("limit", 5000))
    start = int(params.get("offset", 0))
    started = monotonic()
    for offset in range(start, start + maximum, page_size):
        params.update(limit=page_size, offset=offset)
        documents = fetch_case_documents(instruction_settings, document_api_contexts, source)
        for body in documents:
            ids.extend(eligible_case_ids(body, instruction_settings))
        if ids or sum(len(json_path(body, source["records_path"])) for body in documents) < page_size:
            break
    ids = list(dict.fromkeys(ids))
    random.shuffle(ids)
    if not ids and allow_missing:
        return None
    assert ids, f"No eligible {source['unassigned_status']} cases found for document tests"
    for cid in ids[:20]:
        response = checked_api_call(document_api_contexts["php"].get,
            DOCUMENT_INPUTS["endpoint"].format(case_id=cid), allow_business_errors=True,
            params=instruction_settings["detail_params"],
            timeout=DOCUMENT_INPUTS["timeout_ms"], max_redirects=0)
        assert response.status == 200, f"Document candidate GET returned HTTP {response.status}"
        body = response.json()
        result = body.get("response", {})
        if result.get("error") == 1 and "case not found" in str(result.get("message", "")).lower():
            continue
        state = document_snapshot(body, cid, instruction_settings)
        if len(state["attachments"]) < minimum_attachments:
            continue
        if require_pdf and not document_pdf_candidates(state["attachments"]):
            continue
        print(f"Documents: selected {source['unassigned_status']} case_id={cid} in {monotonic() - started:.2f}s", flush=True)
        return cid
    if require_pdf or minimum_attachments:
        pytest.skip(f"No eligible case with the required existing attachments in {source['unassigned_status']}")
    if allow_missing:
        return None
    pytest.fail("No live document case found among 20 random Unassigned candidates", pytrace=False)


def document_counter(rows):
    """Compare submitted metadata without depending on list order or server IDs."""
    keys = tuple(DOCUMENT_INPUTS["document"])
    return Counter(json.dumps({key: row.get(key) for key in keys}, sort_keys=True)
                   for row in rows)


def document_metadata_counter(rows):
    """Include IDs, sizes, types and any other server metadata in rename checks."""
    return Counter(json.dumps(row, sort_keys=True) for row in rows)


def document_pdf_candidates(rows):
    """Only select an unambiguous existing PDF identified by the configured key."""
    identity_field = DOCUMENT_INPUTS["rename"]["identity_field"]
    identities = Counter(str(row.get(identity_field)) for row in rows)
    return [row for row in rows
            if isinstance(row.get("name"), str) and row["name"].strip()
            and isinstance(row.get("display_name"), str) and row["display_name"].strip()
            and isinstance(row.get("url"), str)
            and urlsplit(row["url"]).scheme in ("http", "https")
            and Path(urlsplit(row["url"]).path).suffix.lower() == ".pdf"
            and row.get(identity_field) not in (None, "")
            and identities[str(row[identity_field])] == 1]


def document_snapshot(body, cid, settings):
    success(body, settings["success_contract"])
    contract = settings["detail_contract"]
    studies = field(body, contract["rows_path"])
    assert isinstance(studies, list) and studies, "Case GET returned no study rows"
    collections, guards = [], []
    for study in studies:
        assert_expected_response(identifier(field(study, contract["id_field"])), identifier(cid), label=lambda: ("GET returned a different case"))
        assert_expected_response(str(field(study, contract["center_field"])), str(settings["img_center_id"]), label=lambda: ("Case belongs to another IC"))
        assert_expected_response(field(study, contract["status_field"]), settings["case_source"]["unassigned_status"], label="Case is no longer in the requested dashboard status")
        guards.append(json.dumps({key: field(study, contract[key]) for key in
                                  ("id_field", "center_field", "status_field", "study_field")}, sort_keys=True))
        assert "other_attachments" in study, "Case GET is missing other_attachments"
        rows = study["other_attachments"]
        if isinstance(rows, str):
            rows = json.loads(rows)
        if rows is None:
            rows = []
        assert isinstance(rows, list) and all(isinstance(row, dict) for row in rows), "Invalid attachment collection"
        collections.append(deepcopy(rows))
    assert all(document_metadata_counter(rows) == document_metadata_counter(collections[0]) for rows in collections), "Study rows disagree about case attachments"
    return {"attachments": collections[0], "guard": sorted(guards)}


def document_request(context, name, cid, phase, record_property, payload=None,
                     settings=None, raw=False, write_method=None):
    if payload is None:
        method = "GET"
    elif name in ("DOC_006", "DOC_007", "DOC_008", "DOC_009", "DOC_010"):
        raise AssertionError("DOC_006–DOC_010 only verify existing API responses; write requests are disabled")
    else:
        method = write_method or DOCUMENT_INPUTS["write_method"]
    options = {"params": settings["detail_params"]} if method == "GET" else {
        "data": payload, "headers": {"Content-Type": "application/json"}}
    # The existing HTTP capture already records request/response data in the report.
    response = checked_api_call(context.fetch,DOCUMENT_INPUTS["endpoint"].format(case_id=cid), allow_business_errors=True, method=method,
                             max_redirects=0, timeout=DOCUMENT_INPUTS["timeout_ms"], **options)
    details = response_details(response)
    record_property(phase + "_status", response.status)
    record_property(phase + "_response", details)
    try:
        body = response.json()
    except ValueError:
        assert raw, f"{name} | {phase}: expected JSON; HTTP {response.status}; {details}"
        body = None
    return response.status, body


def document_dashboard_settings(settings, dashboard):
    scoped = deepcopy(settings)
    source = scoped["case_source"]
    assert "/imaging_center/unassigned/" in source["url"], "Configure the document dashboard source URL"
    source["url"] = source["url"].replace("/imaging_center/unassigned/", f"/imaging_center/{dashboard}/", 1)
    source["unassigned_status"] = dashboard
    return scoped


def document_additional_scenario(name, settings, contexts, record_property):
    """DOC_011–015 share case discovery, complete readback and reversible writes."""
    context = contexts["php"]

    def read(cid, scoped, phase):
        status, body = document_request(context, name, cid, phase, record_property, settings=scoped)
        assert status == scoped["success_contract"]["status_code"], f"Case GET returned HTTP {status}"
        return document_snapshot(body, cid, scoped)

    def write(cid, scoped, rows, phase, method=None):
        status, body = document_request(context, name, cid, phase, record_property,
            payload={"other_attachments": rows}, settings=scoped, write_method=method)
        record_property("actual_status_code", status)
        return status, body

    def accepted(status, body, scoped):
        assert status == scoped["success_contract"]["status_code"], f"Attachment update returned HTTP {status}"
        success(body, scoped["success_contract"])

    def restore(cid, scoped, before, submitted, phase):
        current = read(cid, scoped, phase + "_cleanup_check")
        if document_metadata_counter(current["attachments"]) == document_metadata_counter(before["attachments"]):
            return
        assert_expected_response(current["guard"], before["guard"], label="Case identity/status changed before cleanup")
        field_name = DOCUMENT_INPUTS["rename"]["write_field"]
        if name in ("DOC_011", "DOC_012"):
            def other_metadata(rows):
                return document_metadata_counter([{key: value for key, value in row.items() if key != field_name} for row in rows])
            assert_expected_response(other_metadata(current["attachments"]), other_metadata(before["attachments"]),
                                     label="Unrelated attachment metadata changed; cannot restore old collection")
        else:
            # The case reader derives display_name from the uploaded filename and
            # enriches the new entry with study metadata. Match the submitted file
            # fields while retaining the full check on all pre-existing entries.
            normalized = deepcopy(submitted)
            normalized[-1]["display_name"] = "UPLOADED " + normalized[-1]["name"]
            assert document_counter(current["attachments"]) in (
                document_counter(submitted), document_counter(normalized)
            ), "Unexpected attachment changes detected before cleanup"
            assert not (document_metadata_counter(before["attachments"]) - document_metadata_counter(current["attachments"])), (
                "Existing attachment metadata changed before cleanup"
            )
        status, body = write(cid, scoped, before["attachments"], phase + "_restore")
        accepted(status, body, scoped)
        restored = read(cid, scoped, phase + "_restored")
        assert_expected_response(restored, before, label="Original attachment collection was not restored")

    if name in ("DOC_011", "DOC_012"):
        cid = discover_document_case(settings, contexts, require_pdf=True, minimum_attachments=2 if name == "DOC_011" else 1)
        record_property("document_case_id", cid)
        before = read(cid, settings, "before_rename")
        target = document_pdf_candidates(before["attachments"])[0]
        submitted = deepcopy(before["attachments"])
        index = before["attachments"].index(target)
        label = "Renamed attachment " + uuid.uuid4().hex[:10] + ".pdf"
        field_name = DOCUMENT_INPUTS["rename"]["write_field"]
        submitted[index][field_name] = label
        try:
            status, body = write(cid, settings, submitted, "rename_one")
            accepted(status, body, settings)
            after = read(cid, settings, "after_rename")
            assert_expected_response(after["guard"], before["guard"], label="Rename changed case identity/status")
            assert_expected_response(document_metadata_counter(after["attachments"]), document_metadata_counter(submitted),
                                     label="Selected label was not updated or another attachment changed")
            selected = [row for row in after["attachments"] if row["url"] == target["url"]]
            assert len(selected) == 1, "Renamed attachment was lost or duplicated"
            assert_expected_response(selected[0][field_name], label)
            if name == "DOC_012":
                refreshed = read(cid, settings, "refreshed_case_detail")
                assert_expected_response(refreshed, after, label="Refreshed case-detail API returned a stale renamed attachment")
            record_property("verified_display_name", label)
        finally:
            restore(cid, settings, before, submitted, "rename")
        return

    dashboards = ("completed",) if name in ("DOC_013", "DOC_014") else ("unassigned", "readytoassign", "posted", "inprogress")
    # Discover all required cases before sending any write requests.
    cases = []
    missing = []
    for dashboard in dashboards:
        scoped = document_dashboard_settings(settings, dashboard)
        cid = discover_document_case(scoped, contexts, allow_missing=name == "DOC_015")
        if cid is None:
            missing.append(dashboard)
            record_property(dashboard + "_selected_case_id", "No eligible case returned by dashboard API")
            continue
        cases.append((dashboard, scoped, cid, read(cid, scoped, dashboard + "_before")))
        record_property(dashboard + "_selected_case_id", cid)
    record_property("selected_dashboard_cases", json.dumps({dashboard: cid for dashboard, _, cid, _ in cases}))
    assert not missing, f"DOC_015 could not fetch an eligible case from: {', '.join(missing)}; all four dashboards were checked"
    for dashboard, scoped, cid, before in cases:
        document = deepcopy(DOCUMENT_INPUTS["document"])
        submitted = deepcopy(before["attachments"]) + [document]
        try:
            if name == "DOC_013":
                # Record the requested POST, but a route-level 405 is not proof of Completed-case validation.
                post_status, _ = write(cid, scoped, submitted, "completed_post", method="POST")
                record_property("completed_post_status", post_status)
                assert_expected_response(read(cid, scoped, "completed_post_readback"), before,
                                         label="POST changed Completed attachments")
            status, body = write(cid, scoped, submitted, dashboard + "_add")
            after = read(cid, scoped, dashboard + "_after")
            assert_expected_response(after["guard"], before["guard"], label="Attachment update changed case identity/status")
            if name in ("DOC_013", "DOC_014"):
                assert_expected_response(after, before, label="Completed case accepted an attachment or changed existing metadata")
                assert status in (200, 400, 403, 409, 422), f"Unrelated routing/server response: HTTP {status}"
                assert isinstance(body, dict) and body, "Expected a Completed-case validation response"
                assert_no_response_errors(body, allow_business_errors=True)
                if status == 200:
                    assert field(body, scoped["success_contract"]["error_path"]) not in _NO_ERROR, "Completed-case update reported success"
                assert re.search(r"complet|status|not allowed|cannot|not permitted|read.?only", json.dumps(body), re.I), (
                    "Rejection message does not establish the Completed-case restriction"
                )
                if name == "DOC_014":
                    refreshed = read(cid, scoped, "completed_refreshed_case_detail")
                    assert_expected_response(refreshed, before,
                        label="Completed attachment restriction did not persist after case-detail API refresh")
                    record_property("actual_result", "Completed attachment addition rejected; existing attachments unchanged across API reads")
            else:
                accepted(status, body, scoped)
                assert_expected_response(document_counter(after["attachments"]), document_counter(submitted),
                                         label=f"{dashboard}: attachment missing, duplicated or stored incorrectly")
                assert not (document_metadata_counter(before["attachments"]) - document_metadata_counter(after["attachments"])), (
                    f"{dashboard}: existing attachments changed"
                )
            record_property(dashboard + "_verified_case_id", cid)
        finally:
            restore(cid, scoped, before, submitted, dashboard)


@pytest.mark.parametrize("document_id", [
    pytest.param(
        name,
        id=f"{name}_{label.replace(' ', '_')}",
        marks=pytest.mark.skipif(
            name in {"DOC_013", "DOC_014"},
            reason="Completed-case attachment scenarios are temporarily skipped",
        ),
    )
    for name, label in DOCUMENT_SCENARIOS.items()
])
def test_DOC_add_documents(document_id, request, instruction_settings, document_api_contexts,
                           record_property):
    """DOC_001–DOC_015: requests-based API testing without browser automation."""
    name, settings = document_id, instruction_settings
    record_property("scenario", DOCUMENT_SCENARIOS[name])
    record_property("expected_result", DOCUMENT_SCENARIOS[name] + "; preserve existing attachments and case identity")
    if name in ("DOC_011", "DOC_012", "DOC_013", "DOC_014", "DOC_015"):
        document_additional_scenario(name, settings, document_api_contexts, record_property)
        return
    if name in ("DOC_006", "DOC_007", "DOC_008", "DOC_009", "DOC_010"):
        if name in ("DOC_008", "DOC_009"):
            pytest.skip("Validation/rejection cannot be established by read-only GET verification; no invalid rename is submitted")
        cid = discover_document_case(settings, document_api_contexts, require_pdf=True)
        record_property("document_case_id", cid)
        record_property("expected_result", "Existing attachment display_name is present and nonempty in case-detail API")

        def read(phase):
            status, body = document_request(document_api_contexts["php"], name, cid, phase,
                                            record_property, settings=settings)
            record_property("actual_status_code", status)
            assert status == settings["success_contract"]["status_code"], f"Case GET returned HTTP {status}"
            return document_snapshot(body, cid, settings)

        state = read("display_name_check")
        rows = state["attachments"]
        assert rows, "Case-detail API returned no other_attachments"
        for row in rows:
            assert_required_fields(row, ("url", "display_name"), "other_attachments")
            assert isinstance(row["display_name"], str), "other_attachments.display_name must be a string"
        config = DOCUMENT_INPUTS["rename"]
        expected = config["expected_display_name"]
        if expected is not None:
            assert config["expected_document_url"], "Configure expected_document_url to identify the expected display name"
            matching = [row for row in rows if row["url"] == config["expected_document_url"]]
            assert len(matching) == 1, "Expected attachment is missing or duplicated"
            assert_expected_response(matching[0]["display_name"], expected,
                                     label="API display_name differs from the configured expected value")
        if name == "DOC_010":
            refreshed = read("display_name_recheck")
            assert_expected_response(refreshed, state, label="Attachment metadata or case identity changed between GET requests")
        record_property("verified_display_names", json.dumps([row["display_name"] for row in rows], ensure_ascii=False))
        record_property("actual_result", "Existing other_attachments.display_name verified through GET API; no rename submitted")
        return

    if name == "DOC_002" and not (DOCUMENT_INPUTS["second_document"] or {}).get("url"):
        pytest.skip("DOC_002 needs an uploaded URL for the second attachment")
    cid = request.getfixturevalue("document_case_id")
    context = document_api_contexts["php"]
    record_property("document_case_id", cid)

    def read(phase):
        status, body = document_request(context, name, cid, phase, record_property, settings=settings)
        assert status == settings["success_contract"]["status_code"], f"Case GET returned HTTP {status}"
        return document_snapshot(body, cid, settings)

    def update(payload, phase="add_document", sender=None, raw=False):
        return document_request(sender or context, name, cid,
                                phase, record_property, payload=payload,
                                settings=settings, raw=raw)

    def accepted(status, body):
        assert status == settings["success_contract"]["status_code"], (
            f"Attachment {DOCUMENT_INPUTS['write_method']} returned HTTP {status}"
        )
        success(body, settings["success_contract"])

    before = read("before")
    document = deepcopy(DOCUMENT_INPUTS["document"])
    rows = [document]
    if name == "DOC_002":
        second = deepcopy(DOCUMENT_INPUTS["second_document"])
        assert set(document) <= set(second), "Second document must include all attachment metadata"
        assert second["url"] != document["url"], "DOC_002 requires two distinct document URLs"
        rows.append(second)
    if name == "DOC_003" and not before["attachments"]:
        seed = deepcopy(document)
        status, body = update({"other_attachments": [seed]}, phase="seed_existing")
        accepted(status, body)
        prepared = read("prepared")
        assert_expected_response(prepared["guard"], before["guard"], label=lambda: ("Seeding changed case identity/status"))
        assert not (document_counter([seed]) - document_counter(prepared["attachments"])), "Seed attachment was not stored"
        before = prepared
    # Submit the full attachment collection, preserving existing entries.
    submitted = deepcopy(before["attachments"]) + deepcopy(rows)
    payload = {"other_attachments": submitted}
    if name == "DOC_004":
        # A fresh context has no shared Authorization headers, storage or cookies.
        anonymous = DocumentAPIContext(authorized=False)
        try:
            status, body = update(payload, sender=anonymous, raw=True)
        finally:
            anonymous.dispose()
    else:
        status, body = update(payload)
    record_property("actual_status_code", status)
    after = read("after")  # Always inspect persistence, including rejected requests.
    assert_expected_response(after["guard"], before["guard"], label=lambda: ("Document request changed case/study identity, IC or status"))
    previous, current = document_counter(before["attachments"]), document_counter(after["attachments"])
    if name == "DOC_004":
        assert_expected_response(current, previous, label=lambda: ("Rejected request changed persisted attachments"))
        assert status in (401, 403), f"Unauthenticated request must be denied; HTTP {status}"
    else:
        accepted(status, body)
        assert_expected_response(current, document_counter(submitted), label=lambda: ("Documents were lost, duplicated, or stored with different metadata"))
    record_property("actual_result", "Response and persisted attachments match expectations")
