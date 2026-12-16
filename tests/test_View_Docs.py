import json
import os
import re
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlsplit

import pytest
import requests
from dotenv import load_dotenv

with (Path(__file__).resolve().parents[1] / "config.json").open(encoding="utf-8") as config_file:
    _config_file = json.load(config_file)
CONFIG = _config_file["CONFIG"]
_LIVE_VIEW_DOCS = _config_file["LIVE_CASE_INPUTS"].get("view_docs") or {}
for _scenario, _input in _LIVE_VIEW_DOCS.items():
    if _scenario in CONFIG["view_docs"]["test_cases"]:
        CONFIG["view_docs"]["test_cases"][_scenario].update(_input)

# Unassigned

PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")

VIEW_DOCS_CONFIG = CONFIG["view_docs"]
pytestmark = pytest.mark.live


@pytest.fixture
def api_activity(request):
    calls = []
    request.node.api_activity = calls

    def add_call(call):
        calls.append(call)

    def append_response_message(message):
        if not calls:
            raise RuntimeError("Cannot add a response message before an API call.")
        current = calls[-1].get("response_message", "")
        calls[-1]["response_message"] = f"{current}\n{message}" if current else message

    def append_inputs(inputs):
        if not calls:
            raise RuntimeError("Cannot add inputs before an API call.")
        calls[-1].setdefault("inputs", {}).update(inputs)

    add_call.append_response_message = append_response_message
    add_call.append_inputs = append_inputs
    add_call.calls = calls
    return add_call


class NoReportAttachments(Exception):
    """The worklist has cases, but none has attachment records."""


def pass_when_no_report_attachments(test_function):
    @wraps(test_function)
    def run(*args, **kwargs):
        try:
            return test_function(*args, **kwargs)
        except NoReportAttachments:
            pytest.skip("No report attachments are available; attachment checks were not exercised.")

    return run


def worklist_section(test_case_id):
    test_config = VIEW_DOCS_CONFIG["test_cases"].get(test_case_id, {})
    return test_config.get("worklist_section", "Unassigned")


def configured_test_case(test_case_id):
    return pytest.param(
        test_case_id,
        VIEW_DOCS_CONFIG["test_cases"][test_case_id],
        id=test_case_id,
    )


@pytest.fixture(scope="module")
def view_docs_base_url():
    base_url = os.getenv("UAT_BASE_URL")
    assert base_url, "UAT_BASE_URL must be set in the environment."
    return base_url


@pytest.fixture(scope="module")
def view_docs_context(view_docs_base_url):
    api_token = os.getenv("UAT_API_TOKEN")
    assert api_token, "UAT_API_TOKEN must be set in the environment."

    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {api_token}"
    return {
        "session": session,
        "base_url": view_docs_base_url,
        "analytics_base_url": os.getenv("ANALYTICS_UAT_BASE_URL", "").rstrip("/"),
    }


def api_url(base_url, path):
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def response_message(response, body=None):
    if body is None:
        try:
            body = response.json()
        except ValueError:
            body = None

    if isinstance(body, dict):
        candidates = [body]
        nested_response = body.get("response")
        if isinstance(nested_response, dict):
            candidates.insert(0, nested_response)
        for candidate in candidates:
            for field in ("message", "Message", "sys_msg", "detail"):
                message = candidate.get(field)
                if message:
                    return str(message)
        return json.dumps(body, ensure_ascii=False)
    elif isinstance(body, list):
        return json.dumps(body, ensure_ascii=False)
    elif body is not None:
        return str(body)

    content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
    if content_type.lower() == "application/pdf":
        return "No textual response message (application/pdf)."
    response_text = response.text.strip()
    if response_text:
        return response_text
    if content_type:
        return content_type
    return response.reason or "No response message"


def value_at_path(data, path):
    for key in path:
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


def extract_worklist_cases(body, worklist, test_case_id):
    """Validate the configured worklist envelope and return its case list."""
    case_config = VIEW_DOCS_CONFIG["test_cases"][test_case_id]
    content_field = case_config.get(
        "worklist_content_field", VIEW_DOCS_CONFIG["worklist_content_field"]
    )
    assert isinstance(body, dict), (
        f"{test_case_id}: {worklist} worklist response must be a JSON object."
    )
    cases = body.get(content_field)
    assert isinstance(cases, list), (
        f"{test_case_id}: {worklist} worklist field {content_field!r} must be a list."
    )
    case_id_field = VIEW_DOCS_CONFIG["case_id_field"]
    required_fields = case_config.get(
        "worklist_required_case_fields", [case_id_field]
    )
    for index, case in enumerate(cases):
        assert isinstance(case, dict), (
            f"{test_case_id}: {worklist} worklist case {index} must be a JSON object."
        )
        missing = [field for field in required_fields if case.get(field) in (None, "")]
        assert not missing, (
            f"{test_case_id}: {worklist} worklist case {index} is missing required "
            f"field(s) {missing}."
        )
    return cases


