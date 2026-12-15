"""Case instruction API and persistence tests."""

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
    SPLIT_EXPECTED_RESULTS, SPLIT_SCENARIOS, CASE_INSTRUCTION_CASE_NUMBERS,
)
from settings_loader import NAVIGATION_TIMEOUT, RESULTS_DIR



# Test-specific configuration/constants
INSTRUCTION_EXTRA_INPUTS = {
    "text": "Please compare with the prior study before finalizing the report.",

}

INSTRUCTION_ADDITIONAL_SCENARIOS = {
    "INS_011": "missing_instruction_field",
    "INS_012": "null_instruction",
    "INS_015": "instruction_edit_on_configured_case",
    "INS_016": "instruction_update_preserves_case_status",
    "INS_017": "preserve_existing_when_adding",
    "INS_018": "delete_preserves_unrelated_case_fields",
    "INS_019": "persisted_update_via_api",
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
def test_INS_case(instruction_id, instruction_settings, instruction_cases, rta_contexts, record_property, extras):
    """Compare instruction PUTs and persisted state on independent configured cases."""
    pair = configured_instruction_pair(instruction_id, instruction_cases, instruction_settings, rta_contexts)
    assert pair["php"] != pair["csharp"], "PHP/C# instruction cases must be independent"
    record_property("instruction_case_ids", json.dumps(pair))
    run_instruction_case(instruction_id, pair, instruction_settings, rta_contexts, record_property, extras)

@pytest.mark.parametrize("instruction_id", [
    pytest.param(name, id=f"{name}_{label}")
    for name, label in INSTRUCTION_ADDITIONAL_SCENARIOS.items()
])
def test_INS_additional_case(instruction_id, request, instruction_settings, rta_contexts,
                             record_property, extras):
    """Additional API scenarios: validation, preservation and concurrency."""
    name, settings = instruction_id, instruction_settings
    pair = additional_instruction_pair(name, request)
    record_property("instruction_case_ids", json.dumps(pair))
    record_property("expected_result", INSTRUCTION_ADDITIONAL_SCENARIOS[name])
    optional_input = name in {"INS_011", "INS_012", "INS_021", "INS_023"}
    expected_status = ("Equivalent acceptance or rejection with consistent saved data" if optional_input
                       else "Equivalent success")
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
            editable = [row for row in before[backend]["instructions"]
                        if str(row.get("InstructionType", "")).casefold() != "system"]
            if not editable:
                seed = with_system_instruction_history([record], before[backend]["instructions"])
                status, body = send(backend, "seed_delete", seed)
                instruction_response_outcome(status, body, settings)
                seeded = read(backend, "seeded")
                assert_instruction_state(seeded, seed, before[backend]["guard"])
                before[backend] = seeded

    for backend in ("php", "csharp"):
        desired = deepcopy(before[backend]["instructions"]) + [deepcopy(record)]
        if name in {"INS_011", "INS_021"}:
            bad = deepcopy(record)
            bad.pop("Instruction")
            desired = [bad]
        elif name == "INS_012":
            desired = [dict(record, Instruction=None)]
        elif name == "INS_018":
            desired = []
        elif name == "INS_023":
            bad = deepcopy(record)
            bad.pop("Instruction")
            desired = [deepcopy(record), bad]
        desired = with_system_instruction_history(desired, before[backend]["instructions"])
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
            outcome = instruction_response_outcome(status, body, settings)
        expected = before[backend]["instructions"] if outcome["rejected"] else submitted[backend]
        if optional_input and not outcome["rejected"]:
            assert_optional_instruction_state(after, expected, before[backend]["guard"], context=f"{name} | {backend}:")
            record_property(f"{backend}_input_handling", "Accepted and saved the complete submitted collection")
        else:
            assert_instruction_state(after, expected, before[backend]["guard"], context=f"{name} | {backend}:")
        if outcome["rejected"] or name == "INS_018":
            assert_unrelated_instruction_fields(before[backend]["unrelated"], after["unrelated"])
        outcomes[backend] = outcome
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

@pytest.fixture(scope="module")
def rta_contexts(instruction_settings, playwright):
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

@pytest.fixture(scope="module")
def instruction_settings():
    return load_case_instruction_config()

@pytest.fixture(scope="module")
def instruction_cases(instruction_settings, request):
    if not isinstance(CASE_INSTRUCTION_CASE_NUMBERS, str):
        return {"input_error": "CASE_INSTRUCTION_CASE_NUMBERS must be a comma-separated string in ic_config.json"}
    numbers = [value.strip() for value in CASE_INSTRUCTION_CASE_NUMBERS.split(",") if value.strip()]
    selected = {item.callspec.params["instruction_id"] for item in request.session.items
                if item.path == request.node.path and item.name.startswith("test_INS_")}
    pairs = {}
    duplicates = {number for number, count in Counter(numbers).items() if count > 1}
    for index, name in enumerate(sorted(selected)):
        pair = numbers[index * 2:index * 2 + 2]
        if len(pair) == 2:
            pairs[name] = {"numbers": pair, "duplicates": duplicates.intersection(pair)}
    return pairs


def configured_instruction_pair(name, pairs, settings, contexts):
    if pairs.get("input_error"):
        pytest.fail(f"{name}: {pairs['input_error']}", pytrace=False)
    if name not in pairs:
        pytest.fail(f"{name}: configure two fresh case numbers (PHP, C#) in CASE_INSTRUCTION_CASE_NUMBERS in ic_config.json; insufficient input remains", pytrace=False)
    spec = pairs[name]
    numbers = spec["numbers"]
    if spec["duplicates"]:
        pytest.fail(f"{name}: duplicate configured case numbers: {sorted(spec['duplicates'])}", pytrace=False)
    if any(not number.isdecimal() or int(number) <= 0 for number in numbers):
        pytest.fail(f"{name}: case numbers must be positive numeric values: {numbers}", pytrace=False)
    matches = {number: set() for number in numbers}

    def visit(value, number):
        if isinstance(value, list):
            for child in value:
                visit(child, number)
        elif isinstance(value, dict):
            normalized = {re.sub(r"[^a-z0-9]", "", str(key).lower()): item
                          for key, item in value.items()}
            returned_number = normalized.get("casenumber", normalized.get("caseno"))
            cid = normalized.get("caseid")
            if str(returned_number or "").strip() == number:
                case_id = identifier(cid)
                matches[number].add(case_id)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    visit(child, number)

    for number in numbers:
        try:
            response = checked_api_call(
                contexts["csharp"].get,
                settings["case_number_endpoint"].format(case_number=number),
                max_redirects=0, timeout=settings["timeout_ms"], allow_business_errors=True,
            )
        except PlaywrightError:
            pytest.fail(f"{name}: case-details request failed for case number {number}", pytrace=False)
        if response.status != 200:
            pytest.fail(f"{name}: case-details GET for {number} returned HTTP {response.status}", pytrace=False)
        body = response.json()
        assert_no_response_errors(body)
        visit(body, number)
    unavailable = [number for number in numbers if len(matches[number]) != 1]
    if unavailable:
        pytest.fail(f"{name}: configured cases are unavailable or ambiguous: {unavailable}", pytrace=False)
    pair = dict(zip(("php", "csharp"), [int(next(iter(matches[number]))) for number in numbers]))
    assert pair["php"] != pair["csharp"], f"{name}: configured numbers must resolve to distinct case IDs"
    return pair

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

def system_instruction_rows(rows):
    """Retain audit entries while editing the user instruction collection."""
    return [deepcopy(row) for row in rows
            if str(row.get("InstructionType", "")).casefold() == "system"]


def with_system_instruction_history(rows, before):
    """Append original audit entries absent from the submitted collection."""
    result = deepcopy(rows)
    submitted_history = Counter(canonical_instruction_rows([row]) for row in system_instruction_rows(rows))
    for row in system_instruction_rows(before):
        key = canonical_instruction_rows([row])
        if submitted_history[key]:
            submitted_history[key] -= 1
        else:
            result.append(row)
    return result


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
    user_rows = [row for row in normalized if str(row.get("InstructionType", "")).casefold() != "system"]
    history_rows = [row for row in normalized if str(row.get("InstructionType", "")).casefold() == "system"]
    history_rows.sort(key=lambda row: json.dumps(row, sort_keys=True))
    return json.dumps(user_rows + history_rows, sort_keys=True)

def instruction_snapshot(body, cid, settings):
    success(body, settings["success_contract"])
    contract = settings["detail_contract"]
    rows = field(body, contract["rows_path"])
    assert isinstance(rows, list) and rows, "Instruction case GET returned no study rows"
    collections, guards = [], []
    for row in rows:
        assert_expected_response(identifier(field(row, contract["id_field"])), identifier(cid), label=lambda: ("Instruction GET returned a different case"))
        assert_expected_response(str(field(row, contract["center_field"])), str(settings["img_center_id"]), label=lambda: ("Instruction case belongs to another IC"))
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

def run_instruction_case(name, pair, settings, contexts, record_property, extras=None):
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
    expected_by_backend = {}
    for backend in ("php", "csharp"):
        prepared_rows = with_system_instruction_history(baseline, original[backend]["instructions"])
        submitted_rows = with_system_instruction_history(desired, original[backend]["instructions"])
        expected_by_backend[backend] = prepared_rows if scenario.get("invalid") else submitted_rows
        if canonical_instruction_rows(original[backend]["instructions"]) != canonical_instruction_rows(prepared_rows):
            status, body = send(backend, "prepare", prepared_rows)
            instruction_response_outcome(status, body, settings)
            assert_instruction_state(send(backend, "prepared"), prepared_rows, original[backend]["guard"])
        status, body = send(backend, "instruction-response", submitted_rows)
        observed = f"{backend.upper()}={status}"
        record_property("actual_status_code", "; ".join([f"{key.upper()}={value[0]}" for key, value in observations.items()] + [observed]))
        # Capture both backends before validating, including a rejection or
        # unexpected acceptance, so the report contains both real responses.
        observations[backend] = (status, body, send(backend, "after"))
    for backend, (status, body, after) in observations.items():
        expected = expected_by_backend[backend]
        matches = canonical_instruction_rows(after["instructions"]) == canonical_instruction_rows(expected)
        record_property(f"{backend}_instruction_state_matches", matches)
        print(f"{name} | {backend.upper()} | Persisted instruction state matches expectation: {matches}", flush=True)
        if extras is not None:
            actual_json = json.dumps(after["instructions"], ensure_ascii=False, indent=2)
            extras.append(html_extras.html(f'<section><h3>{escape(name)} | {backend.upper()} | Persisted instructions</h3>'
                f'<p>Matches expectation: {matches}</p><pre>{escape(actual_json)}</pre></section>'))
    for backend, (status, body, after) in observations.items():
        expected = expected_by_backend[backend]
        assert_instruction_state(after, expected, original[backend]["guard"], context=f"{name} | {backend.upper()}:")
        outcomes[backend] = instruction_response_outcome(status, body, settings, invalid=scenario.get("invalid", False))
    assert_expected_response(outcomes["php"], outcomes["csharp"], label=lambda: ("PHP/C# instruction HTTP/business outcomes differ"))
    record_property("actual_result", json.dumps({
        backend: dict(outcome, message=observations[backend][1].get("response", {}).get("message"))
        for backend, outcome in outcomes.items()
    }, sort_keys=True, ensure_ascii=False))



def additional_instruction_pair(name, request):
    pairs = request.getfixturevalue("instruction_cases")
    return configured_instruction_pair(
        name, pairs, request.getfixturevalue("instruction_settings"), request.getfixturevalue("rta_contexts")
    )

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
    for row in normalized_expected:
        row.setdefault("Instruction", None)
    for row in normalized_actual["instructions"]:
        row.setdefault("Instruction", None)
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
    snapshot = instruction_snapshot(body, cid, settings)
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
