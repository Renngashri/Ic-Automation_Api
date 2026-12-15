"""Split Case API and persisted-state tests."""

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
    SPLIT_EXPECTED_RESULTS, SPLIT_SCENARIOS, SPLIT_CASE_NUMBERS,
)
from settings_loader import NAVIGATION_TIMEOUT, RESULTS_DIR

import re as _response_re
import json as _response_json
from time import perf_counter as _response_clock



pytestmark = pytest.mark.usefixtures("capture_swagger_http")


@pytest.mark.parametrize("scenario_id", SPLIT_SCENARIOS)
def test_SPLIT_case(scenario_id, split_runner):
    """Compare PHP/C# split effects using fresh configured equivalent cases."""
    split_runner.run()


SPLIT_RESPONSE_ONLY_SCENARIOS = {"POS-17", "POS-18", "POS-19", "POS-20"}


class SharedSplitResponseRunner:
    """Execute POS-01 once and retain its evidence for response-only checks."""
    def __init__(self, runner, state):
        self.runner, self.state = runner, state

    def run(self):
        if self.state.get("attempted"):
            if self.state.get("error"):
                pytest.fail(self.state["error"], pytrace=False)
            return
        self.state["attempted"] = True
        try:
            self.runner.run()
            self.state["responses"] = deepcopy(self.runner.split_responses)
        except (Exception, pytest.fail.Exception, pytest.skip.Exception) as error:
            self.state["error"] = "POS-01 shared split could not complete: " + redact_sensitive_text(str(error))
            raise


class SplitResponseCheckRunner:
    def __init__(self, name, state, execute, settings, record_property):
        self.name, self.state, self.execute = name, state, execute
        self.settings, self.record_property = settings, record_property

    def run(self):
        self.execute()
        responses = self.state.get("responses", {})
        self.record_property("response_source", "POS-01 actual split responses; reused without additional split requests")
        self.record_property("actual_status_code", "; ".join(
            f"{backend.upper()}={result['status_code']}" for backend, result in responses.items()
        ))
        assert_split_response_comparison(self.name, responses, self.settings)


def configured_split_source(selection, status):
    """Normalize dashboard labels before selecting the exact API source."""
    normalized = re.sub(r"[^a-z0-9]", "", str(status).casefold())
    if normalized not in {"unassigned", "readytoassign", "posted", "inprogress"}:
        raise ValueError(f"Unsupported split source_status: {status!r}; use unassigned, readytoassign, posted, or inprogress")
    source = next(
        (item for item in selection["case_sources"]
         if re.sub(r"[^a-z0-9]", "", str(item.get("expected_status", "")).casefold()) == normalized),
        selection["case_source"],
    )
    source = deepcopy(source)
    source["url"] = re.sub(
        r"(/imaging_center/)(unassigned|readytoassign|posted|inprogress)(/)",
        lambda match: match.group(1) + normalized + match.group(3),
        source["url"], count=1,
    )
    return normalized, source


class SplitScenarioPreflightFailure:
    def __init__(self, message):
        self.message = message

    def run(self):
        pytest.fail(self.message, pytrace=False)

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
            if kind == "attachment":
                ids = sorted(set(ids))
            elif len(ids) != len(set(ids)):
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
def split_contexts(playwright, split_settings):
    contexts = {}
    try:
        for backend, backend_settings in split_settings["backends"].items():
            token = get_setting(backend_settings["token_env"], "").strip()
            token = token[7:].strip() if token.lower().startswith("bearer ") else token
            assert token, f"Set {backend_settings['token_env']} in .env"
            contexts[backend] = playwright.request.new_context(
                extra_http_headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + token,
                },
                timeout=split_settings["timeout_ms"],
            )
        for scope in split_settings.get("data_scopes", {}):
            for backend in ("php", "csharp"):
                contexts[f"{scope}:{backend}"] = contexts[backend]
        yield contexts
    finally:
        for context in {id(context): context for context in contexts.values()}.values():
            context.dispose()