def attachment_url_is_listed(case, attachment_url):
    """Check that attachment metadata links the URL to this case."""
    raw_urls = case.get(VIEW_DOCS_CONFIG["attachment_urls_field"])
    if raw_urls is None:
        raw_attachments = case.get(VIEW_DOCS_CONFIG["attachments_field"])
        if isinstance(raw_attachments, str):
            try:
                raw_attachments = json.loads(raw_attachments)
            except ValueError:
                return False
        return isinstance(raw_attachments, list) and any(
            isinstance(item, dict) and item.get("url") == attachment_url
            for item in raw_attachments
        )
    normalized = str(raw_urls).replace("\\/", "/")
    try:
        decoded = json.loads(normalized)
    except (TypeError, ValueError):
        decoded = None
    if isinstance(decoded, list):
        return str(attachment_url).replace("\\/", "/") in {
            str(url).replace("\\/", "/") for url in decoded
        }
    if isinstance(decoded, dict):
        decoded_urls = decoded.get("urls", decoded.get("url", []))
        if isinstance(decoded_urls, str):
            decoded_urls = [decoded_urls]
        if isinstance(decoded_urls, list):
            return str(attachment_url).replace("\\/", "/") in {
                str(url).replace("\\/", "/") for url in decoded_urls
            }
    return str(attachment_url).replace("\\/", "/") in normalized


def validate_pdf_content(content, pdf_config, test_case_id):
    """Reject non-PDF, truncated, and structurally malformed PDF responses."""
    signature = pdf_config["header_signature"]
    assert content.startswith(signature), (
        f"{test_case_id}: response does not begin with a PDF signature."
    )
    assert re.match(rb"%PDF-\d\.\d", content[:16]), (
        f"{test_case_id}: PDF header has no supported version marker."
    )
    eof_match = re.search(rb"startxref\s+(\d+)\s+%%EOF\s*$", content)
    assert eof_match, (
        f"{test_case_id}: PDF is truncated or missing a final startxref/%%EOF section."
    )
    xref_offset = int(eof_match.group(1))
    assert 0 <= xref_offset < eof_match.start(), (
        f"{test_case_id}: PDF startxref points outside the document."
    )
    xref_target = content[xref_offset:xref_offset + 64].lstrip()
    assert xref_target.startswith(b"xref") or re.match(
        rb"\d+\s+\d+\s+obj\b", xref_target
    ), f"{test_case_id}: PDF startxref does not point to a cross-reference section."


def record_api_activity(
    api_activity, operation, method, url, response, inputs, body=None
):
    parsed_url = urlsplit(url)
    api_activity(
        {
            "operation": operation,
            "method": method,
            "url": f"{parsed_url.netloc}{parsed_url.path}",
            "http_status": response.status_code,
            "inputs": inputs,
            "response_message": response_message(response, body),
        }
    )


def get_worklist_cases(
    context, worklist, expected_status, api_activity, test_case_id
):
    config = VIEW_DOCS_CONFIG
    path = config["worklist_path"].format(
        worklist=worklist,
        imaging_center_id=CONFIG["img_center_id"],
    )
    url = api_url(context["base_url"], path)
    inputs = {"imaging_center_id": CONFIG["img_center_id"]}
    response = context["session"].request(
        config["worklist_method"],
        url,
        timeout=CONFIG["request_timeout_seconds"],
    )
    try:
        body = response.json()
    except ValueError:
        body = None
    record_api_activity(
        api_activity,
        f"Retrieve {worklist} worklist cases ({test_case_id})",
        config["worklist_method"],
        url,
        response,
        inputs,
        body,
    )
    assert response.status_code == expected_status, (
        f"{worklist} worklist returned HTTP {response.status_code}; "
        f"expected {expected_status}."
    )
    response.raise_for_status()

    if body is None:
        body = response.json()
    return extract_worklist_cases(body, worklist, test_case_id)


def eligible_case_attachments(case):
    config = VIEW_DOCS_CONFIG
    attachment_urls = case.get(config["attachment_urls_field"])
    attachments = case.get(config["attachments_field"])
    if attachments is None or attachments == [] or attachments == "":
        return []

    if isinstance(attachments, str):
        attachments = json.loads(attachments)
    assert isinstance(attachments, list), (
        f"{config['attachments_field']} must be a list or JSON-encoded list."
    )
    for index, attachment in enumerate(attachments):
        assert isinstance(attachment, dict), (
            f"{config['attachments_field']} entry {index} must be an object."
        )
        assert isinstance(attachment.get("url"), str) and attachment["url"].strip(), (
            f"{config['attachments_field']} entry {index} has no valid URL."
        )

    normalized_urls = (
        str(attachment_urls).replace("\\/", "/")
        if attachment_urls is not None
        else None
    )
    return [
        attachment
        for attachment in attachments
        if isinstance(attachment, dict)
        and attachment.get("url")
        and (
            normalized_urls is None
            or attachment["url"] in normalized_urls
        )
    ]


