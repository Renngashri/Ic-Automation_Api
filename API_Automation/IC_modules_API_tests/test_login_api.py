"""Login and authentication API tests."""

import pytest

import base64
import hashlib
import json
import os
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

from playwright.sync_api import Playwright, expect, Error as PlaywrightError, TimeoutError as PlaywrightTimeout
from pytest_html import extras as html_extras

from input_data import (
    BASE_URL, BEARER_TOKEN, IC_EMAIL, IC_PASSWORD, PROJECT_ROOT,
    read_saved_settings, redact_sensitive_text, LOGIN_API_CONFIG,
    load_rta_config, load_split_case_config, split_case_scope,
    load_case_instruction_config, get_setting, CASE_COUNTS,
    SPLIT_EXPECTED_RESULTS, SPLIT_SCENARIOS,
)
from settings_loader import NAVIGATION_TIMEOUT, RESULTS_DIR

import re as _response_re
import json as _response_json
from time import perf_counter as _response_clock



pytestmark = pytest.mark.usefixtures("capture_swagger_http")


def test_PTC_001_list_roles(api_context, record_property):
    response = checked_api_call(api_context.get,
        f"{LOGIN_BASE_URL}/login/list_roles",
        params={"email": LOGIN_API_CONFIG["role_lookup_email"]},
    )
    verify_response(response, record_property)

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

def test_PTC_003_auth0_login(api_context, record_property):
    diagnostic = (
        "auth_source=login-only automatic refresh"
        if get_setting("LOGIN_AUTH0_REFRESH_TOKEN", "").strip()
        else auth0_configuration_diagnostic()
    )
    record_property("auth_configuration", diagnostic)
    response = checked_api_call(api_context.post,
        f"{LOGIN_BASE_URL}/auth0_login",
        data={"email": LOGIN_API_CONFIG["auth0_email"], "role": LOGIN_API_CONFIG["auth0_role"]},
    )
    verify_response(response, record_property, failure_hint=diagnostic)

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

def test_PTC_005_get_notify_options(api_context, record_property):
    response = checked_api_call(api_context.post,
        f"{LOGIN_BASE_URL}/login/get_notify_options",
        data={"email": LOGIN_API_CONFIG["verification_email"], "role": LOGIN_API_CONFIG["verification_role"]},
    )
    verify_response(response, record_property)

def test_PTC_006_check_account_verify(api_context, record_property):
    response = checked_api_call(api_context.get,
        f"{LOGIN_BASE_URL}/login/check_account_verify/{quote(LOGIN_API_CONFIG['verification_email'], safe='')}/{LOGIN_API_CONFIG['verification_role']}",
    )
    verify_response(response, record_property)

def test_PTC_007_social_register(api_context, record_property):
    for attempt in range(1, 6):
        email = social_registration_email()
        record_property(f"registration_attempt_{attempt}_email", email)
        print(f"Registration attempt {attempt}: {email}")
        response = checked_api_call(
            api_context.post,
            f"{GATEWAY_BASE_URL}/php/api/v2/consumer/social_register",
            data={
                "email_id": email,
                "registration_source": LOGIN_API_CONFIG["registration_source"],
            },
            allow_business_errors=True,
        )
        try:
            body = response.json()
        except ValueError:
            body = None
        envelope = body.get("response", body) if isinstance(body, dict) else {}
        duplicate = (
            response.status in (200, 409)
            and isinstance(envelope, dict)
            and envelope.get("error") not in (None, False, 0, "0", "")
            and str(envelope.get("message", "")).strip().casefold().rstrip(".")
            == "consumer mail already exists"
        )
        record_property(f"registration_attempt_{attempt}_status", response.status)
        if duplicate:
            if attempt == 5:
                pytest.fail(
                    "Registration returned Consumer mail already exists for 5 consecutive aliases; "
                    "check whether the backend treats plus aliases as one mailbox",
                    pytrace=False,
                )
            print(f"Alias {email} already exists; trying the next counter value")
            continue
        record_property("registration_email", email)
        verify_response(
            response, record_property,
            failure_hint=(
                "Gateway authentication: check LOGIN_PTC_007_AUTH_TOKEN or "
                "LOGIN_PTC_007_STORAGE_STATE; LOGIN_GATEWAY_AUTH_TOKEN is the fallback. "
                "Only explicit duplicate-email responses are retried."
            ),
        )
        return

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

