import json
import os
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

import pytest
import requests
from dotenv import load_dotenv

with (Path(__file__).resolve().parents[1] / "config.json").open(encoding="utf-8") as config_file:
    _config_file = json.load(config_file)
CONFIG = _config_file["CONFIG"]

# Unassigned

PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")

VIEW_DOCS_CONFIG = CONFIG["view_docs"]


@pytest.fixture
def api_activity(request):
    calls = []
    request.node.api_activity = calls

    def add_call(call):
        context = request.getfixturevalue('view_docs_context')
        call.setdefault('inputs', {}).update({
            'case_number': context.get('case_number'),
            'case_id': context.get('selected_case_id'),
        })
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
    session.headers["Authorization"] = f"Bearer {api_token.removeprefix('Bearer ').strip()}"
    context = {
        "session": session,
        "base_url": view_docs_base_url,
        "analytics_base_url": os.getenv("ANALYTICS_UAT_BASE_URL", "").rstrip("/"),
    }
    yield context
    session.close()


@pytest.fixture(autouse=True)
def configured_case(request, view_docs_context, api_activity):
    """Resolve the configured number through the worklist and verify its case ID."""
    params = getattr(getattr(request.node, 'callspec', None), 'params', {})
    tc = params.get('test_case_id')
    if not tc:
        return
    settings = params['test_config']
    request.node.user_properties.extend([
        ('report_case_id', tc), ('report_description', settings['description']),
    ])
    number = str(settings.get('case_number') or '').strip()
    if not number:
        pytest.skip(f'{tc}: Set CONFIG.view_docs.test_cases.{tc}.case_number in config.json.')
    view_docs_context.pop('selected_case_id', None)
    view_docs_context['case_number'] = number
    view_docs_context.pop('worklist_cache', None)
    worklist = settings['worklist']
    cases = get_worklist_cases(view_docs_context, worklist, settings.get('expected_status', settings.get('worklist_expected_status', 200)), api_activity, tc)
    matches = [row for row in cases if str(row.get('case_number', '')) == number]
    if not matches:
        pytest.skip(f'{tc}: Case number {number} was not found in the {worklist} worklist.')
    assert len(matches) == 1, f'{tc}: Case number {number} occurs {len(matches)} times in the {worklist} worklist.'
    case_id = matches[0].get(VIEW_DOCS_CONFIG['case_id_field'])
    assert case_id not in (None, ''), f'{tc}: Worklist case number {number} has no case_id.'
    view_docs_context['selected_case_id'] = str(case_id)
    view_docs_context['worklist_cache'] = (worklist, cases)
    base = view_docs_context['analytics_base_url'] or os.getenv('UAT_DELETE_CSHARP_BASE_URL', '').rstrip('/')
    assert base, f'{tc}: Set ANALYTICS_UAT_BASE_URL or UAT_DELETE_CSHARP_BASE_URL for case lookup.'
    url = api_url(base, VIEW_DOCS_CONFIG['case_lookup_path'].format(case_id=quote(str(case_id), safe='')))
    try:
        result = view_docs_context['session'].get(url, timeout=CONFIG['request_timeout_seconds'])
    except requests.RequestException as exc:
        pytest.fail(f'{tc}: Case lookup transport failed: {type(exc).__name__}', pytrace=False)
    record_api_activity(
        api_activity, f'Look up configured case ({tc})', 'GET', url, result,
        {'case_number': number, 'case_id': str(case_id)},
    )
    if result.status_code == 404:
        pytest.skip(f'{tc}: Case number {number} (case_id {case_id}) was not found (HTTP 404).')
    assert result.status_code == 200, f'{tc}: Case lookup returned HTTP {result.status_code}; expected 200.'
    try:
        body = result.json()
    except ValueError:
        pytest.fail(f'{tc}: Case lookup returned invalid JSON.', pytrace=False)
    detail = value_at_path(body, ['data', 'case'])
    if detail is None:
        envelope = body.get('response', {}) if isinstance(body, dict) else {}
        if isinstance(envelope, dict) and envelope.get('error'):
            pytest.fail(f'{tc}: Case lookup returned an API error: {envelope.get("message", "unknown error")}', pytrace=False)
        pytest.skip(f'{tc}: Case number {number} was not found in the case lookup response.')
    assert isinstance(detail, dict), f'{tc}: Case lookup data.case must be an object.'
    if str(detail.get('case_number', '')) != number:
        pytest.skip(f'{tc}: Case lookup did not return configured case number {number}.')
    assert str(detail.get('case_id', '')) == str(case_id), f'{tc}: Case lookup returned a different case_id.'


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
        return "No response message"
    elif body is not None:
        return "No response message"

    content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
    if content_type.lower() == "application/pdf":
        return "No textual response message (application/pdf)."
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
    signature = pdf_config["header_signature"].encode('ascii')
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
    if body is None:
        try:
            body = response.json()
        except ValueError:
            pass
    message = response_message(response, body)
    api_activity(
        {
            "operation": operation,
            "method": method,
            "url": f"{parsed_url.netloc}{parsed_url.path}",
            "http_status": response.status_code,
            "inputs": inputs,
            "response_message": message,
            "omit_response_content": True,
            "omit_from_report": False,
        }
    )