@pytest.fixture(scope="module")
def split_settings(playwright, request):
    settings = load_split_case_config()
    settings["selection"]["mode"] = "configured"
    selected_scenarios = {
        item.callspec.params["scenario_id"]
        for item in request.session.items
        if getattr(item, "callspec", None)
        and item.path == request.node.path
        and "scenario_id" in item.callspec.params
    }

    if selected_scenarios.intersection(SPLIT_RESPONSE_ONLY_SCENARIOS):
        selected_scenarios.difference_update(SPLIT_RESPONSE_ONLY_SCENARIOS)
        selected_scenarios.add("POS-01")

    contexts = {}
    try:
        for backend, backend_settings in settings["backends"].items():
            token = get_setting(backend_settings["token_env"], "").strip()
            token = token[7:].strip() if token.lower().startswith("bearer ") else token
            assert token, f"Set {backend_settings['token_env']} in .env"
            contexts[backend] = playwright.request.new_context(
                extra_http_headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + token,
                },
                timeout=settings["timeout_ms"],
            )

        selection = settings["selection"]
        resolved = {}
        preflight_errors = {}
        for name in SPLIT_SCENARIOS:
            scenario_name = name.values[0] if hasattr(name, "values") else str(name)
            if scenario_name not in selected_scenarios:
                continue
            scope = next(
                (scope_name for scope_name, values in settings.get("data_scopes", {}).items()
                 if scenario_name in values["scenarios"]),
                None,
            )
            scenario_settings = split_case_scope(settings, scope) if scope else settings
            scenario_selection = scenario_settings["selection"]
            pair = SPLIT_CASE_NUMBERS.get(scenario_name)
            if not isinstance(pair, dict):
                pair = (SPLIT_CASE_NUMBERS.get("POS-01")
                        if scenario_name not in ("POS-02",)
                        else SPLIT_CASE_NUMBERS.get("POS-02"))
            resolved[scenario_name] = {}
            if not isinstance(pair, dict):
                continue

            for backend, fixed in pair.items():
                if not isinstance(fixed, dict):
                    continue
                try:
                    source_status, source = configured_split_source(scenario_selection, fixed["source_status"])
                except ValueError as error:
                    preflight_errors.setdefault(scenario_name, []).append(
                        f"SPLIT_CASE_NUMBERS[{scenario_name}][{backend}]: {error}"
                    )
                    continue
                source["backend"] = "php"
                params = source.setdefault("params", {})
                params.update(limit=100, offset=0, fetch_sequence="false")

                documents = fetch_case_documents(
                    {"img_center_id": scenario_selection["img_center_id"], "case_source": source},
                    contexts,
                    source,
                )
                cid = None
                for body in documents:
                    for record in json_path(body, source["records_path"]):
                        number = record.get("case_number", record.get("caseNumber", record.get("casenumber", "")))
                        if str(number).strip() == str(fixed["case_number"]).strip():
                            cid = record.get(source["id_field"])
                            break
                    if cid is not None:
                        break
                if not str(cid).isdigit():
                    preflight_errors.setdefault(scenario_name, []).append(
                        f"SPLIT_CASE_NUMBERS[{scenario_name}][{backend}] "
                        f"case_number={fixed['case_number']} not found in {source_status} dashboard"
                    )
                    continue
                cid = int(cid)

                prior_body = get_json(
                    contexts[backend],
                    scenario_settings["backends"][backend]["priors_endpoint"].format(case_id=cid),
                )
                priors = prior_snapshot(prior_body, scenario_settings["backends"][backend]["priors_contract"])
                print(f"Fixed Split priors | {scenario_name} | {backend} | case_number={fixed['case_number']} | case_id={cid} | count={len(priors)}", flush=True)
                resolved[scenario_name][backend] = {
                    "case_id": cid,
                    "case_number": str(fixed["case_number"]),
                    "source_status": source_status,
                    "study_ids": list(priors),
                }

        scenarios = {}
        flags = deepcopy(selection["flags"])
        for name in SPLIT_SCENARIOS:
            scenario_name = name.values[0] if hasattr(name, "values") else str(name)
            if scenario_name not in selected_scenarios:
                continue
            scenario = {"flags": deepcopy(flags)}
            scenario["flags"].update(selection.get("scenario_rules", {}).get(scenario_name, {}).get("flags", {}))

            for backend in ("php", "csharp"):
                if backend not in resolved.get(scenario_name, {}):
                    data = {"case_id": None, "case_number": None,
                            "source_status": "unconfigured", "study_ids": []}
                else:
                    data = deepcopy(resolved[scenario_name][backend])
                count = 2 if scenario_name == "POS-03" else 1
                data["study_ids"] = list(data["study_ids"][:count])
                scenario[backend] = data
            scenarios[scenario_name] = scenario

        settings["scenarios"] = scenarios
        settings["preflight_errors"] = preflight_errors
        yield settings
    finally:
        for context in contexts.values():
            context.dispose()

@pytest.fixture
def split_runner(request, split_settings, record_property, extras):
    name = request.node.callspec.params["scenario_id"]
    return create_split_runner(name, request, split_settings, record_property, extras)


