import os
from datetime import date
from email.message import Message
import mimetypes
from pathlib import Path
from urllib.parse import unquote
from zipfile import BadZipFile, ZipFile, is_zipfile

import pytest
import requests
from dotenv import load_dotenv

from config import CONFIG


PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")


@pytest.fixture(scope="module")
def download_context():
    base_url = os.getenv("UAT_BASE_URL")
    api_token = os.getenv("UAT_API_TOKEN")
    assert base_url, "UAT_BASE_URL must be set in the environment."
    assert api_token, "UAT_API_TOKEN must be set in the environment."

    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {api_token}"
    return {"session": session, "base_url": base_url}


def response_message(response):
    try:
        body = response.json()
    except ValueError:
        return None

    candidates = [body]
    if isinstance(body, dict):
        candidates.extend(
            value for value in body.values() if isinstance(value, dict)
        )
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        for field in ("message", "sys_msg", "detail"):
            message = candidate.get(field)
            if message:
                return str(message)
    return None


def download_filename(response, api_name, test_case_id):
    disposition = response.headers.get("Content-Disposition", "")
    message = Message()
    message["content-disposition"] = disposition
    filename = message.get_filename()

    if filename:
        filename = unquote(filename).replace("\\", "/").rsplit("/", 1)[-1]
    else:
        if response.content.startswith(b"PK"):
            extension = CONFIG["download_reports"]["zip_extension"]
        else:
            content_type = response.headers.get("Content-Type", "").lower()
            media_type = content_type.split(";", 1)[0].strip()
            extension = mimetypes.guess_extension(media_type) or ".bin"
        filename = f"new_reports{extension}"

    return f"{test_case_id}_{api_name}_{filename}"


def download_from_api(
    context,
    api_name,
    test_case_id,
    api_activity,
    save_response=True,
):
    config = CONFIG["download_reports"]
    api = config["apis"][api_name]
    url = api.get("url") or (
        f"{context['base_url'].rstrip('/')}/{api['path'].lstrip('/')}"
    )
    response = context["session"].request(
        api["method"],
        url,
        timeout=CONFIG["request_timeout_seconds"],
    )

    file_path = None
    if save_response and response.ok and response.content:
        output_directory = Path(config["output_directory"])
        output_directory.mkdir(parents=True, exist_ok=True)
        file_path = output_directory / download_filename(
            response, api_name, test_case_id
        )
        file_path.write_bytes(response.content)

    file_size_bytes = file_path.stat().st_size if file_path else 0
    api_activity(
        {
            "operation": f"Download new reports ({api_name})",
            "method": api["method"],
            "url": url,
            "http_status": response.status_code,
            "inputs": {
                "output_directory": config["output_directory"],
                "saved_file": str(file_path) if file_path else None,
                "file_size_bytes": file_size_bytes,
            },
            "response_message": (
                f"Saved report to {file_path} ({file_size_bytes} bytes)."
                if file_path
                else response_message(response)
            ),
        }
    )

    return {
        "status_code": response.status_code,
        "message": response_message(response),
        "file_path": file_path,
        "file_size_bytes": file_size_bytes,
    }


def get_completed_cases(context, api_activity):
    worklist = CONFIG["worklist"]
    url = (
        f"{context['base_url'].rstrip('/')}/"
        f"{worklist['path'].format(img_center_id=CONFIG['img_center_id']).lstrip('/')}"
    )
    params = {"img_center_id": CONFIG["img_center_id"]}
    response = context["session"].get(
        url,
        params=params,
        timeout=CONFIG["request_timeout_seconds"],
    )
    api_activity(
        {
            "operation": "Get completed cases",
            "method": "GET",
            "url": url,
            "http_status": response.status_code,
            "inputs": params,
            "response_message": response_message(response),
        }
    )
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict) or not isinstance(body.get("content"), list):
        raise AssertionError("Completed worklist response has no content list.")
    return body["content"]


def download_configured_apis(test_case_id, context, api_activity):
    apis = CONFIG["download_reports"]["test_cases"][test_case_id]["apis"]
    return {
        api_name: download_from_api(
            context, api_name, test_case_id, api_activity
        )
        for api_name in apis
    }


def assert_successful_downloads(results):
    for api_name, result in results.items():
        assert 200 <= result["status_code"] < 300, (
            f"{api_name} download failed with HTTP {result['status_code']}."
        )
        assert result["file_path"] is not None, (
            f"{api_name} returned an empty response; no report was downloaded."
        )
        assert result["file_path"].is_file(), (
            f"{api_name} report was not saved to the configured output folder."
        )
        assert result["file_path"].stat().st_size > 0, (
            f"{api_name} report file is empty."
        )


def assert_zip_downloads(results):
    assert_successful_downloads(results)
    expected_extension = CONFIG["download_reports"]["zip_extension"].lower()
    for api_name, result in results.items():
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


def assert_filename_metadata(results):
    config = CONFIG["download_reports"]
    today_tokens = {
        date.today().strftime(date_format)
        for date_format in config["date_formats"]
    }
    expected_center = config["imaging_center_name"].casefold()

    for api_name, result in results.items():
        filename = result["file_path"].name
        assert any(token in filename for token in today_tokens), (
            f"{api_name} ZIP filename does not contain today's date in a "
            f"configured format ({', '.join(config['date_formats'])}): "
            f"{filename}"
        )
        if expected_center:
            assert expected_center in filename.casefold(), (
                f"{api_name} ZIP filename does not contain the configured "
                f"imaging-center name {config['imaging_center_name']!r}."
            )


