import json
import mimetypes
import os
from copy import deepcopy
from datetime import datetime
from email.message import Message
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from zipfile import BadZipFile, ZipFile, is_zipfile

import pytest
import requests
from dotenv import load_dotenv

with (Path(__file__).resolve().parents[1] / "config.json").open(encoding="utf-8") as config_file:
    CONFIG = json.load(config_file)["CONFIG"]


PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")

DOWNLOAD_CONFIG = CONFIG["download_reports"]


@pytest.fixture
def api_activity(request):
    """Collect request details for the consolidated API report."""
    calls = []
    request.node.api_activity = calls

    def add_call(activity):
        calls.append(activity)

    # Keep the list available to tests that add comparison metadata afterward.
    add_call.calls = calls
    return add_call


def configured_test_case(test_case_id):
    return pytest.param(
        test_case_id,
        DOWNLOAD_CONFIG["test_cases"][test_case_id],
        id=test_case_id,
    )


@pytest.fixture(scope="module")
def download_context():
    api_token = os.getenv("UAT_API_TOKEN")
    assert api_token, "UAT_API_TOKEN must be set in the environment."

    auth_scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
    session = requests.Session()
    session.headers["Authorization"] = (
        f"{auth_scheme} {api_token}" if auth_scheme else api_token
    )
    return {
        "session": session,
        "report_snapshots": {},
        "analytics_base_url": os.getenv(
            "ANALYTICS_UAT_BASE_URL",
            DOWNLOAD_CONFIG["analytics_base_url"],
        ),
    }


def value_at_path(value, path):
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def response_message(body):
    message = value_at_path(body, DOWNLOAD_CONFIG["response_message_path"])
    return str(message) if message is not None else None


def response_error(body):
    return value_at_path(body, DOWNLOAD_CONFIG["response_error_path"])


def request_config(test_case_id, api_name):
    assert api_name == "csharp", "Download tests may only call the C# API."
    api = DOWNLOAD_CONFIG["apis"][api_name].copy()
    api.setdefault("report_type", DOWNLOAD_CONFIG["selection"]["report_type"])
    if api["case_ids_supported"]:
        api["case_ids"] = DOWNLOAD_CONFIG["selection"]["case_ids"]
    test_config = DOWNLOAD_CONFIG["test_cases"][test_case_id]
    api.update(test_config.get("api_overrides", {}).get(api_name, {}))
    return api


def request_url(context, api):
    base_url_key = api["base_url_key"]
    values = {
        "img_center_id": api["img_center_id"],
        "report_type": api["report_type"],
        "case_ids": ",".join(map(str, api.get("case_ids", []))),
    }
    return (
        f"{context[base_url_key].rstrip('/')}/"
        f"{api['path'].format(**values).lstrip('/')}"
    )


def download_filename(response, api_name, test_case_id):
    disposition = response.headers.get("Content-Disposition", "")
    message = Message()
    message["content-disposition"] = disposition
    filename = message.get_filename()

    if filename:
        filename = unquote(filename).replace("\\", "/").rsplit("/", 1)[-1]
    elif response.content.startswith(b"PK"):
        filename = f"new_reports{DOWNLOAD_CONFIG['zip_extension']}"
    else:
        content_type = response.headers.get("Content-Type", "").lower()
        media_type = content_type.split(";", 1)[0].strip()
        extension = mimetypes.guess_extension(media_type) or ".bin"
        filename = f"new_reports{extension}"

    return f"{test_case_id}_{api_name}_{filename}"


def save_download(response, api_name, test_case_id):
    output_directory = Path(DOWNLOAD_CONFIG["output_directory"])
    output_directory.mkdir(parents=True, exist_ok=True)
    file_path = output_directory / download_filename(
        response, api_name, test_case_id
    )
    file_path.write_bytes(response.content)
    return file_path