LOGIN_BASE_URL = LOGIN_API_CONFIG["base_url"]

GATEWAY_BASE_URL = LOGIN_API_CONFIG["gateway_url"]

REGISTRATION_COUNTER_PATH = (
    PROJECT_ROOT / ".local-state" / "registration-counters.sqlite3"
)

@pytest.fixture(scope="session")
def login_refreshed_token():
    """Refresh only this login suite's credentials; never update shared settings."""
    return refresh_login_access_token()


def refresh_login_access_token():
    domain = get_setting("LOGIN_AUTH0_DOMAIN", "").strip().rstrip("/")
    client_id = get_setting("LOGIN_AUTH0_CLIENT_ID", "").strip()
    seed = get_setting("LOGIN_AUTH0_REFRESH_TOKEN", "").strip()
    if not any((domain, client_id, seed)):
        return ""  # Preserve the existing explicit login-token/session configuration.
    if not all((domain, client_id, seed)):
        pytest.fail("Configure LOGIN_AUTH0_DOMAIN, LOGIN_AUTH0_CLIENT_ID and LOGIN_AUTH0_REFRESH_TOKEN together in private .env", pytrace=False)
    origin = domain if domain.startswith("https://") else "https://" + domain
    parts = urlsplit(origin)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.path or parts.query or parts.fragment):
        pytest.fail("LOGIN_AUTH0_DOMAIN must be an HTTPS Auth0 domain without a path", pytrace=False)
    # A private cache holds rotated refresh tokens across runs. The original env
    # value acts as a reset key, so changing the configured seed starts a new chain.
    state_path = PROJECT_ROOT / ".local-state" / "login-auth0-refresh.sqlite3"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(str(state_path), os.O_CREAT | os.O_RDWR, 0o600)
    os.close(descriptor)
    os.chmod(str(state_path), 0o600)
    key = hashlib.sha256((origin + "\0" + client_id + "\0" + seed).encode()).hexdigest()
    connection = sqlite3.connect(str(state_path), timeout=40)
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("CREATE TABLE IF NOT EXISTS refresh_state (identity TEXT PRIMARY KEY, token TEXT NOT NULL)")
            saved = connection.execute("SELECT token FROM refresh_state WHERE identity = ?", (key,)).fetchone()
            payload = {"grant_type": "refresh_token", "client_id": client_id,
                       "refresh_token": saved[0] if saved else seed}
            secret = get_setting("LOGIN_AUTH0_CLIENT_SECRET", "").strip()
            if secret:
                payload["client_secret"] = secret
            try:
                response = requests.post(origin + "/oauth/token", json=payload, timeout=30, allow_redirects=False)
                body = response.json()
            except (requests.RequestException, ValueError):
                pytest.fail("Login-only Auth0 token refresh failed; check domain/network and refresh credentials", pytrace=False)
            if response.status_code != 200 or not isinstance(body, dict) or body.get("error"):
                pytest.fail(f"Login-only Auth0 token refresh rejected (HTTP {response.status_code}); check client/refresh-token configuration", pytrace=False)
            access = body.get("access_token")
            if not isinstance(access, str) or not access.strip():
                pytest.fail("Auth0 refresh returned no access_token", pytrace=False)
            rotated = body.get("refresh_token", payload["refresh_token"])
            if not isinstance(rotated, str) or not rotated.strip():
                pytest.fail("Auth0 refresh returned an invalid rotated refresh_token", pytrace=False)
            connection.execute("INSERT OR REPLACE INTO refresh_state VALUES (?, ?)", (key, rotated))
            return access.strip()
    finally:
        connection.close()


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
        if not token and not storage and not get_setting("LOGIN_AUTH0_REFRESH_TOKEN", "").strip():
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
    if request.node.name in {
        "test_PTC_003_auth0_login", "test_PTC_007_social_register",
        "test_PTC_008_logout", "test_PTC_009_gateway_auth0_login",
    }:
        refreshed = request.getfixturevalue("login_refreshed_token")
        if refreshed:
            token = refreshed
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

def field(value, path):
    for key in path.split(".") if path else []:
        if isinstance(value, list):
            assert key.isdecimal() and int(key) < len(value), f"Missing array path: {path}"
            value = value[int(key)]
        else:
            assert isinstance(value, dict) and key in value, f"Missing JSON path: {path}"
            value = value[key]
    return value