def get_worklist_cases(
    context, worklist, expected_status, api_activity, test_case_id
):
    cached = context.get('worklist_cache')
    if cached and cached[0] == worklist:
        return cached[1]
    config = VIEW_DOCS_CONFIG
    path = config["worklist_path"].format(
        worklist=worklist,
        imaging_center_id=CONFIG["img_center_id"],
    )
    url = api_url(context["base_url"], path)
    inputs = {"imaging_center_id": CONFIG["img_center_id"], "case_number": context.get("case_number"), "case_id": context.get("selected_case_id")}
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


def selected_worklist_case(context, worklist, expected_status, api_activity, test_case_id):
    cases = get_worklist_cases(context, worklist, expected_status, api_activity, test_case_id)
    case_id = context['selected_case_id']
    case = next((item for item in cases if str(item.get(VIEW_DOCS_CONFIG['case_id_field'])) == case_id), None)
    if case is None:
        pytest.skip(f"{test_case_id}: Configured case number {context['case_number']} (case_id {case_id}) is not in the {worklist} worklist.")
    return case


def select_configured_case(context, worklist, expected_status, api_activity, test_case_id, attachment_filter=None):
    case = selected_worklist_case(context, worklist, expected_status, api_activity, test_case_id)
    scenario = VIEW_DOCS_CONFIG['test_cases'][test_case_id]['selection_scenario']
    if scenario in (1, 4, 5):
        return case, None
    attachments = eligible_case_attachments(case)
    if not attachments:
        pytest.skip(f"{test_case_id}: Configured case number {context['case_number']} has no usable attachments in {worklist}.")
    # Metadata is validated by the test; only PDF scenarios filter by file type.
    if scenario == 3 and attachment_filter is not None:
        attachments = [item for item in attachments if attachment_filter(item)]
        if not attachments:
            pytest.skip(f"{test_case_id}: Configured case number {context['case_number']} has no PDF attachment.")
    return case, attachments[0]


# Unassigned