def test_DNR_001_download_new_reports_from_both_apis(
    download_context, api_activity
):
    """Download new reports through PHP and C# and save them to the configured folder."""
    results = download_configured_apis(
        "DNR_001", download_context, api_activity
    )
    assert_successful_downloads(results)


def test_DNR_002_php_and_csharp_download_results_are_consistent(
    download_context, api_activity
):
    """Compare successful API responses and saved report results."""
    results = download_configured_apis(
        "DNR_002", download_context, api_activity
    )
    assert_successful_downloads(results)

    php_result = results["php"]
    csharp_result = results["csharp"]
    assert php_result["status_code"] == csharp_result["status_code"], (
        "PHP and C# download APIs returned different HTTP status codes."
    )
    assert php_result["message"] == csharp_result["message"], (
        "PHP and C# download APIs returned different response messages."
    )


def test_DNR_003_downloaded_zip_exists_and_is_not_empty(
    download_context, api_activity
):
    """Verify both APIs save a non-empty ZIP file."""
    results = download_configured_apis(
        "DNR_003", download_context, api_activity
    )
    assert_zip_downloads(results)


def test_DNR_004_zip_filename_has_current_date_and_center_name(
    download_context, api_activity
):
    """Verify ZIP filenames contain today's date and configured center name."""
    results = download_configured_apis(
        "DNR_004", download_context, api_activity
    )
    assert_zip_downloads(results)
    assert_filename_metadata(results)


def test_DNR_005_downloaded_zip_archives_are_not_corrupted(
    download_context, api_activity
):
    """Verify downloaded ZIP archives can be opened and read without corruption."""
    results = download_configured_apis(
        "DNR_005", download_context, api_activity
    )
    assert_zip_downloads(results)
    for api_name, result in results.items():
        entries = read_zip_entries(result["file_path"])
        assert entries, f"{api_name} ZIP archive contains no report files."


def test_DNR_006_php_and_csharp_zip_contents_match(
    download_context, api_activity
):
    """Compare report names and exact contents in PHP and C# ZIP archives."""
    results = download_configured_apis(
        "DNR_006", download_context, api_activity
    )
    assert_zip_downloads(results)

    php_entries = read_zip_entries(results["php"]["file_path"])
    csharp_entries = read_zip_entries(results["csharp"]["file_path"])
    assert php_entries, "PHP ZIP archive contains no report files."
    assert csharp_entries, "C# ZIP archive contains no report files."
    assert php_entries.keys() == csharp_entries.keys(), (
        "PHP and C# ZIP archives contain different report names or case IDs."
    )
    for report_name in php_entries:
        assert php_entries[report_name] == csharp_entries[report_name], (
            f"Report contents differ for {report_name}."
        )


def test_DNR_007_download_without_authentication_is_rejected(
    download_context, api_activity
):
    """Verify both APIs reject requests without an authentication token."""
    unauthenticated_session = requests.Session()
    unauthenticated_session.headers.update(download_context["session"].headers)
    unauthenticated_session.headers.pop("Authorization", None)
    context = {**download_context, "session": unauthenticated_session}
    results = {
        api_name: download_from_api(
            context,
            api_name,
            "DNR_007",
            api_activity,
            save_response=False,
        )
        for api_name in CONFIG["download_reports"]["test_cases"]["DNR_007"][
            "apis"
        ]
    }

    for api_name, result in results.items():
        assert result["status_code"] in CONFIG["download_reports"][
            "unauthorized_expected_status_codes"
        ], (
            f"{api_name} accepted an unauthenticated request "
            f"(HTTP {result['status_code']})."
        )
        assert result["file_path"] is None, (
            f"{api_name} saved a report for an unauthenticated request."
        )


def test_DNR_008_download_does_not_change_case_workflow(
    download_context, api_activity
):
    """Verify selected Completed case records are unchanged by downloads."""
    config = CONFIG["download_reports"]
    case_ids = config["apis"]["csharp"]["case_ids"]
    assert case_ids, "Configure C# case_ids for DNR_008."
    case_id_field = config["case_id_field"]

    before_records = get_completed_cases(download_context, api_activity)
    before = {
        str(record[case_id_field]): record
        for record in before_records
        if str(record.get(case_id_field)) in set(map(str, case_ids))
    }
    missing_ids = set(map(str, case_ids)) - before.keys()
    assert not missing_ids, (
        f"Configured cases are missing from the Completed worklist: "
        f"{', '.join(sorted(missing_ids))}."
    )

    results = download_configured_apis(
        "DNR_008", download_context, api_activity
    )
    assert_successful_downloads(results)
    after_records = get_completed_cases(download_context, api_activity)
    after = {
        str(record[case_id_field]): record
        for record in after_records
        if str(record.get(case_id_field)) in set(map(str, case_ids))
    }
    assert before.keys() == after.keys(), (
        "The set of configured cases in Completed changed after downloading."
    )

    fields = config["worklist_comparison_fields"]
    for case_id in before:
        before_record = before[case_id]
        after_record = after[case_id]
        if fields:
            missing_fields = [
                field
                for field in fields
                if field not in before_record or field not in after_record
            ]
            assert not missing_fields, (
                f"Case {case_id} is missing configured comparison fields: "
                f"{', '.join(missing_fields)}."
            )
            before_record = {field: before_record[field] for field in fields}
            after_record = {field: after_record[field] for field in fields}
        assert before_record == after_record, (
            f"Case {case_id} status, assignment, or workflow details changed."
        )
