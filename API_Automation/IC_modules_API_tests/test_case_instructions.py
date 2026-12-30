"""Case instruction API and persistence tests."""

import pytest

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

from playwright.sync_api import Playwright, expect, Error as PlaywrightError, TimeoutError as PlaywrightTimeout
from pytest_html import extras as html_extras

from input_data import (
    BASE_URL, BEARER_TOKEN, CASE_INSTRUCTION_CASE_NUMBERS, IC_EMAIL, IC_PASSWORD,
    PROJECT_ROOT, WORKSPACE_API_URL,
    read_saved_settings, redact_sensitive_text, LOGIN_API_CONFIG,
    load_rta_config, load_split_case_config, split_case_scope,
    load_case_instruction_config, get_setting, CASE_COUNTS,
    SPLIT_EXPECTED_RESULTS, SPLIT_SCENARIOS,
)
from settings_loader import NAVIGATION_TIMEOUT, RESULTS_DIR



# Test-specific configuration/constants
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
import re as _response_re
import json as _response_json
from time import perf_counter as _response_clock



pytestmark = pytest.mark.usefixtures("capture_swagger_http")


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

def instruction_settings():
    return load_case_instruction_config()

def instruction_cases(instruction_settings, rta_contexts, request):
    selected = {item.callspec.params["instruction_id"] for item in request.session.items
                if item.path == request.node.path and item.name.startswith("test_INS_")
                and item.callspec.params["instruction_id"] not in {"INS_014", "INS_015", "INS_016"}}
    if INSTRUCTION_EXTRA_INPUTS["max_instruction_length"] is None:
        selected.discard("INS_013")
    numbers = [
        value.strip() for value in CASE_INSTRUCTION_CASE_NUMBERS.split(",")
        if value.strip()
    ]
    assert all(value.isdecimal() and int(value) > 0 for value in numbers), (
        "CASE_INSTRUCTION_CASE_NUMBERS must contain only positive case numbers"
    )
    numbers = [str(int(value)) for value in numbers]
    assert len(numbers) == len(set(numbers)), (
        "CASE_INSTRUCTION_CASE_NUMBERS contains duplicate case numbers"
    )
    required = min(len(numbers), len(selected) * 2)
    ids = []
    for number in numbers[:required]:
        response = checked_api_call(
            rta_contexts["csharp"].get,
            WORKSPACE_API_URL + "/ost/case_details/" + number,
            allow_business_errors=True,
            max_redirects=0,
        )
        assert response.status == 200, (
            f"Instruction case {number} lookup returned HTTP {response.status}"
        )
        body = response.json()
        matches = set()
        pending = [body]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                fields = {
                    re.sub(r"[^a-z0-9]", "", str(key).casefold()): item
                    for key, item in value.items()
                }
                returned = fields.get("casenumber", fields.get("caseno"))
                case_id = fields.get("caseid")
                if (
                    str(returned or "").strip() == number
                    and str(case_id or "").isdecimal()
                    and int(case_id) > 0
                ):
                    matches.add(int(case_id))
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
        assert len(matches) == 1, (
            f"Instruction case {number} did not resolve to exactly one case ID"
        )
        ids.append(matches.pop())
    assert len(ids) == len(set(ids)), (
        "CASE_INSTRUCTION_CASE_NUMBERS resolved to duplicate case IDs"
    )
    pairs = {}
    for index, name in enumerate(sorted(selected)):
        pair = ids[index * 2:index * 2 + 2]
        if len(pair) == 2:
            pairs[name] = dict(zip(("php", "csharp"), pair))
    print(f"Case instruction: {len(ids)} configured case IDs; {len(pairs)} independent PHP/C# pairs", flush=True)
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

def instruction_evidence(request, instruction_settings, extras, record_property):
    def checkpoint(name, backend, cid, submitted, persisted, scenario):
        print(f'{name} | {backend.upper()} | Opening real case-detail UI for screenshot', flush=True)
        page = request.getfixturevalue('rta_ui_page')
        InstructionCaseEvidence(page, instruction_settings, extras, record_property)(
            name, backend, cid, submitted, persisted, scenario)
    return checkpoint