@pytest.mark.live
@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_001")],
)
def test_DOC_001_retrieve_unassigned_case_details(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve the configured case from the Unassigned worklist."""
    case, _ = select_configured_case(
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



@pytest.mark.live
@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_002")],
)
def test_DOC_002_attachment_details_are_returned_correctly(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify metadata on an attachment from the configured Unassigned case."""
    metadata_fields = VIEW_DOCS_CONFIG[
        test_config["required_attachment_metadata_fields"]
    ]
    non_empty_fields = VIEW_DOCS_CONFIG[
        "non_empty_attachment_metadata_fields"
    ]
    case, attachment = select_configured_case(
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
            "case_number": view_docs_context["case_number"], "case_id": case[VIEW_DOCS_CONFIG["case_id_field"]],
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



@pytest.mark.live
@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_003")],
)
def test_DOC_003_retrieve_readable_pdf_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Retrieve a PDF from the configured Unassigned case."""
    pdf_config = VIEW_DOCS_CONFIG[test_config["file_content_type_config"]]
    extensions = tuple(
        f".{extension.lstrip('.').lower()}"
        for extension in test_config["attachment_file_extensions"]
    )
    case, attachment = select_configured_case(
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
        {"case_number": view_docs_context["case_number"], "case_id": case[VIEW_DOCS_CONFIG["case_id_field"]]}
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



@pytest.mark.live
@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_004")],
)
def test_DOC_004_invalid_file_url_returns_error_without_document(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify an invalid file URL returns an error, not document content."""
    case, _ = select_configured_case(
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
            {**payload, "case_number": view_docs_context["case_number"], "case_id": case[VIEW_DOCS_CONFIG["case_id_field"]]},
        )

        content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
        assert content_type.lower() not in {
            accepted_type.lower() for accepted_type in pdf_config["content_types"]
        }, f"{test_case_id}: {scenario} unexpectedly returned a PDF."
        assert not response.content.startswith(pdf_config["header_signature"].encode('ascii')), (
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

        envelope = body.get('response', body) if isinstance(body, dict) else {}
        assert isinstance(envelope, dict) and envelope.get('error') in (1, True, '1'), (
            f"{test_case_id}: {scenario} returned HTTP 200 without an application error flag."
        )
        assert any(envelope.get(field) for field in test_config['error_message_fields']), (
            f"{test_case_id}: {scenario} application error has no message."
        )



@pytest.mark.live
@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_005")],
)
def test_DOC_005_missing_or_empty_fileurl_is_rejected(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify missing and empty fileurl inputs receive validation errors."""
    case, _ = select_configured_case(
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



@pytest.mark.live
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



@pytest.mark.live
@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_007")],
)
def test_DOC_007_case_and_document_apis_require_authentication(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify case and document APIs reject requests without authentication."""
    config = VIEW_DOCS_CONFIG
    selected_case, selected_attachment = select_configured_case(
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
    assert not post_response.content.startswith(pdf_config["header_signature"].encode('ascii')), (
        f"{test_case_id}: unauthenticated API returned document content."
    )
    assert not isinstance(unauth_document_body, list), (
        f"{test_case_id}: unauthenticated API returned document data."
    )



@pytest.mark.live
@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DOC_008")],
)
def test_DOC_008_case_without_attachments_returns_empty_attachment_fields(
    view_docs_context, api_activity, test_case_id, test_config
):
    """Verify the configured case has no attachment URLs or attachment records."""
    case = selected_worklist_case(
        view_docs_context, test_config["worklist"], test_config["expected_status"],
        api_activity, test_case_id,
    )
    expected_value = test_config["expected_attachment_value"]
    nonempty = [field for field in test_config["attachment_fields"]
                if case.get(field) != expected_value]
    assert not nonempty, (
        f"{test_case_id}: Expected no attachments for case "
        f"{view_docs_context['case_number']}, but fields {nonempty} are not empty."
    )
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
            "case_number": view_docs_context["case_number"], "case_id": case[VIEW_DOCS_CONFIG["case_id_field"]],
            "attachment_fields": attachment_details,
            "no_attachments_reason": no_attachments_reason,
        }
    )

# Offline contract checks for this module.
import sys as _contract_sys
from types import SimpleNamespace
from unittest.mock import Mock
import swagger_report
view = _contract_sys.modules[__name__]

def lookup_request(number):
    config = {'case_number': number, 'description': 'DOC_001 - Case details', 'worklist': 'unassigned'}
    node = SimpleNamespace(callspec=SimpleNamespace(params={'test_case_id': 'DOC_001', 'test_config': config}), user_properties=[])
    return SimpleNamespace(node=node)