def download_file_url(
    context, download_url, api, api_name, test_case_id, api_activity, save_response
):
    parsed_file_url = urlsplit(download_url)
    allowed_hosts = DOWNLOAD_CONFIG["download_url_allowed_hosts"]
    assert (
        parsed_file_url.scheme == "https"
        and parsed_file_url.hostname in allowed_hosts
    ), (
        f"{api_name} returned a download URL with an unapproved host: "
        f"{parsed_file_url.hostname!r}."
    )
    endpoint = (
        f"{context['analytics_base_url'].rstrip('/')}/"
        f"{api['file_content_path'].lstrip('/')}"
    )
    payload = {
        api["file_content_payload_field"]: download_url,
    }
    response = context["session"].request(
        api["file_content_method"],
        endpoint,
        json=payload,
        timeout=CONFIG["request_timeout_seconds"],
    )
    file_path = (
        save_download(response, api_name, test_case_id)
        if save_response and response.ok and response.content
        else None
    )
    api_activity(
        {
            "operation": f"Fetch report file content ({api_name})",
            "method": api["file_content_method"],
            "url": f"{urlsplit(endpoint).netloc}{urlsplit(endpoint).path}",
            "http_status": response.status_code,
            "inputs": {
                **payload,
                "saved_file": str(file_path) if file_path else None,
                "file_size_bytes": len(response.content),
            },
            "response_message": (
                f"Saved report file ({len(response.content)} bytes)."
                if file_path
                else response.reason
            ),
        }
    )
    return {
        "file_status_code": response.status_code,
        "file_path": file_path,
        "file_size_bytes": len(response.content),
    }


def download_from_api(
    context,
    api_name,
    test_case_id,
    api_activity,
    save_response=True,
):
    api = request_config(test_case_id, api_name)
    url = request_url(context, api)
    request_inputs = {
        "img_center_id": api["img_center_id"],
        "report_type": api["report_type"],
        "case_ids": api.get("case_ids", []),
    }
    response = context["session"].request(
        api["method"],
        url,
        timeout=CONFIG["request_timeout_seconds"],
    )
    try:
        body = response.json()
    except ValueError:
        body = None

    download_url = value_at_path(body, DOWNLOAD_CONFIG["download_url_path"])
    message = response_message(body)
    error = response_error(body)
    request_activity = {
        "operation": f"Request new report download ({api_name})",
        "method": api["method"],
        "url": f"{urlsplit(url).netloc}{urlsplit(url).path}",
        "http_status": response.status_code,
        "inputs": request_inputs,
        "response_message": message or response.reason,
    }
    if api.get("include_response_body_in_report") and body is not None:
        request_activity["response_body"] = json.dumps(
            body, indent=2, ensure_ascii=False
        )
        request_activity["response_fields_only"] = True
    api_activity(request_activity)

    file_result = {
        "file_status_code": None,
        "file_path": None,
        "file_size_bytes": 0,
    }
    if (
        save_response
        and response.ok
        and api["file_download_supported"]
        and isinstance(download_url, str)
        and download_url.strip()
    ):
        file_result = download_file_url(
            context,
            download_url,
            api,
            api_name,
            test_case_id,
            api_activity,
            save_response,
        )
    elif (
        save_response
        and response.ok
        and api["file_download_supported"]
        and response.content.startswith(b"PK")
    ):
        file_path = save_download(response, api_name, test_case_id)
        file_result = {
            "file_status_code": response.status_code,
            "file_path": file_path,
            "file_size_bytes": len(response.content),
        }

    return {
        "status_code": response.status_code,
        "message": message,
        "error": error,
        "download_url": download_url,
        "body": body,
        "response_size": len(response.content),
        "duration_ms": response.elapsed.total_seconds() * 1000,
        **file_result,
    }


def get_completed_cases(context, api_activity):
    worklist = DOWNLOAD_CONFIG["worklist"]
    url = (
        f"{context['base_url'].rstrip('/')}/"
        f"{worklist['path'].format(img_center_id=worklist['img_center_id']).lstrip('/')}"
    )
    response = context["session"].request(
        worklist["method"],
        url,
        params=worklist["query_params"],
        timeout=CONFIG["request_timeout_seconds"],
    )
    try:
        body = response.json()
    except ValueError:
        body = None
    api_activity(
        {
            "operation": "Get completed cases",
            "method": worklist["method"],
            "url": f"{urlsplit(url).netloc}{urlsplit(url).path}",
            "http_status": response.status_code,
            "inputs": worklist["query_params"],
            "response_message": response_message(body) or response.reason,
        }
    )
    assert response.status_code == DOWNLOAD_CONFIG["expected_success_status"], (
        f"Completed worklist returned HTTP {response.status_code}; expected "
        f"{DOWNLOAD_CONFIG['expected_success_status']}."
    )
    records = value_at_path(body, worklist["response_list_path"])
    assert isinstance(records, list), (
        "Completed worklist response does not contain its configured record list."
    )
    return records


