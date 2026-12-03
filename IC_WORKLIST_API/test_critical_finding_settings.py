import copy
import os
from datetime import datetime
import time

import pytest
import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

import config


BASE_URL = config.CRITICAL_FINDING_BASE_URL
IMG_CENTER_ID = int(os.getenv("CRITICAL_FINDING_IMG_CENTER_ID", "4118"))
GET_URL = f"{BASE_URL}/settings/get_critical_finding_contact/{IMG_CENTER_ID}"
POST_URL = f"{BASE_URL}/settings/critical_finding_contact_update"
REPORT_FILE = os.getenv(
    "CRITICAL_FINDING_REPORT",
    os.path.join(os.path.dirname(__file__), "critical_finding_validation.xlsx"),
)
RUN_ID = datetime.now().strftime("%Y%m%d-%H%M%S")
RESTORE_AFTER_TEST = os.getenv("CRITICAL_FINDING_RESTORE", "false").lower() in {"1", "true", "yes"}
REPORT_ROWS = []
LAST_POST_STATUS = None
LAST_IC_GET_STATUS = None
LAST_POST_MESSAGE = ""


def _headers():
    token = config.TOKEN or os.getenv("CRITICAL_FINDING_AUTH") or os.getenv("API_AUTH_TOKEN")
    if token and not token.lower().startswith("bearer "):
        token = "Bearer " + token
    return {"Authorization": token} if token else {}


def _json(response):
    assert response.status_code == 200, (
        f"Expected HTTP 200, got {response.status_code}: {response.text[:500]}"
    )
    try:
        return response.json()
    except ValueError:
        pytest.fail(f"Response was not JSON: {response.text[:500]}")


def get_settings(session):
    global LAST_IC_GET_STATUS
    response = session.get(GET_URL, headers=_headers(), timeout=30)
    LAST_IC_GET_STATUS = response.status_code
    body = _json(response)
    content = body.get("content", [])
    assert content, "GET content is empty"
    return content[0]


def get_response_message(body):
    if isinstance(body, dict):
        response = body.get("response")
        if isinstance(response, dict):
            return response.get("message") or response.get("sys_msg") or ""
        return body.get("message") or body.get("sys_msg") or ""
    return str(body)


def post_settings(session, payload):
    global LAST_POST_STATUS, LAST_POST_MESSAGE
    response = session.post(POST_URL, headers=_headers(), json=payload, timeout=30)
    LAST_POST_STATUS = response.status_code
    body = _json(response)
    LAST_POST_MESSAGE = get_response_message(body)
    assert body.get("response", {}).get("error") == 0, body
    return body


def build_payload(settings):
    return {
        "img_center_id": IMG_CENTER_ID,
        "critical_finding_instructions": copy.deepcopy(
            settings["critical_finding_instructions"]
        ),
        "critical_finding_operation_instructions": copy.deepcopy(
            settings["critical_finding_operation_instructions"]
        ),
        "critical_finding_contact": copy.deepcopy(settings["critical_finding_contact"]),
    }


def get_field(settings, parts):
    section = parts[0]
    if len(parts) == 2:
        return settings[section][parts[1]]
    return settings[section][int(parts[1])][parts[2]]


def save_excel_report():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Validation Results"

    headers = [
        "Run Time",
        "Field Path",
        "Original Value",
        "Changed Value",
        "Value After IC GET",
        "IC UAT Result",
        "Run Duration",
        "POST Status",
        "IC GET Status",
        "Response Message",
        "Overall Result",
    ]
    sheet.append(headers)

    for row in REPORT_ROWS:
        sheet.append(row)

    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
        cell.alignment = Alignment(horizontal="center")

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions

    for column in sheet.columns:
        max_length = max(len(str(cell.value or "")) for cell in column)
        sheet.column_dimensions[column[0].column_letter].width = min(max_length + 2, 80)

    workbook.save(REPORT_FILE)


def pytest_sessionfinish(session, exitstatus):
    save_excel_report()


def test_update_all_critical_finding_fields_once(request):
    run_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    run_started = time.perf_counter()

    with requests.Session() as session:
        original = get_settings(session)
        payload = build_payload(original)

        changed_values = {
            "critical_finding_instructions.emergent_finding": f"UAT {RUN_ID} - emergent finding",
            "critical_finding_instructions.urgent_finding": f"UAT {RUN_ID} - urgent finding",
            "critical_finding_operation_instructions.emergent_finding": f"UAT {RUN_ID} - operation emergent finding",
            "critical_finding_operation_instructions.urgent_finding": f"UAT {RUN_ID} - operation urgent finding",
            "critical_finding_contact.0.name": f"ciratest {RUN_ID}",
            "critical_finding_contact.0.email": f"ciratest.{RUN_ID}@gmail.com",
            "critical_finding_contact.0.mobile_number": f"+120134{RUN_ID[-6:].replace('-', '')}",
            "critical_finding_contact.0.remark": f"test remark {RUN_ID}",
        }

        for path, changed_value in changed_values.items():
            parts = path.split(".")
            if len(parts) == 2:
                payload[parts[0]][parts[1]] = changed_value
            else:
                payload[parts[0]][int(parts[1])][parts[2]] = changed_value

        post_settings(session, payload)
        ic_updated = get_settings(session)
        run_duration = f"{time.perf_counter() - run_started:.2f} seconds"

        for path, changed_value in changed_values.items():
            parts = path.split(".")
            original_value = get_field(original, parts)
            ic_actual = get_field(ic_updated, parts)
            ic_result = "PASS" if ic_actual == changed_value else "FAIL"
            overall = "PASS" if ic_result == "PASS"  else "FAIL"

            REPORT_ROWS.append([
                run_time,
                path,
                original_value,
                changed_value,
                ic_actual,
                ic_result,
                run_duration,
                LAST_POST_STATUS,
                LAST_IC_GET_STATUS,
                LAST_POST_MESSAGE,
                overall,
            ])

            assert overall == "PASS", (
                f"{path}: IC={ic_actual!r}, expected={changed_value!r}"
            )

        batch_results = [row[-1] for row in REPORT_ROWS[-8:]]
        batch_overall = "PASS" if all(result == "PASS" for result in batch_results) else "FAIL"
        request.node.api_status_summary = (
            str(LAST_POST_STATUS),
            str(LAST_IC_GET_STATUS),
            batch_overall,
        )
        save_excel_report()


@pytest.mark.parametrize(
    "test_location_id,should_pass",
    [(str(IMG_CENTER_ID), True), ("", False), ("invalid", False)],
)
def test_get_critical_finding_location_id_validation(test_location_id, should_pass):
    run_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    url = f"{BASE_URL}/settings/get_critical_finding_contact/{test_location_id}"

    with requests.Session() as session:
        response = session.get(url, headers=_headers(), timeout=30)
        body = _json(response) if response.status_code == 200 else None

        valid_response = (
            response.status_code == 200
            and isinstance(body, dict)
            and body.get("response", {}).get("error") == 0
        )
        rejected_response = not valid_response
        result = "PASS" if (valid_response if should_pass else rejected_response) else "FAIL"

        REPORT_ROWS.append([
            run_time,
            f"Location ID validation: {test_location_id or 'EMPTY'}",
            "-",
            test_location_id,
            str(response.status_code),
            "PASS" if valid_response else "FAIL",
            "0.00 seconds",
            "-",
            response.status_code,
            get_response_message(body or {}) if body else response.text[:200],
            result,
        ])
        save_excel_report()

        assert result == "PASS", (
            f"Location ID={test_location_id!r}, status={response.status_code}, "
            f"body={body or response.text[:500]}"
        )