def select_attached_case(
    context,
    worklist,
    expected_status,
    api_activity,
    test_case_id,
    attachment_filter=None,
):
    cases = get_worklist_cases(
        context,
        worklist,
        expected_status,
        api_activity,
        test_case_id,
    )
    case_id_field = VIEW_DOCS_CONFIG["case_id_field"]
    candidates = []
    for case in cases:
        if not isinstance(case, dict) or case.get(case_id_field) is None:
            continue
        attachments = eligible_case_attachments(case)
        if attachment_filter is not None:
            attachments = [
                attachment
                for attachment in attachments
                if attachment_filter(attachment)
            ]
        if attachments:
            candidates.append((case, attachments))

    cases_with_ids = [
        case for case in cases
        if isinstance(case, dict) and case.get(case_id_field) is not None
    ]
    if not candidates and cases_with_ids and all(
        not case.get(VIEW_DOCS_CONFIG["attachments_field"])
        for case in cases_with_ids
    ):
        api_activity.append_response_message(
            f"No report attachments found in the {worklist} worklist. "
            "Attachment-dependent validation was not performed."
        )
        raise NoReportAttachments

    assert candidates, (
        f"{test_case_id}: no {worklist} case with a usable attachment "
        "matched the configured selection criteria."
    )
    test_config = VIEW_DOCS_CONFIG['test_cases'].get(test_case_id, {})
    controlled = test_config.get('controlled_case_id')
    controlled_attachment = test_config.get('controlled_attachment_url')
    if not controlled:
        pytest.skip(f"Configure controlled_view_docs.{test_case_id}.controlled_case_id")
    case = next((item for item in candidates if str(item[0][case_id_field]) == str(controlled)), None)
    if case is None:
        pytest.skip(f"Configured case ID {controlled} was not found for {test_case_id}")
    case, attachments = case
    attachment = next((item for item in attachments
                       if not controlled_attachment or item.get('url') == controlled_attachment), None)
    if attachment is None:
        pytest.skip(f"Configured attachment was not found for {test_case_id}")
    metadata_fields = VIEW_DOCS_CONFIG["attachment_metadata_fields"]
    api_activity.append_inputs(
        {
            "selected_case_id": case[case_id_field],
            "selected_attachment_details": {
                field: attachment.get(field)
                for field in metadata_fields
                if field in attachment
            },
        }
    )
    return case, attachment