def download_configured_apis(test_case_id, context, api_activity):
    apis = DOWNLOAD_CONFIG["test_cases"][test_case_id]["apis"]
    # Positive checks inspect the same response and file throughout this run.
    # Negative and workflow tests must still make their own requests.
    if test_case_id in {"DNR_001", "DNR_002", "DNR_003", "DNR_004", "DNR_005", "DNR_006"}:
        return {
            api_name: report_snapshot(context, api_name, test_case_id, api_activity)
            for api_name in apis
        }
    return {
        api_name: download_from_api(
            context, api_name, test_case_id, api_activity
        )
        for api_name in apis
    }


def report_snapshot(context, api_name, test_case_id, api_activity):
    snapshots = context["report_snapshots"]
    if api_name not in snapshots:
        activities = []

        def record_activity(activity):
            activities.append(deepcopy(activity))
            api_activity(activity)

        result = download_from_api(
            context, api_name, test_case_id, record_activity
        )
        snapshots[api_name] = (result, activities)
    else:
        result, activities = snapshots[api_name]
        for activity in activities:
            reused = deepcopy(activity)
            reused["operation"] += " (reused from this run)"
            api_activity(reused)
    return snapshots[api_name][0]


def assert_successful_responses(results):
    expected_status = DOWNLOAD_CONFIG["expected_success_status"]
    expected_error = DOWNLOAD_CONFIG["expected_success_error"]
    expected_message = DOWNLOAD_CONFIG["expected_success_message"]
    for api_name, result in results.items():
        assert result["status_code"] == expected_status, (
            f"{api_name} returned HTTP {result['status_code']}; "
            f"expected {expected_status}."
        )
        assert result["error"] == expected_error, (
            f"{api_name} returned business error {result['error']!r}; "
            f"expected {expected_error!r}."
        )
        assert result["message"] == expected_message, (
            f"{api_name} returned message {result['message']!r}; "
            f"expected {expected_message!r}."
        )


def assert_successful_downloads(results):
    assert_successful_responses(results)
    for api_name, result in results.items():
        if not DOWNLOAD_CONFIG["apis"][api_name]["file_download_supported"]:
            assert result["file_path"] is None, (
                f"{api_name} is configured as response-only but produced a file."
            )
            continue
        if not result["download_url"]:
            pytest.fail(
                f"{api_name} download request returned HTTP "
                f"{result['status_code']} with business error "
                f"{result['error']!r} and message {result['message']!r}, "
                "but content.download_reports_url was empty. No file-content "
                "request could be made; verify that matching reports exist "
                "for the configured imaging center and report type."
            )
        assert result["status_code"] == DOWNLOAD_CONFIG["expected_success_status"], (
            f"{api_name} download request returned HTTP {result['status_code']}; "
            f"expected {DOWNLOAD_CONFIG['expected_success_status']}."
        )
        assert result["file_path"] is not None, (
            f"{api_name} returned download URL {result['download_url']!r}, "
            "but no file was saved. Check the getfilecontent request in the "
            "report for its HTTP status and response."
        )
        assert result["file_path"].is_file(), (
            f"{api_name} report was not saved to the configured output folder."
        )
        assert result["file_path"].stat().st_size > 0, (
            f"{api_name} report file is empty."
        )
        expected_file_status = DOWNLOAD_CONFIG["expected_file_status"]
        assert result["file_status_code"] == expected_file_status, (
            f"{api_name} file request returned HTTP "
            f"{result['file_status_code']}; expected {expected_file_status}."
        )


def assert_zip_downloads(results):
    assert_successful_downloads(results)
    expected_extension = DOWNLOAD_CONFIG["zip_extension"].lower()
    file_results = {
        api_name: result
        for api_name, result in results.items()
        if DOWNLOAD_CONFIG["apis"][api_name]["file_download_supported"]
    }
    assert file_results, "No configured API returned downloadable file content."
    for api_name, result in file_results.items():
        file_path = result["file_path"]
        assert file_path.suffix.lower() == expected_extension, (
            f"{api_name} report filename must end with {expected_extension}."
        )
        assert is_zipfile(file_path), (
            f"{api_name} response is not a valid ZIP archive."
        )


