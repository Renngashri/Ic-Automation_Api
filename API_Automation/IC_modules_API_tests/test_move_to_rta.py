"""Move-to-RTA API and worklist comparison tests."""

import pytest

import base64
import hashlib
import json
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
    SPLIT_EXPECTED_RESULTS, SPLIT_SCENARIOS, MOVE_TO_RTA_CASE_NUMBERS,
)
from settings_loader import NAVIGATION_TIMEOUT, RESULTS_DIR

import re as _response_re
import json as _response_json
from time import perf_counter as _response_clock



pytestmark = pytest.mark.usefixtures("capture_swagger_http")


def test_RTA_001_single_unassigned_case(rta_data, rta_contexts, record_property, rta_evidence):
    compare_rta("RTA_001", rta_data, rta_contexts, record_property, evidence=rta_evidence)

def test_RTA_002_multiple_unassigned_cases(rta_data, rta_contexts, record_property, rta_evidence):
    compare_rta("RTA_002", rta_data, rta_contexts, record_property, evidence=rta_evidence)

def test_RTA_003_valid_ic_case(rta_data, rta_contexts, record_property, rta_evidence):
    compare_rta("RTA_003", rta_data, rta_contexts, record_property, evidence=rta_evidence)

def test_RTA_004_same_imaging_center_counts(rta_data, rta_contexts, record_property, rta_evidence):
    compare_rta("RTA_004", rta_data, rta_contexts, record_property, evidence=rta_evidence)