# Unassigned


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_001")],
)
@pass_when_no_report_attachments
def test_DOC_001_retrieve_unassigned_case_details(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve one random attached case from the Unassigned worklist."""
    case, _ = select_random_attached_case(
        view_docs_context,
        test_config["worklist"],
        test_config["expected_status"],
        api_activity,
        test_case_id,
    )
    required_fields = test_config["required_case_fields"]
    assert all(case.get(field) is not None for field in required_fields), (
        f"{test_case_id}: no case contained the required fields "
        f"{required_fields}."
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_002")],
)
@pass_when_no_report_attachments
def test_DOC_002_attachment_details_are_returned_correctly(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify metadata on an attachment from one random Unassigned case."""
    metadata_fields = VIEW_DOCS_CONFIG[
        test_config["required_attachment_metadata_fields"]
    ]
    non_empty_fields = VIEW_DOCS_CONFIG[
        "non_empty_attachment_metadata_fields"
    ]
    case, attachment = select_random_attached_case(
        view_docs_context,
        test_config["worklist"],
        test_config["expected_status"],
        api_activity,
        test_case_id,
        attachment_filter=lambda candidate: (
            all(field in candidate for field in metadata_fields)
            and all(candidate.get(field) for field in non_empty_fields)
        ),
    )
    missing_fields = [field for field in metadata_fields if field not in attachment]
    assert not missing_fields, (
        f"{test_case_id}: selected attachment metadata is missing fields "
        f"{missing_fields}."
    )
    empty_fields = [field for field in non_empty_fields if not attachment.get(field)]
    assert not empty_fields, (
        f"{test_case_id}: selected attachment has empty required metadata "
        f"fields {empty_fields}."
    )

    optional_fields = VIEW_DOCS_CONFIG["optional_attachment_metadata_fields"]
    returned_optional_fields = set(attachment).intersection(optional_fields)
    assert all(attachment[field] is not None for field in returned_optional_fields), (
        f"{test_case_id}: optional attachment metadata contains null values."
    )

    attachment_urls = case.get(VIEW_DOCS_CONFIG["attachment_urls_field"])
    if attachment_urls is not None:
        assert attachment["url"] in str(attachment_urls).replace("\\/", "/"), (
            f"{test_case_id}: attachment URL does not match the case URL list."
        )
    api_activity.append_inputs(
        {
            "selected_case_id": case[VIEW_DOCS_CONFIG["case_id_field"]],
            "verified_attachment_details": {
                field: attachment.get(field)
                for field in metadata_fields
            },
            "optional_attachment_details": {
                field: attachment[field]
                for field in returned_optional_fields
            },
        }
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_003")],
)
@pass_when_no_report_attachments
def test_DOC_003_retrieve_readable_pdf_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve a PDF from one random attached Unassigned case."""
    pdf_config = VIEW_DOCS_CONFIG[test_config["file_content_type_config"]]
    extensions = tuple(
        f".{extension.lstrip('.').lower()}"
        for extension in test_config["attachment_file_extensions"]
    )
    case, attachment = select_random_attached_case(
        view_docs_context,
        test_config["worklist"],
        test_config["expected_status"],
        api_activity,
        test_case_id,
        attachment_filter=lambda candidate: urlsplit(
            candidate["url"]
        ).path.lower().endswith(extensions),
    )
    file_url = attachment["url"]
    assert attachment_url_is_listed(case, file_url), (
        f"{test_case_id}: selected PDF URL is not listed on the selected case."
    )
    assert urlsplit(file_url).path.lower().endswith(
        tuple(pdf_config["file_extensions"])
    ), f"{test_case_id}: configured document URL is not a PDF URL."
    api_activity.append_inputs(
        {"selected_case_id": case[VIEW_DOCS_CONFIG["case_id_field"]]}
    )
    response = view_docs_context["session"].request(
        VIEW_DOCS_CONFIG["file_content_method"],
        api_url(view_docs_context["base_url"], VIEW_DOCS_CONFIG["file_content_path"]),
        json={VIEW_DOCS_CONFIG["file_url_field"]: file_url},
        timeout=CONFIG["request_timeout_seconds"],
    )
    record_api_activity(
        api_activity,
        f"Retrieve attachment content ({test_case_id})",
        VIEW_DOCS_CONFIG["file_content_method"],
        api_url(
            view_docs_context["base_url"],
            VIEW_DOCS_CONFIG["file_content_path"],
        ),
        response,
        {
            VIEW_DOCS_CONFIG["file_url_field"]: file_url,
            "selected_case_id": case[
                VIEW_DOCS_CONFIG["case_id_field"]
            ],
        },
    )
    assert response.status_code == test_config["file_content_expected_status"], (
        f"{test_case_id}: getfilecontent returned HTTP {response.status_code}; "
        f"expected {test_config['file_content_expected_status']}."
    )
    response.raise_for_status()

    content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
    assert content_type.lower() in {
        accepted_type.lower() for accepted_type in pdf_config["content_types"]
    }, (
        f"{test_case_id}: unexpected document Content-Type {content_type!r}; "
        f"response body length was {len(response.content)} bytes."
    )
    validate_pdf_content(response.content, pdf_config, test_case_id)


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_004")],
)
@pass_when_no_report_attachments
def test_DOC_004_invalid_file_url_returns_error_without_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify an invalid file URL returns an error, not document content."""
    case, _ = select_random_attached_case(
        view_docs_context,
        test_config["worklist"],
        test_config["worklist_expected_status"],
        api_activity,
        test_case_id,
    )
    pdf_config = VIEW_DOCS_CONFIG[test_config["file_content_type_config"]]
    request_url = api_url(
        view_docs_context["base_url"],
        VIEW_DOCS_CONFIG["file_content_path"],
    )
    invalid_urls = [
        ("malformed URL", test_config["file_url"]),
        # Reserved .invalid host simulates an expired or inaccessible file URL.
        ("inaccessible URL", "https://expired-attachment.invalid/report.pdf"),
        ("unsupported file type", "https://files.example.invalid/report.txt"),
    ]
    for scenario, file_url in invalid_urls:
        payload = {VIEW_DOCS_CONFIG["file_url_field"]: file_url}
        response = view_docs_context["session"].request(
            VIEW_DOCS_CONFIG["file_content_method"],
            request_url,
            json=payload,
            timeout=CONFIG["request_timeout_seconds"],
        )
        record_api_activity(
            api_activity,
            f"Reject {scenario} ({test_case_id})",
            VIEW_DOCS_CONFIG["file_content_method"],
            request_url,
            response,
            {**payload, "selected_case_id": case[VIEW_DOCS_CONFIG["case_id_field"]]},
        )

        content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
        assert content_type.lower() not in {
            accepted_type.lower() for accepted_type in pdf_config["content_types"]
        }, f"{test_case_id}: {scenario} unexpectedly returned a PDF."
        assert not response.content.startswith(pdf_config["header_signature"]), (
            f"{test_case_id}: {scenario} returned PDF document content."
        )

        if response.status_code in test_config["expected_error_statuses"]:
            continue

        assert response.status_code == test_config["http_200_error_status"], (
            f"{test_case_id}: {scenario} expected an HTTP error or JSON error; "
            f"received HTTP {response.status_code}."
        )
        try:
            body = response.json()
        except ValueError:
            pytest.fail(
                f"{test_case_id}: {scenario} returned HTTP {response.status_code} "
                "without a structured error body."
            )

        error_message = next(
            (body[field] for field in test_config["error_message_fields"]
             if isinstance(body, dict) and body.get(field)), None
        )
        assert error_message, (
            f"{test_case_id}: {scenario} response had no configured error message."
        )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_005")],
)
@pass_when_no_report_attachments
def test_DOC_005_missing_or_empty_fileurl_is_rejected(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify missing and empty fileurl inputs receive validation errors."""
    case, _ = select_random_attached_case(
        view_docs_context,
        test_config["worklist"],
        test_config["worklist_expected_status"],
        api_activity,
        test_case_id,
    )
    request_url = api_url(
        view_docs_context["base_url"],
        VIEW_DOCS_CONFIG["file_content_path"],
    )
    for request_config in test_config["requests"]:
        payload = {}
        if request_config["include_file_url"]:
            payload[VIEW_DOCS_CONFIG["file_url_field"]] = request_config[
                "file_url_value"
            ]
        payload["selected_case_id"] = case[
            VIEW_DOCS_CONFIG["case_id_field"]
        ]
        request_payload = {
            key: value
            for key, value in payload.items()
            if key != "selected_case_id"
        }

        response = view_docs_context["session"].request(
            VIEW_DOCS_CONFIG["file_content_method"],
            request_url,
            json=request_payload,
            timeout=CONFIG["request_timeout_seconds"],
        )
        try:
            body = response.json()
        except ValueError:
            body = None
        record_api_activity(
            api_activity,
            f"Validate {request_config['case']} ({test_case_id})",
            VIEW_DOCS_CONFIG["file_content_method"],
            request_url,
            response,
            {
                **request_payload,
                "selected_case_id": payload["selected_case_id"],
            },
            body,
        )

        assert response.status_code == test_config["expected_http_status"], (
            f"{test_case_id} {request_config['case']}: expected HTTP "
            f"{test_config['expected_http_status']}, got {response.status_code}."
        )
        assert value_at_path(body, test_config["error_flag_path"]) == (
            test_config["expected_error_flag"]
        ), f"{test_case_id} {request_config['case']}: response is not an API error."
        assert value_at_path(body, test_config["error_message_path"]) == (
            test_config["expected_error_message"]
        ), f"{test_case_id} {request_config['case']}: unexpected validation message."


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_006")],
)
def test_DOC_006_invalid_case_id_is_absent_from_unassigned_worklist(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify the configured invalid ID is absent from the Unassigned response."""
    cases = get_worklist_cases(
        view_docs_context,
        test_config["worklist"],
        test_config["expected_status"],
        api_activity,
        test_case_id,
    )
    invalid_case_id = str(test_config["invalid_case_id"])
    matching_cases = [
        case
        for case in cases
        if isinstance(case, dict)
        and str(case.get(VIEW_DOCS_CONFIG["case_id_field"])) == invalid_case_id
    ]
    assert not matching_cases, (
        f"{test_case_id}: invalid case ID {invalid_case_id!r} unexpectedly "
        f"appeared in the {test_config['worklist']} worklist."
    )
    detail_path = CONFIG["update_physicians"]["case_detail_path"].format(
        case_id=quote(invalid_case_id, safe="")
    )
    detail_base_url = view_docs_context["analytics_base_url"] or view_docs_context["base_url"]
    detail_url = api_url(detail_base_url, detail_path)
    detail_response = view_docs_context["session"].get(
        detail_url, timeout=CONFIG["request_timeout_seconds"]
    )
    try:
        detail_body = detail_response.json()
    except ValueError:
        detail_body = None
    record_api_activity(
        api_activity,
        f"Get invalid case details ({test_case_id})",
        "GET",
        detail_url,
        detail_response,
        {"case_id": invalid_case_id},
        detail_body,
    )
    assert detail_response.status_code in (400, 404, 422) or (
        detail_response.status_code == 200 and isinstance(detail_body, dict)
    ), (
        f"{test_case_id}: invalid case detail request returned HTTP "
        f"{detail_response.status_code}, expected an error response."
    )
    if detail_response.status_code == 200:
        response_obj = detail_body.get("response", {})
        is_error = (
            isinstance(response_obj, dict) and response_obj.get("error") not in (None, 0, False)
        ) or bool(detail_body.get("error")) or bool(detail_body.get("message") and "error" in str(detail_body.get("message")).lower())
        detail_object = value_at_path(
            detail_body, CONFIG["update_physicians"].get("case_detail_object_path", ["data"])
        )
        assert is_error and not isinstance(detail_object, dict), (
            f"{test_case_id}: invalid case ID returned HTTP 200 without a clear "
            "error response or included case details."
        )
    api_activity.append_inputs({"checked_invalid_case_id": invalid_case_id})
    api_activity.append_response_message(
        f"Test validation: I couldn't take this case ID "
        f"({invalid_case_id}); it is invalid and absent from the worklist."
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_007")],
)
@pass_when_no_report_attachments
def test_DOC_007_case_and_document_apis_require_authentication(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify case and document APIs reject requests without authentication."""
    config = VIEW_DOCS_CONFIG
    selected_case, selected_attachment = select_random_attached_case(
        view_docs_context,
        test_config["worklist"],
        test_config["worklist_expected_status"],
        api_activity,
        test_case_id,
    )
    worklist_url = api_url(
        view_docs_context["base_url"],
        config["worklist_path"].format(
            worklist=test_config["worklist"],
            imaging_center_id=CONFIG["img_center_id"],
        ),
    )
    unauthenticated_session = requests.Session()
    get_response = unauthenticated_session.request(
        config["worklist_method"],
        worklist_url,
        timeout=CONFIG["request_timeout_seconds"],
    )
    record_api_activity(
        api_activity,
        f"Unauthenticated case request ({test_case_id})",
        config["worklist_method"],
        worklist_url,
        get_response,
        {"imaging_center_id": CONFIG["img_center_id"]},
    )
    assert get_response.status_code in test_config["unauthorized_statuses"], (
        f"{test_case_id}: unauthenticated case API returned HTTP "
        f"{get_response.status_code}."
    )
    try:
        unauth_worklist_body = get_response.json()
    except ValueError:
        unauth_worklist_body = None
    assert not (
        isinstance(unauth_worklist_body, dict)
        and isinstance(unauth_worklist_body.get(config["worklist_content_field"]), list)
    ), f"{test_case_id}: unauthenticated response exposed worklist data."

    document_url = api_url(view_docs_context["base_url"], config["file_content_path"])
    file_url = selected_attachment["url"]
    payload = {config["file_url_field"]: file_url}
    post_response = unauthenticated_session.request(
        config["file_content_method"],
        document_url,
        json=payload,
        timeout=CONFIG["request_timeout_seconds"],
    )
    record_api_activity(
        api_activity,
        f"Unauthenticated document request ({test_case_id})",
        config["file_content_method"],
        document_url,
        post_response,
        payload,
    )
    assert post_response.status_code in test_config["unauthorized_statuses"], (
        f"{test_case_id}: unauthenticated document API returned HTTP "
        f"{post_response.status_code}."
    )
    try:
        unauth_document_body = post_response.json()
    except ValueError:
        unauth_document_body = None
    pdf_config = config[test_config["file_content_type_config"]]
    assert post_response.headers.get("Content-Type", "").split(";", 1)[0].lower() not in {
        accepted.lower() for accepted in pdf_config["content_types"]
    }, f"{test_case_id}: unauthenticated API returned a document Content-Type."
    assert not post_response.content.startswith(pdf_config["header_signature"]), (
        f"{test_case_id}: unauthenticated API returned document content."
    )
    assert not isinstance(unauth_document_body, list), (
        f"{test_case_id}: unauthenticated API returned document data."
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_008")],
)
def test_DOC_008_case_without_attachments_returns_empty_attachment_fields(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify one random case has no attachment URLs or attachment records."""
    cases = get_worklist_cases(
        view_docs_context,
        test_config["worklist"],
        test_config["expected_status"],
        api_activity,
        test_case_id,
    )
    expected_value = test_config["expected_attachment_value"]
    candidates = [
        case
        for case in cases
        if isinstance(case, dict)
        and case.get(VIEW_DOCS_CONFIG["case_id_field"]) is not None
        and all(
            case.get(field) is expected_value
            for field in test_config["attachment_fields"]
        )
    ]
    assert candidates, (
        f"{test_case_id}: no case had all required attachment fields explicitly "
        f"set to {expected_value!r}: {test_config['attachment_fields']}."
    )

    controlled = test_config.get('controlled_case_id')
    if not controlled:
        pytest.skip(f"Configure controlled_view_docs.{test_case_id}.controlled_case_id")
    case = next((item for item in candidates
                 if str(item.get(VIEW_DOCS_CONFIG['case_id_field'])) == str(controlled)), None)
    if case is None:
        pytest.skip(f"Configured case ID {controlled} was not found for {test_case_id}")
    attachment_details = {
        field: {
            "value": case.get(field),
            "present_in_response": field in case,
        }
        for field in test_config["attachment_fields"]
    }
    field_explanations = [
        f"{field}={case.get(field)!r} "
        f"({'present' if field in case else 'omitted'} in the response)"
        for field in test_config["attachment_fields"]
    ]
    no_attachments_reason = (
        "No attachments: " + "; ".join(field_explanations) + "."
    )
    api_activity.append_inputs(
        {
            "selected_case_id": case[VIEW_DOCS_CONFIG["case_id_field"]],
            "attachment_fields": attachment_details,
            "no_attachments_reason": no_attachments_reason,
        }
    )


# ReadyToAssign


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_009")],
)
def test_DOC_009_retrieve_readytoassign_case_details(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve one random attached Ready to Assign case."""
    test_DOC_001_retrieve_unassigned_case_details(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_010")],
)
def test_DOC_010_attachment_details_are_returned_correctly(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify attachment metadata from a Ready to Assign case."""
    test_DOC_002_attachment_details_are_returned_correctly(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_011")],
)
def test_DOC_011_retrieve_readable_pdf_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve a readable PDF from a Ready to Assign case."""
    test_DOC_003_retrieve_readable_pdf_document(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_012")],
)
def test_DOC_012_invalid_file_url_returns_error_without_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify an invalid file URL returns an error."""
    test_DOC_004_invalid_file_url_returns_error_without_document(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_013")],
)
def test_DOC_013_missing_or_empty_fileurl_is_rejected(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify missing and empty file URLs are rejected."""
    test_DOC_005_missing_or_empty_fileurl_is_rejected(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_014")],
)
def test_DOC_014_invalid_case_id_is_absent_from_readytoassign_worklist(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify an invalid case ID is absent from the Ready to Assign worklist."""
    test_DOC_006_invalid_case_id_is_absent_from_unassigned_worklist(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_015")],
)
def test_DOC_015_case_and_document_apis_require_authentication(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify case and document APIs require authentication."""
    test_DOC_007_case_and_document_apis_require_authentication(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_016")],
)
def test_DOC_016_case_without_attachments_returns_empty_attachment_fields(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify a Ready to Assign case without attachments has empty fields."""
    test_DOC_008_case_without_attachments_returns_empty_attachment_fields(
        view_docs_context, api_activity, test_case_id, test_config
    )


# On Hold


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_017")],
)
def test_DOC_017_retrieve_case_details(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve one random attached case."""
    test_DOC_001_retrieve_unassigned_case_details(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_018")],
)
def test_DOC_018_attachment_details_are_returned_correctly(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify attachment metadata."""
    test_DOC_002_attachment_details_are_returned_correctly(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_019")],
)
def test_DOC_019_retrieve_readable_pdf_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve a readable PDF."""
    test_DOC_003_retrieve_readable_pdf_document(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_020")],
)
def test_DOC_020_invalid_file_url_returns_error_without_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify an invalid file URL returns an error."""
    test_DOC_004_invalid_file_url_returns_error_without_document(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_021")],
)
def test_DOC_021_missing_or_empty_fileurl_is_rejected(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify missing and empty file URLs are rejected."""
    test_DOC_005_missing_or_empty_fileurl_is_rejected(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_022")],
)
def test_DOC_022_invalid_case_id_is_absent_from_worklist(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify an invalid case ID is absent from the worklist."""
    test_DOC_006_invalid_case_id_is_absent_from_unassigned_worklist(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_023")],
)
def test_DOC_023_case_and_document_apis_require_authentication(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify case and document APIs require authentication."""
    test_DOC_007_case_and_document_apis_require_authentication(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_024")],
)
def test_DOC_024_case_without_attachments_returns_empty_attachment_fields(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify a case without attachments has empty fields."""
    test_DOC_008_case_without_attachments_returns_empty_attachment_fields(
        view_docs_context, api_activity, test_case_id, test_config
    )


# Posted


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_025")],
)
def test_DOC_025_retrieve_case_details(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve one random attached case."""
    test_DOC_001_retrieve_unassigned_case_details(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_026")],
)
def test_DOC_026_attachment_details_are_returned_correctly(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify attachment metadata."""
    test_DOC_002_attachment_details_are_returned_correctly(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_027")],
)
def test_DOC_027_retrieve_readable_pdf_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve a readable PDF."""
    test_DOC_003_retrieve_readable_pdf_document(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_028")],
)
def test_DOC_028_invalid_file_url_returns_error_without_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify an invalid file URL returns an error."""
    test_DOC_004_invalid_file_url_returns_error_without_document(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_029")],
)
def test_DOC_029_missing_or_empty_fileurl_is_rejected(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify missing and empty file URLs are rejected."""
    test_DOC_005_missing_or_empty_fileurl_is_rejected(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_030")],
)
def test_DOC_030_invalid_case_id_is_absent_from_worklist(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify an invalid case ID is absent from the worklist."""
    test_DOC_006_invalid_case_id_is_absent_from_unassigned_worklist(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_031")],
)
def test_DOC_031_case_and_document_apis_require_authentication(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify case and document APIs require authentication."""
    test_DOC_007_case_and_document_apis_require_authentication(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_032")],
)
def test_DOC_032_case_without_attachments_returns_empty_attachment_fields(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify a case without attachments has empty fields."""
    test_DOC_008_case_without_attachments_returns_empty_attachment_fields(
        view_docs_context, api_activity, test_case_id, test_config
    )


# In Progress


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_033")],
)
def test_DOC_033_retrieve_case_details(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve one random attached case."""
    test_DOC_001_retrieve_unassigned_case_details(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_034")],
)
def test_DOC_034_attachment_details_are_returned_correctly(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify attachment metadata."""
    test_DOC_002_attachment_details_are_returned_correctly(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_035")],
)
def test_DOC_035_retrieve_readable_pdf_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve a readable PDF."""
    test_DOC_003_retrieve_readable_pdf_document(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_036")],
)
def test_DOC_036_invalid_file_url_returns_error_without_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify an invalid file URL returns an error."""
    test_DOC_004_invalid_file_url_returns_error_without_document(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_037")],
)
def test_DOC_037_missing_or_empty_fileurl_is_rejected(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify missing and empty file URLs are rejected."""
    test_DOC_005_missing_or_empty_fileurl_is_rejected(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_038")],
)
def test_DOC_038_invalid_case_id_is_absent_from_worklist(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify an invalid case ID is absent from the worklist."""
    test_DOC_006_invalid_case_id_is_absent_from_unassigned_worklist(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_039")],
)
def test_DOC_039_case_and_document_apis_require_authentication(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify case and document APIs require authentication."""
    test_DOC_007_case_and_document_apis_require_authentication(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_040")],
)
def test_DOC_040_case_without_attachments_returns_empty_attachment_fields(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify a case without attachments has empty fields."""
    test_DOC_008_case_without_attachments_returns_empty_attachment_fields(
        view_docs_context, api_activity, test_case_id, test_config
    )


# Completed


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_041")],
)
def test_DOC_041_retrieve_case_details(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve one random attached case."""
    test_DOC_001_retrieve_unassigned_case_details(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_042")],
)
def test_DOC_042_attachment_details_are_returned_correctly(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify attachment metadata."""
    test_DOC_002_attachment_details_are_returned_correctly(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_043")],
)
def test_DOC_043_retrieve_readable_pdf_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve a readable PDF."""
    test_DOC_003_retrieve_readable_pdf_document(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_044")],
)
def test_DOC_044_invalid_file_url_returns_error_without_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify an invalid file URL returns an error."""
    test_DOC_004_invalid_file_url_returns_error_without_document(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_045")],
)
def test_DOC_045_missing_or_empty_fileurl_is_rejected(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify missing and empty file URLs are rejected."""
    test_DOC_005_missing_or_empty_fileurl_is_rejected(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_046")],
)
def test_DOC_046_invalid_case_id_is_absent_from_worklist(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify an invalid case ID is absent from the worklist."""
    test_DOC_006_invalid_case_id_is_absent_from_unassigned_worklist(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_047")],
)
def test_DOC_047_case_and_document_apis_require_authentication(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify case and document APIs require authentication."""
    test_DOC_007_case_and_document_apis_require_authentication(
        view_docs_context, api_activity, test_case_id, test_config
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_048")],
)
def test_DOC_048_case_without_attachments_returns_empty_attachment_fields(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify a case without attachments has empty fields."""
    test_DOC_008_case_without_attachments_returns_empty_attachment_fields(
        view_docs_context, api_activity, test_case_id, test_config
    )