def read_zip_entries(file_path):
    assert is_zipfile(file_path), f"{file_path} is not a valid ZIP archive."
    try:
        with ZipFile(file_path) as archive:
            corrupt_member = archive.testzip()
            assert corrupt_member is None, (
                f"Corrupted ZIP member: {corrupt_member} in {file_path.name}."
            )
            return {
                member.filename: archive.read(member)
                for member in archive.infolist()
                if not member.is_dir()
            }
    except BadZipFile as error:
        pytest.fail(f"Could not open ZIP archive {file_path}: {error}")


def configured_filename_metadata():
    timezone_name = (
        os.getenv("DOWNLOAD_REPORTS_TIMEZONE")
        or DOWNLOAD_CONFIG["service_timezone"]
    )
    center_name = (
        os.getenv("DOWNLOAD_REPORTS_IMAGING_CENTER_NAME")
        or DOWNLOAD_CONFIG["imaging_center_name"]
    )
    if not timezone_name or not center_name:
        pytest.skip(
            "Configure download_reports.service_timezone and "
            "download_reports.imaging_center_name (or their DOWNLOAD_REPORTS_ "
            "environment variables) before checking filename metadata."
        )
    try:
        current_date = datetime.now(ZoneInfo(timezone_name)).date()
    except ZoneInfoNotFoundError as error:
        raise AssertionError(
            f"Configured service timezone {timezone_name!r} is not a valid IANA timezone."
        ) from error
    return current_date, center_name