def test_RTA_005_cases_disappear_from_unassigned(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    results = compare_rta("RTA_005", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    rows = case_rows(rta_config, rta_contexts)
    for backend, result in results.items():
        assert_cases_absent(rows, result["requested_ids"], rta_config["case_source"])
        rta_evidence("RTA_005", backend, "removed", result["requested_ids"], rta_data["RTA_005"]["case_numbers"])
    record_property("expected_result", "Both backends' moved cases disappear from Unassigned API and UI worklists")

def test_RTA_006_cases_appear_in_rta_worklist(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    # The mandatory after checkpoint asserts each exact ID / Case # in the RTA UI.
    results = compare_rta("RTA_006", rta_data, rta_contexts, record_property, evidence=rta_evidence)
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

def test_RTA_007_successful_response_structure(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    results = compare_rta("RTA_007", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    assert_expected_response(response_structure(results["php"]["body"]), response_structure(results["csharp"]["body"]), label=lambda: ("PHP and C# response fields/types differ"))
    assert results["php"]["status"] == results["csharp"]["status"] == 200
    contract = rta_config["migration_contract"]
    assert_expected_response(migration_message_meanings(results["php"]["body"], contract), migration_message_meanings(results["csharp"]["body"], contract), label=lambda: ("PHP and C# success message meanings differ"))
    record_property("expected_result", "Equivalent HTTP status, success message meanings, response fields and types")

def test_RTA_008_bulk_eligible_ic_cases(rta_data, rta_contexts, record_property, rta_evidence):
    results = compare_rta("RTA_008", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    outcomes = {backend: migration_business_result(result["body"], result["requested_ids"])
                for backend, result in results.items()}
    assert_expected_response(outcomes["php"], outcomes["csharp"], label=lambda: ("Bulk success counts/statuses differ"))
    assert_expected_response(outcomes["php"]["successful_cases"], CASE_COUNTS["RTA_008"])
    record_property("expected_result", "All three eligible IC cases per backend succeed with equivalent counts/statuses")

def test_RTA_009_case_status_update_timestamp(rta_data, rta_contexts, rta_config, record_property, rta_evidence, rta_timestamp_reader):
    results = compare_rta("RTA_009", rta_data, rta_contexts, record_property,
                          evidence=rta_evidence, timestamp_reader=rta_timestamp_reader)
    contract = rta_config["timestamp_contract"]
    offsets = {backend: assert_update_timestamps(result, contract) for backend, result in results.items()}
    for php, csharp in zip(offsets["php"], offsets["csharp"]):
        assert abs(php - csharp) <= contract["backend_timing_tolerance_seconds"], "PHP/C# timestamp timing behavior differs beyond tolerance"
    for backend, result in results.items():
        record_property(f"{backend}_status_update_timestamps", json.dumps(result["timestamp_after"]))
    record_property("expected_result", "New persisted RTA timestamps fall within each execution window; compare relative timing, allowing execution-time differences")

def test_RTA_010_http_status_code_comparison(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    results = compare_rta("RTA_010", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    record_property("expected_result", "PHP and C# statuses match the approved API contract")
    expected = rta_config["migration_contract"]["status_codes"]
    for backend, result in results.items():
        assert_expected_response(result["status"], expected[backend], label=lambda: (f"{backend}: HTTP status differs from the approved contract"))
    print("PASS: RTA_010 | Both HTTP statuses match the approved contract")

def test_RTA_011_response_body_comparison(rta_data, rta_contexts, record_property, rta_evidence):
    results = compare_rta("RTA_011", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    normalized = {backend: migration_business_result(result["body"], result["requested_ids"])
                  for backend, result in results.items()}
    assert_expected_response(normalized["php"], normalized["csharp"], label=lambda: ("PHP and C# business results differ"))
    record_property("expected_result", "Equivalent business results for distinct valid cases")
    print(f"PASS: RTA_011 | Equivalent business results: {normalized['php']}")

def test_RTA_012_success_message_comparison(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    results = compare_rta("RTA_012", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    meanings = {backend: migration_message_meanings(result["body"], rta_config["migration_contract"])
                for backend, result in results.items()}
    assert_expected_response(meanings["php"], meanings["csharp"], label=lambda: ("Success messages have different business meanings"))
    record_property("expected_result", "Equivalent success message meanings; wording may differ")
    print("PASS: RTA_012 | Success messages have equivalent meaning")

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

def allocate_cases(ids, settings, selected):
    """Allocate configured cases in order, with fresh cases for each backend."""
    data = {}
    offset = 0
    # Reserve required API scenarios before the optional DB-only scenario.
    for name, count in CASE_COUNTS.items():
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

def configured_case_pool(settings, contexts, configured_numbers, limit):
    """Resolve configured case numbers in order and verify they remain Unassigned."""
    if not isinstance(configured_numbers, str):
        pytest.fail("MOVE_TO_RTA_CASE_NUMBERS must be a comma-separated string in ic_config.json", pytrace=False)
    numbers = [value.strip() for value in configured_numbers.split(",") if value.strip()]
    if not numbers:
        pytest.fail(
            "Set MOVE_TO_RTA_CASE_NUMBERS in ic_config.json to comma-separated "
            "Unassigned case numbers (at least 2 for a single-case PHP/C# comparison)",
            pytrace=False,
        )
    invalid = [number for number in numbers if not number.isdecimal() or int(number) <= 0]
    if invalid:
        pytest.fail(
            f"MOVE_TO_RTA_CASE_NUMBERS must contain numeric case numbers; invalid: {invalid}",
            pytrace=False,
        )
    if len(numbers) != len(set(numbers)):
        pytest.fail("MOVE_TO_RTA_CASE_NUMBERS must not contain duplicate case numbers", pytrace=False)

    requested = numbers
    source = settings["case_source"]
    matches = {}
    for row in case_rows(settings, contexts, source):
        center = str(json_path(row, source["center_field"]))
        status = str(json_path(row, source["status_field"])).casefold()
        case_number = str(row.get("case_number", "")).strip()
        case_id = json_path(row, source["id_field"])
        if (center != str(settings["img_center_id"])
                or status != str(source["unassigned_status"]).casefold()
                or case_number not in requested):
            continue
        assert not isinstance(case_id, bool) and str(case_id).isdecimal() and int(case_id) > 0, (
            "Case-list API returned an invalid case ID"
        )
        matches.setdefault(case_number, []).append(int(case_id))

    ids, case_numbers, unavailable = [], {}, []
    for number in requested:
        found = matches.get(number, [])
        if len(found) != 1:
            reason = (
                "not currently Unassigned in the configured imaging center"
                if not found else "appears more than once in the case list"
            )
            unavailable.append(f"{number}: {reason}")
            continue
        if found[0] in case_numbers:
            unavailable.append(f"{number}: resolves to an already allocated case ID")
            continue
        ids.append(found[0])
        case_numbers[found[0]] = number
        if len(ids) == limit:
            break
    if unavailable:
        print(
            "Unavailable configured MOVE_TO_RTA_CASE_NUMBERS: " + "; ".join(unavailable),
            flush=True,
        )
    return ids, case_numbers

@pytest.fixture(scope="module")
def rta_data(rta_config, request):
    # Allocate inputs only. Resolve and validate each scenario during its test,
    # so one bad case cannot poison the module-scoped fixture for every test.
    if not isinstance(MOVE_TO_RTA_CASE_NUMBERS, str):
        return {"input_error": "MOVE_TO_RTA_CASE_NUMBERS must be a comma-separated string in ic_config.json"}
    numbers = [value.strip() for value in MOVE_TO_RTA_CASE_NUMBERS.split(",") if value.strip()]
    selected = {"_".join(item.name.split("_")[1:3]) for item in request.session.items if item.path == request.node.path}
    data = allocate_cases(numbers, rta_config, selected)
    for scenario in data.values():
        scenario["configured_numbers"] = scenario.pop("php") + scenario.pop("csharp")
        scenario["settings"] = rta_config
    # Repeated inputs must never allow different tests/backends to move one case twice.
    repeated = {number for number, count in Counter(numbers).items() if count > 1}
    for scenario in data.values():
        duplicates = repeated.intersection(scenario["configured_numbers"])
        if duplicates:
            scenario["input_error"] = "Duplicate configured case numbers: " + ", ".join(sorted(duplicates))
    return data

@pytest.fixture(scope="module")
def rta_ui_page(browser, browser_context_args):
    from ui_login import login_imaging_center

    assert IC_EMAIL and IC_PASSWORD, "Configure IC_EMAIL and IC_PASSWORD in .env for real worklist screenshots"
    context = browser.new_context(**browser_context_args)
    try:
        page = context.new_page()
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
    if data.get("input_error"):
        pytest.fail(f"{name}: {data['input_error']}", pytrace=False)
    if name not in data:
        pytest.fail(
            f"{name} needs {CASE_COUNTS[name] * 2} fresh configured Unassigned cases "
            f"({CASE_COUNTS[name]} per backend); insufficient cases remain after earlier "
            "scenarios. Add more unique numbers to MOVE_TO_RTA_CASE_NUMBERS in ic_config.json."
        )
    scenario = data[name]
    if scenario.get("input_error"):
        pytest.fail(f"{name}: {scenario['input_error']}", pytrace=False)
    configured = scenario["configured_numbers"]
    ids, case_numbers = configured_case_pool(
        scenario["settings"], contexts, ",".join(configured), len(configured)
    )
    if len(ids) != len(configured):
        pytest.fail(
            f"{name}: configured cases must all be Unassigned in the configured imaging center. "
            f"Requested: {configured}; usable: {list(case_numbers.values())}",
            pytrace=False,
        )
    count = CASE_COUNTS[name]
    scenario.update(php=ids[:count], csharp=ids[count:], case_numbers=case_numbers)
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

@pytest.fixture
def rta_db_reader():
    """Override with a real read-only DB reader after DB details are supplied.

    Callable contract: reader(backend, case_ids) ->
    {case_id: {"img_center_id": int, "status": str}}.
    """
    def read(backend, ids):
        pytest.fail("RTA_005 requires the real DB connection/query; configure a real DB reader", pytrace=False)
    return read

def assert_cases_absent(rows, ids, source):
    remaining = {int(json_path(row, source["id_field"])) for row in rows}
    assert set(ids).isdisjoint(remaining), "Moved cases still appear in the Unassigned worklist"

def response_structure(value):
    """Compare field names and types without comparing different case IDs."""
    if isinstance(value, dict):
        return {key: response_structure(child) for key, child in value.items()}
    if isinstance(value, list):
        return [response_structure(child) for child in value]
    return type(value).__name__

@pytest.fixture
def rta_timestamp_reader(rta_config, rta_contexts):
    def read(backend, ids, phase):
        contract = rta_config["timestamp_contract"]
        assert contract["field"], "Configure the real RTA timestamp field"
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