def create_split_runner(name, request, split_settings, record_property, extras):
    state = split_settings.setdefault("_shared_response_evidence", {})
    if name in SPLIT_RESPONSE_ONLY_SCENARIOS:
        return SplitResponseCheckRunner(
            name, state,
            lambda: create_split_runner("POS-01", request, split_settings, record_property, extras).run(),
            split_settings, record_property,
        )
    record_property("expected_status", "2xx (PHP and C#)")
    record_property("expected_result", SPLIT_EXPECTED_RESULTS.get(name, "Exact study movement; enabled scan/attachment records preserved"))
    if name not in split_settings["scenarios"]:
        pytest.skip(f"{name}: configure fresh PHP/C# cases in SPLIT_CASE_CONFIG_FILE (ic_modules/input_data.py)")
    preflight_errors = split_settings.get("preflight_errors", {}).get(name)
    if preflight_errors:
        return SplitScenarioPreflightFailure("; ".join(preflight_errors))
    scenario = split_settings["scenarios"][name]
    if split_settings.get("selection", {}).get("mode") == "configured":
        missing_priors = [
            backend for backend in ("php", "csharp")
            if not scenario[backend].get("study_ids")
        ]
        if missing_priors:
            pytest.skip(
                f"{name}: fixed case(s) have no prior studies: "
                + ", ".join(missing_priors)
            )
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
        assert isinstance(selected, list) and selected, f"Configure nonempty study_ids for fixed {backend} split case"
        normalized = [identifier(v) for v in selected]
        assert len(normalized) == len(set(normalized)), "Duplicate study_ids"
    assert all(type(scenario["flags"][key]) is bool for key in ("scan", "attachment", "collaboration"))
    contexts = request.getfixturevalue("split_contexts")
    if split_settings.get("selection", {}).get("mode") == "configured" and name in {
        "POS-01", "POS-02", "POS-03", "POS-04", "POS-05", "POS-06",
        "POS-07", "POS-08", "POS-09", "POS-10", "POS-11", "POS-12", "POS-13",
    }:
        selection = {"scenarios": split_settings["scenarios"]}
        runner = PriorSplitRunner(name, selection, split_settings, contexts, None, extras,
                                  record_property, request.config.getoption("--split-select-only"))
        return SharedSplitResponseRunner(runner, state) if name == "POS-01" else runner
    return SplitRunner(name, scenario, split_settings, contexts, None, extras, record_property)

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
            expected_status = (
                self.settings["selection"]["case_source"]["unassigned_status"]
                if phase.startswith("after-destination-")
                else self.scenario[backend].get("source_status", settings["required_source_status"])
            )
            assert all(field(row, contract["status_path"]) == expected_status for row in rows), "Case status differs from expected source/destination status"
            selection = self.settings.get("selection", {})
            if selection.get("mode") == "configured":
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

def get_json(context, url, params=None):
    try:
        response = checked_api_call(context.get,url, params=params, max_redirects=0)
    except PlaywrightError:
        pytest.fail("Split candidate GET failed; check configured network/authentication", pytrace=False)
    assert response.status == 200, f"Split candidate GET expected HTTP 200, got {response.status}"
    assert "json" in response.headers.get("content-type", "").lower(), "Candidate detail must be JSON"
    return response.json()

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

def scope_contexts(contexts, scope):
    assert all(f"{scope}:{name}" in contexts for name in ("php", "csharp")), "Set BEARER_TOKEN in .env"
    return {name: contexts[f"{scope}:{name}"] for name in ("php", "csharp")}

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
            scan_signature = Counter(
                len(priors[backend][sid]["scan"])
                for sid in self.scenario[backend]["study_ids"]
            )
            if self.name == "POS-01":
                return len(priors[backend]), scan_signature
            return (len(priors[backend]), len(next(iter(before[backend].values()))["attachment"]),
                    len(comments[backend]), scan_signature)
        if self.name not in ("POS-01", "POS-02"):
            assert_expected_response(signature("php"), signature("csharp"), label=lambda: ("Selected cases are no longer equivalent"))
        if self.settings["selection"].get("mode") == "configured":
            flags, counts = self.scenario["flags"], []
            source = self.settings["selection"]["case_source"]
            study_field = self.settings["selection"]["study_id_field"]
            for backend in ("php", "csharp"):
                config, data = self.settings["backends"][backend], self.scenario[backend]
                previous_ids = {
                    identifier(field(row, source["id_field"]))
                    for row in worklist(self.settings, self.contexts)
                }
                controls = [{
                    "study_id": sid,
                    "scan": flags["scan"],
                    "attachment": flags["attachment"],
                    "collaboration": flags["collaboration"],
                } for sid in data["study_ids"]]
                payload = payload_from_controls(config["payload_fields"], controls)
                body = self.fetch(
                    backend,
                    "split-response",
                    config["endpoint"].format(case_id=data["case_id"]),
                    payload,
                )
                success(body, config["response_contract"])

                current = worklist(self.settings, self.contexts)
                selected_ids = set(data["study_ids"])
                rows = [
                    row for row in current
                    if identifier(field(row, source["id_field"])) not in previous_ids
                    and identifier(field(row, study_field)) in selected_ids
                ]
                ids = list(dict.fromkeys(
                    identifier(field(row, source["id_field"])) for row in rows
                ))
                assert len(ids) == len(selected_ids), (
                    "New Unassigned case count differs from selected prior count"
                )

                after = self.read(backend, data["case_id"], "after-source")
                destinations = [
                    self.read(backend, cid, f"after-destination-{index}")
                    for index, cid in enumerate(ids)
                ]
                selected = {sid: priors[backend][sid] for sid in selected_ids}
                counts.append(assert_prior_split(
                    before[backend], after, selected, destinations, flags
                ))
                print(f"{self.name} | {backend.upper()} | verified {counts[-1]} API split cases: {ids}")

            assert_expected_response(counts[0], counts[1], label=lambda: (
                "PHP/C# split study counts differ"
            ))
            assert_split_response_comparison(self.name, self.split_responses, self.settings)
            return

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