def assert_filename_metadata(results):
    current_date, center_name = configured_filename_metadata()
    today_tokens = {
        current_date.strftime(date_format)
        for date_format in DOWNLOAD_CONFIG["date_formats"]
    }
    expected_center = center_name.casefold()

    for api_name, result in results.items():
        if not DOWNLOAD_CONFIG["apis"][api_name]["file_download_supported"]:
            continue
        filename = result["file_path"].name
        assert any(token in filename for token in today_tokens), (
            f"{api_name} ZIP filename does not contain the service-local date "
            f"in a configured format ({', '.join(DOWNLOAD_CONFIG['date_formats'])}): "
            f"{filename}"
        )
        assert expected_center in filename.casefold(), (
            f"{api_name} ZIP filename does not contain the configured "
            f"imaging-center name {center_name!r}."
        )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DNR_001")],
)
def test_DNR_001_download_new_reports_from_csharp(
    test_case_id, test_config, download_context, api_activity
):
    """Download new reports through C# and save them to the configured folder."""
    results = download_configured_apis(
        test_case_id, download_context, api_activity
    )
    assert_successful_downloads(results)


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DNR_002")],
)
@pytest.mark.skip(reason="PHP comparison is disabled; download tests use only C#.")
def test_DNR_002_php_and_csharp_download_results_are_consistent(
    test_case_id, test_config, download_context, api_activity
):
    """Compare exact HTTP and business-response contracts for both APIs."""
    results = download_configured_apis(test_case_id, download_context, api_activity)
    php, csharp = results["php"], results["csharp"]
    rows = []

    def check(label, php_value, csharp_value, passed):
        rows.append({"label": label, "php": str(php_value),
                     "csharp": str(csharp_value),
                     "status": "PASS" if passed else "FAIL"})

    check("HTTP Response Code", php["status_code"], csharp["status_code"],
          php["status_code"] == csharp["status_code"] == DOWNLOAD_CONFIG["expected_success_status"])
    valid = {name: isinstance(result["body"], dict) and bool(result["body"])
             for name, result in results.items()}
    check("Response Body", "Valid, non-empty JSON" if valid["php"] else "Invalid or empty JSON",
          "Valid, non-empty JSON" if valid["csharp"] else "Invalid or empty JSON", all(valid.values()))
    check("Business Error Code", php["error"], csharp["error"],
          php["error"] == csharp["error"] == DOWNLOAD_CONFIG["expected_success_error"])
    check("Business Message", php["message"], csharp["message"],
          php["message"] == csharp["message"] == DOWNLOAD_CONFIG["expected_success_message"])
    for label, key, suffix in (("Response Size", "response_size", "bytes"),
                               ("Response Duration", "duration_ms", "ms")):
        rows.append({"label": label, "php": f"{php[key]:,.0f} {suffix}",
                     "csharp": f"{csharp[key]:,.0f} {suffix}", "status": "INFO"})
    rows.append({"label": "Imaging Center", "php": str(request_config(test_case_id, "php")["img_center_id"]),
                 "csharp": str(request_config(test_case_id, "csharp")["img_center_id"]),
                 "status": "INFO"})
    functional_passed = all(row["status"] != "FAIL" for row in rows)
    api_activity.calls[0]["comparison_checks"] = "PHP and C# download response comparison"
    api_activity.calls[0]["comparison_table"] = {"functional_passed": functional_passed, "rows": rows}
    assert functional_passed, "PHP and C# response comparison failed: " + ", ".join(
        row["label"] for row in rows if row["status"] == "FAIL"
    )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DNR_003")],
)
def test_DNR_003_downloaded_zip_exists_and_is_not_empty(
    test_case_id, test_config, download_context, api_activity
):
    """Verify the C# API saves a non-empty ZIP file."""
    results = download_configured_apis(
        test_case_id, download_context, api_activity
    )
    assert_zip_downloads(results)


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DNR_004")],
)
def test_DNR_004_zip_filename_has_current_date_and_center_name(
    test_case_id, test_config, download_context, api_activity
):
    """Verify ZIP filenames contain today's service-local date and center name."""
    configured_filename_metadata()
    results = download_configured_apis(
        test_case_id, download_context, api_activity
    )
    assert_zip_downloads(results)
    assert_filename_metadata(results)


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DNR_005")],
)
def test_DNR_005_downloaded_zip_archives_are_not_corrupted(
    test_case_id, test_config, download_context, api_activity
):
    """Verify downloaded ZIP archives can be opened and read without corruption."""
    results = download_configured_apis(
        test_case_id, download_context, api_activity
    )
    assert_zip_downloads(results)
    for api_name, result in results.items():
        if not DOWNLOAD_CONFIG["apis"][api_name]["file_download_supported"]:
            continue
        entries = read_zip_entries(result["file_path"])
        assert entries, f"{api_name} ZIP archive contains no report files."


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DNR_006")],
)
@pytest.mark.skip(reason="PHP comparison is disabled; download tests use only C#.")
def test_DNR_006_php_and_csharp_zip_contents_match(
    test_case_id, test_config, download_context, api_activity
):
    """Compare ZIP contents only when both API selections are equivalent."""
    selection = DOWNLOAD_CONFIG["selection"]
    if not selection["equivalent_inputs_supported"]:
        pytest.skip(selection["equivalence_reason"])
    apis = test_config["apis"]
    if not all(
        DOWNLOAD_CONFIG["apis"][api_name]["case_ids_supported"]
        for api_name in apis
    ):
        pytest.skip(
            "Configure equivalent case-ID selection for every API before ZIP parity."
        )

    results = download_configured_apis(
        test_case_id, download_context, api_activity
    )
    assert_zip_downloads(results)
    entries = {
        api_name: read_zip_entries(result["file_path"])
        for api_name, result in results.items()
    }
    for api_name, api_entries in entries.items():
        assert api_entries, f"{api_name} ZIP archive contains no report files."
    assert entries["php"].keys() == entries["csharp"].keys(), (
        "PHP and C# ZIP archives contain different report names or case IDs."
    )
    for report_name in entries["php"]:
        assert entries["php"][report_name] == entries["csharp"][report_name], (
            f"Report contents differ for {report_name}."
        )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DNR_007")],
)
def test_DNR_007_download_without_authentication_is_rejected(
    test_case_id, test_config, download_context, api_activity
):
    """Verify the C# API rejects requests without an authentication token."""
    unauthenticated_session = requests.Session()
    context = {**download_context, "session": unauthenticated_session}
    results = {
        api_name: download_from_api(
            context,
            api_name,
            test_case_id,
            api_activity,
            save_response=False,
        )
        for api_name in test_config["apis"]
    }

    expected_status = DOWNLOAD_CONFIG["unauthorized_expected_status"]
    for api_name, result in results.items():
        assert result["status_code"] == expected_status, (
            f"{api_name} returned HTTP {result['status_code']} without "
            f"authentication; expected {expected_status}."
        )
        assert result["file_path"] is None, (
            f"{api_name} saved a report for an unauthenticated request."
        )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [configured_test_case("DNR_008")],
)
@pytest.mark.skip(reason="Workflow verification requires a worklist endpoint outside the configured download endpoints.")
def test_DNR_008_download_does_not_change_case_workflow(
    test_case_id, test_config, download_context, api_activity
):
    """Verify selected Completed case workflow fields stay unchanged by downloads."""
    config = DOWNLOAD_CONFIG
    case_ids = config["selection"]["case_ids"]
    assert case_ids, "Configure download_reports.selection.case_ids for DNR_008."
    case_id_field = config["case_id_field"]

    def selected_records(records):
        return {
            str(record[case_id_field]): record
            for record in records
            if isinstance(record, dict)
            and record.get(case_id_field) is not None
            and str(record[case_id_field]) in set(map(str, case_ids))
        }

    before = selected_records(get_completed_cases(download_context, api_activity))
    missing_ids = set(map(str, case_ids)) - before.keys()
    assert not missing_ids, (
        f"Configured cases are missing from the Completed worklist: "
        f"{', '.join(sorted(missing_ids))}."
    )

    results = download_configured_apis(
        test_case_id, download_context, api_activity
    )
    assert_successful_downloads(results)
    after = selected_records(get_completed_cases(download_context, api_activity))
    assert before.keys() == after.keys(), (
        "The set of configured cases in Completed changed after downloading."
    )

    fields = config["worklist_comparison_fields"]
    assert fields, "Configure worklist_comparison_fields before running DNR_008."
    for case_id in before:
        missing_fields = [
            field
            for field in fields
            if field not in before[case_id] or field not in after[case_id]
        ]
        assert not missing_fields, (
            f"Case {case_id} is missing configured comparison fields: "
            f"{', '.join(missing_fields)}."
        )
        before_state = {field: before[case_id][field] for field in fields}
        after_state = {field: after[case_id][field] for field in fields}
        assert before_state == after_state, (
            f"Case {case_id} status, assignment, or workflow details changed."
        )