@pytest.mark.omit_from_html_report
def test_case_number_resolves_to_case_id(monkeypatch):
    monkeypatch.setenv('UAT_DELETE_CSHARP_BASE_URL', 'https://example.invalid')
    response = Mock(status_code=200)
    response.json.return_value = {'data': {'case': {'case_number': 20262857, 'case_id': 42}}}
    context = {'analytics_base_url': '', 'session': Mock()}
    context['session'].get.return_value = response
    request = lookup_request('20262857')
    monkeypatch.setattr(view, 'get_worklist_cases', lambda *args: [{'case_number': '20262857', 'case_id': 42}])
    view.configured_case.__wrapped__(request, context, Mock())
    assert context['selected_case_id'] == '42'
    assert context['session'].get.call_args.args[0].endswith('/case/42')
    assert ('report_case_id', 'DOC_001') in request.node.user_properties


@pytest.mark.omit_from_html_report
def test_missing_or_unknown_case_skips_with_reason(monkeypatch):
    with pytest.raises(pytest.skip.Exception, match='case_number'):
        view.configured_case.__wrapped__(lookup_request(''), {}, Mock())
    monkeypatch.setenv('UAT_DELETE_CSHARP_BASE_URL', 'https://example.invalid')
    context = {'analytics_base_url': '', 'session': Mock()}
    context['session'].get.return_value = Mock(status_code=404)
    monkeypatch.setattr(view, 'get_worklist_cases', lambda *args: [{'case_number': '20262857', 'case_id': 42}])
    with pytest.raises(pytest.skip.Exception, match='20262857.*not found'):
        view.configured_case.__wrapped__(lookup_request('20262857'), context, Mock())


@pytest.mark.omit_from_html_report
def test_only_configured_case_selected_and_missing_pdf_skips(monkeypatch):
    cases = [{'case_id': 1, 'other_attachments': []}, {'case_id': 2, 'other_attachments': []}]
    monkeypatch.setattr(view, 'get_worklist_cases', lambda *args: cases)
    ctx = {'selected_case_id': '2', 'case_number': '20262857'}
    assert view.selected_worklist_case(ctx, 'unassigned', 200, None, 'DOC_001') is cases[1]
    with pytest.raises(pytest.skip.Exception, match='no usable attachments'):
        view.select_configured_case(ctx, 'unassigned', 200, None, 'DOC_003')
    ctx['selected_case_id'] = '3'
    with pytest.raises(pytest.skip.Exception, match='not in the unassigned worklist'):
        view.selected_worklist_case(ctx, 'unassigned', 200, None, 'DOC_001')


@pytest.mark.omit_from_html_report
def test_record_shows_get_and_post_responses():
    calls = []
    response = Mock(status_code=200, headers={'Content-Type': 'application/json'})
    response.json.return_value = {'response': {'error': 1, 'message': 'Invalid URL'}}
    response.text = '{"response":{"error":1,"message":"Invalid URL"}}'
    view.record_api_activity(calls.append, 'lookup', 'GET', 'https://example.invalid/case/1', response, {})
    view.record_api_activity(calls.append, 'document', 'POST', 'https://example.invalid/getfilecontent', response, {})
    assert calls[0]['omit_from_report'] is False
    assert calls[1]['omit_from_report'] is False
    assert 'Invalid URL' in calls[1]['response_message']
    assert calls[1]['omit_response_content'] is True
    assert 'response_body' not in calls[1]


@pytest.mark.omit_from_html_report
def test_no_attachment_scenario_asserts_response_fields(monkeypatch):
    case = {'case_id': 42, 'other_attachment_urls': None, 'other_attachments': None}
    monkeypatch.setattr(view, 'selected_worklist_case', lambda *args: case)
    context = {'case_number': '20262857'}
    config = view.VIEW_DOCS_CONFIG['test_cases']['DOC_008']
    activity = Mock()
    view.test_DOC_008_case_without_attachments_returns_empty_attachment_fields(
        context, activity, 'DOC_008', config
    )
    activity.append_inputs.assert_called_once()

    case['other_attachments'] = [{'url': 'https://example.invalid/file.pdf'}]
    with pytest.raises(AssertionError, match='Expected no attachments'):
        view.test_DOC_008_case_without_attachments_returns_empty_attachment_fields(
            context, activity, 'DOC_008', config
        )
