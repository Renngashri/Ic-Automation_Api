"""Case attachment API tests."""

import pytest

import base64
import json
import re
import uuid

import requests
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

from input_data import (
    BEARER_TOKEN,
    DOCUMENT_CASE_NUMBERS,
    get_setting,
    load_case_instruction_config,
)



# Test-specific configuration/constants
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
DOCUMENT_INPUTS["second_document"] = dict(
    DOCUMENT_INPUTS["document"],
    url="https://s3.amazonaws.com/r4r-dev-files/v0.1/files/693386__SplitCase.xlsx",
    name="SplitCase.xlsx",
    display_name="UPLOADED SplitCase.xlsx",
)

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
import re as _response_re
import json as _response_json
from time import perf_counter as _response_clock



pytestmark = pytest.mark.usefixtures("capture_swagger_http")


@pytest.mark.parametrize("document_id", [
    pytest.param(
        name,
        id=f"{name}_{label.replace(' ', '_')}",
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
        if name in ("DOC_008", "DOC_009"):
            field_name = DOCUMENT_INPUTS["rename"]["write_field"]
            target = document_pdf_candidates(rows)[0] if rows else None
            if target is None:
                pytest.fail(f"{name}: configured case has no existing PDF attachment to rename")

            submitted = deepcopy(rows)
            index = next(i for i, row in enumerate(submitted) if row["url"] == target["url"])
            original_label = submitted[index]["display_name"]
            replacement_label = (
                "" if name == "DOC_008"
                else "Check <>&\"' / \\ + = % # @ ! ?"
            )
            submitted[index][field_name] = replacement_label
            submitted[index]["display_name"] = replacement_label

            status, body = document_request(
                document_api_contexts["php"], name, cid, "rename_input",
                record_property, payload={"other_attachments": submitted}, settings=settings,
            )
            record_property("actual_status_code", status)
            after = read("rename_readback")

            if name == "DOC_008":
                unchanged = document_metadata_counter(after["attachments"]) == document_metadata_counter(rows)
                assert not (status == settings["success_contract"]["status_code"] and
                            not unchanged), "DOC_008 empty display name changed attachment metadata"
                assert_expected_response(after["guard"], state["guard"],
                                         label="DOC_008 rename changed case identity or status")
            else:
                matching = [row for row in after["attachments"] if row["url"] == target["url"]]
                assert len(matching) == 1, "DOC_009 renamed attachment is missing or duplicated"
                assert matching[0]["display_name"] in (
                    replacement_label, original_label,
                ), "DOC_009 API stored an unexpected display name"

            restored = deepcopy(after["attachments"])
            restore_index = next(i for i, row in enumerate(restored) if row["url"] == target["url"])
            restored[restore_index][field_name] = original_label
            restored[restore_index]["display_name"] = original_label
            restore_status, restore_body = document_request(
                document_api_contexts["php"], name, cid, "rename_restore",
                record_property, payload={"other_attachments": restored}, settings=settings,
            )
            assert 200 <= restore_status < 300, f"DOC_008/009 cleanup returned HTTP {restore_status}: {restore_body}"
            restored_state = read("rename_restored")
            assert_expected_response(restored_state["guard"], state["guard"],
                                    label=f"{name} cleanup changed case identity or status")
            restored_targets = [row for row in restored_state["attachments"] if row["url"] == target["url"]]
            assert len(restored_targets) == 1, f"{name} cleanup lost or duplicated the selected attachment"
            assert restored_targets[0]["display_name"] == original_label, (
                f"{name} cleanup did not restore the original display name"
            )
            record_property("actual_result", f"{name} rename validation completed and original attachment label restored")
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

@pytest.fixture(scope="module")
def instruction_settings():
    return load_case_instruction_config()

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
DOCUMENT_INPUTS["second_document"] = dict(
    DOCUMENT_INPUTS["document"],
    url="https://s3.amazonaws.com/r4r-dev-files/v0.1/files/693386__SplitCase.xlsx",
    name="SplitCase.xlsx",
    display_name="UPLOADED SplitCase.xlsx",
)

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
    """Resolve the configured Unassigned document case number to a live case ID."""
    return discover_document_case(instruction_settings, document_api_contexts)

def discover_document_case(instruction_settings, document_api_contexts, require_pdf=False, minimum_attachments=0,
                           allow_missing=False):
    """Use a configured case number for the requested dashboard, never random discovery."""
    source = deepcopy(instruction_settings["case_source"])
    dashboard = str(source.get("unassigned_status", "Unassigned")).strip()
    dashboard_key = {
        "unassigned": "Unassigned",
        "readytoassign": "Ready to Assign",
        "posted": "Posted",
        "inprogress": "In Progress",
        "completed": "Completed",
    }.get("".join(dashboard.lower().split()), dashboard)

    configured = DOCUMENT_CASE_NUMBERS.get(dashboard_key, "")
    case_numbers = [value.strip() for value in str(configured).split(",") if value.strip()]
    if not case_numbers:
        message = f"Configure DOCUMENT_CASE_NUMBERS['{dashboard_key}'] in ic_config.json"
        if allow_missing:
            return None
        pytest.skip(message)

    params = source.setdefault("params", {})
    if "fetch_sequence" in params:
        params["fetch_sequence"] = "false"
    page_size = min(int(params.get("limit", 100)), 100)
    maximum = int(params.get("limit", 5000))
    start = int(params.get("offset", 0))

    listed = {}
    for offset in range(start, start + maximum, page_size):
        params.update(limit=page_size, offset=offset)
        documents = fetch_case_documents(instruction_settings, document_api_contexts, source)
        for body in documents:
            for record in json_path(body, source["records_path"]):
                if not isinstance(record, dict):
                    continue
                number = record.get("case_number", record.get("caseNumber", record.get("casenumber", "")))
                if str(number).strip() in case_numbers:
                    cid = record.get(source["id_field"])
                    if str(cid).isdigit():
                        listed[str(number).strip()] = int(cid)
        if sum(len(json_path(body, source["records_path"])) for body in documents) < page_size:
            break

    for case_number in case_numbers:
        cid = listed.get(case_number)
        if cid is None:
            continue
        response = checked_api_call(document_api_contexts["php"].get,
            DOCUMENT_INPUTS["endpoint"].format(case_id=cid), allow_business_errors=True,
            params=instruction_settings["detail_params"],
            timeout=DOCUMENT_INPUTS["timeout_ms"], max_redirects=0)
        assert response.status == 200, f"Configured document case {case_number} GET returned HTTP {response.status}"
        body = response.json()
        result = body.get("response", {})
        if result.get("error") == 1 and "case not found" in str(result.get("message", "")).lower():
            continue
        state = document_snapshot(body, cid, instruction_settings)
        if len(state["attachments"]) < minimum_attachments:
            continue
        if require_pdf and not document_pdf_candidates(state["attachments"]):
            continue
        print(f"Documents: configured {dashboard} case_number={case_number} case_id={cid}", flush=True)
        return cid

    if require_pdf or minimum_attachments:
        pytest.skip(f"Configured cases for {dashboard} do not have the required existing attachments")
    if allow_missing:
        return None
    pytest.skip(
        f"No eligible configured {dashboard} document case was found: "
        f"{', '.join(case_numbers)}"
    )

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
    elif name in ("DOC_006", "DOC_007", "DOC_010"):
        raise AssertionError("DOC_006, DOC_007 and DOC_010 only verify existing API responses; write requests are disabled")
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
                assert_expected_response(after, before,
                                        label="Completed case accepted an attachment or changed existing metadata")
                assert isinstance(body, dict) and body, "Expected a Completed-case rejection response"

                contract = scoped["success_contract"]
                if status == 200:
                    error = field(body, contract["error_path"])
                    assert type(error) is int and error != contract["error_value"], (
                        "Completed-case attachment update reported business success"
                    )
                else:
                    assert status in (400, 403, 409, 422), (
                        f"Completed-case attachment update must be rejected; HTTP {status}"
                    )

                assert re.search(r"complet|status|not allowed|cannot|not permitted|read.?only",
                                 json.dumps(body), re.I), (
                    "Rejection message does not establish that Completed cases cannot receive attachments"
                )
                record_property("completed_attachment_rejection", True)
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