@pytest.mark.parametrize(
    ("test_case_id", "test_config"),
    [
        configured_test_case(test_case_id)
        for test_case_id, test_config in DOWNLOAD_CONFIG["test_cases"].items()
        if test_config.get("scenario")
    ],
)
def test_DNR_configured_negative_download_scenarios(
    test_case_id, test_config, download_context, api_activity
):
    """Run configured empty-result and negative download-contract scenarios."""
    if not test_config["enabled"]:
        pytest.skip(test_config["reason"])
    assert test_config["expected_http_status"] is not None, (
        f"Configure an exact expected HTTP status before enabling {test_case_id}."
    )
    assert test_config["expected_error"] is not None, (
        f"Configure an exact expected business error before enabling {test_case_id}."
    )
    assert test_config["expected_message"] is not None, (
        f"Configure an exact expected business message before enabling {test_case_id}."
    )

    results = download_configured_apis(
        test_case_id, download_context, api_activity
    )
    for api_name, result in results.items():
        assert result["status_code"] == test_config["expected_http_status"], (
            f"{api_name} returned HTTP {result['status_code']}; expected "
            f"{test_config['expected_http_status']}."
        )
        assert result["error"] == test_config["expected_error"], (
            f"{api_name} returned error {result['error']!r}; expected "
            f"{test_config['expected_error']!r}."
        )
        assert result["message"] == test_config["expected_message"], (
            f"{api_name} returned message {result['message']!r}; expected "
            f"{test_config['expected_message']!r}."
        )
        assert result["download_url"] == test_config["expected_download_url"], (
            f"{api_name} returned download URL {result['download_url']!r}; "
            f"expected {test_config['expected_download_url']!r}."
        )
        assert result["file_path"] is None, (
            f"{api_name} produced a file for the configured negative scenario."
        )
