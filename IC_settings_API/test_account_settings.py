import json
import os
import secrets
import string
from datetime import datetime

import pytest
import requests
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

import config


LOCATION_ID = int(os.getenv("ACCOUNT_LOCATION_ID", "4118"))
BASE_URL = config.CRITICAL_FINDING_BASE_URL
ADDRESS_URL = f"{BASE_URL}/settings/user/address/{LOCATION_ID}"
PASSWORD_URL = f"{BASE_URL}/user/change_password/{LOCATION_ID}"
ADDRESS_REPORT = os.getenv(
    "ACCOUNT_ADDRESS_REPORT",
    os.path.join(os.path.dirname(__file__), "account_address_validation.xlsx"),
)
PASSWORD_REPORT = os.getenv(
    "ACCOUNT_PASSWORD_REPORT",
    os.path.join(os.path.dirname(__file__), "account_password_validation.xlsx"),
)
PASSWORD_STATE_FILE = os.getenv(
    "ACCOUNT_PASSWORD_STATE",
    os.path.join(os.path.dirname(__file__), "account_password_state.json"),
)
ADDRESS_ROWS = []
PASSWORD_ROWS = []


def _headers():
    token = config.TOKEN or os.getenv("API_AUTH_TOKEN")
    if token and not token.lower().startswith("bearer "):
        token = "Bearer " + token
    return {"Authorization": token} if token else {}


def _json(response):
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"Response was not JSON: {response.text[:500]}")
    return body


def save_address_report():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Account Address Results"
    headers = [
        "Run Time", "Field", "Original Value", "Changed Value",
        "Value After PUT/GET", "GET Status", "Address PUT Status",
        "Password PUT Status", "GET Response", "Address PUT Response",
        "Password PUT Response", "Overall Result",
    ]
    sheet.append(headers)
    for row in ADDRESS_ROWS:
        sheet.append(row)

    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
        cell.alignment = Alignment(horizontal="center")

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column in sheet.columns:
        width = min(max(len(str(cell.value or "")) for cell in column) + 2, 80)
        sheet.column_dimensions[column[0].column_letter].width = width
    workbook.save(ADDRESS_REPORT)


def save_password_report():
    headers = [
        "Run Time", "Old Password Source", "New Password Version",
        "PUT Status", "Response Message", "Result",
    ]

    if os.path.exists(PASSWORD_REPORT):
        workbook = load_workbook(PASSWORD_REPORT)
        sheet = workbook["Change Password Results"]
    else:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Change Password Results"
        sheet.append(headers)

    for row in PASSWORD_ROWS:
        sheet.append(row)

    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
        cell.alignment = Alignment(horizontal="center")

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column in sheet.columns:
        width = min(max(len(str(cell.value or "")) for cell in column) + 2, 80)
        sheet.column_dimensions[column[0].column_letter].width = width
    workbook.save(PASSWORD_REPORT)


def pytest_sessionfinish(session, exitstatus):
    save_address_report()
    save_password_report()


def test_account_address_update_and_verify(request):
    run_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with requests.Session() as session:
        original_response = session.get(ADDRESS_URL, headers=_headers(), timeout=30)
        assert original_response.status_code == 200, (
            f"Address GET failed: {original_response.status_code}: {original_response.text[:500]}"
        )
        original_body = _json(original_response)
        original = original_body.get("content")
        assert isinstance(original, dict), original_body

        payload = dict(original)
        old_postal_code = str(payload.get("postal_code", ""))
        changed_postal_code = "12086" if old_postal_code != "12086" else "12085"
        payload["postal_code"] = changed_postal_code

        put_response = session.put(
            ADDRESS_URL,
            headers=_headers(),
            json=payload,
            timeout=30,
        )
        put_body = _json(put_response)
        assert put_response.status_code == 200, (
            f"Address PUT failed: {put_response.status_code}: {put_response.text[:500]}"
        )
        assert put_body.get("response", {}).get("error") == 0, put_body

        verify_response = session.get(ADDRESS_URL, headers=_headers(), timeout=30)
        verify_body = _json(verify_response)
        assert verify_response.status_code == 200, (
            f"Address verification GET failed: {verify_response.status_code}: {verify_response.text[:500]}"
        )
        actual = verify_body.get("content")
        assert isinstance(actual, dict), verify_body

        for field in (
            "address_1", "address_2", "city", "state",
            "postal_code", "country", "mobile_number",
        ):
            changed_value = payload.get(field)
            actual_value = actual.get(field)
            result = "PASS" if actual_value == changed_value else "FAIL"

            ADDRESS_ROWS.append([
                run_time,
                field,
                original.get(field),
                changed_value,
                actual_value,
                verify_response.status_code,
                put_response.status_code,
                "N/A",
                verify_response.text[:200],
                put_body.get("response", {}).get("message", ""),
                result,
            ])

            assert result == "PASS", (
                f"{field}: expected {changed_value!r}, got {actual_value!r}; body={verify_body}"
            )

        set_api_response_details(request, [
            ("Address GET (original)", original_response, original_body),
            ("Address PUT", put_response, put_body),
            ("Address GET (verification)", verify_response, verify_body),
        ])
        request.node.api_status_labels = ("Address original GET", "Address PUT", "Address verification GET")
        request.node.api_status_summary = (
            str(original_response.status_code),
            str(put_response.status_code),
            str(verify_response.status_code),
        )

        save_address_report()


def get_password_state():
    try:
        with open(PASSWORD_STATE_FILE, "r", encoding="utf-8") as state_file:
            state = json.load(state_file)
            old_password = state.get("latest_password")
            version = int(state.get("version", 0))
            if old_password:
                return old_password, version
    except (FileNotFoundError, json.JSONDecodeError, ValueError, TypeError):
        pass

    return os.getenv("ACCOUNT_OLD_PASSWORD", "Docpanel@2025"), 0


def test_change_password_rotates_and_verifies_update():
    run_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    old_password, version = get_password_state()
    suffix = secrets.choice(string.digits) + "".join(
        secrets.choice(string.ascii_uppercase + string.digits) for _ in range(5)
    )
    new_password = f"Docpanel@2025!{suffix}"

    with requests.Session() as session:
        response = session.put(
            PASSWORD_URL,
            headers=_headers(),
            json={"old_password": old_password, "new_password": new_password},
            timeout=30,
        )
        body = _json(response)
        result = "PASS" if (
            response.status_code == 200
            and body.get("response", {}).get("error") == 0
        ) else "FAIL"

        PASSWORD_ROWS.append([
            run_time,
            "State file / environment" if version == 0 else "Latest password state",
            f"Password v{version + 1}",
            response.status_code,
            body.get("response", {}).get("message", ""),
            result,
        ])

        assert result == "PASS", (
            f"Password change failed: status={response.status_code}, body={body}"
        )

        with open(PASSWORD_STATE_FILE, "w", encoding="utf-8") as state_file:
            json.dump({
                "latest_password": new_password,
                "version": version + 1,
            }, state_file)


@pytest.mark.parametrize(
    "test_location_id,should_pass",
    [(str(LOCATION_ID), True), ("", False), ("invalid", False)],
)
def test_account_location_id_validation(test_location_id, should_pass):
    run_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    address_url = f"{BASE_URL}/settings/user/address/{test_location_id}"
    password_url = f"{BASE_URL}/user/change_password/{test_location_id}"

    with requests.Session() as session:
        get_response = session.get(address_url, headers=_headers(), timeout=30)
        get_body = _json(get_response) if get_response.status_code == 200 else None

        put_response = None
        put_body = None
        if get_response.status_code == 200 and isinstance(get_body, dict):
            content = get_body.get("content")
            if isinstance(content, dict):
                put_response = session.put(
                    address_url,
                    headers=_headers(),
                    json=content,
                    timeout=30,
                )
                put_body = _json(put_response) if put_response.status_code == 200 else None

        old_password, _ = get_password_state()
        password_response = session.put(
            password_url,
            headers=_headers(),
            json={"old_password": old_password, "new_password": old_password},
            timeout=30,
        )
        password_body = _json(password_response) if password_response.status_code == 200 else None

        get_message = get_response_message(get_body) if get_body else (get_response.text[:200] if get_response.text else "No Response")
        if get_body and not get_message:
            get_message = "Success"

        address_message = get_response_message(put_body) if put_body else "Not Sent"
        password_message = get_response_message(password_body) if password_body else (password_response.text[:200] if password_response.text else "No Response")

        get_success = get_response.status_code == 200
        address_put_success = (
            put_response is not None
            and put_response.status_code == 200
            and isinstance(put_body, dict)
            and put_body.get("response", {}).get("error") == 0
        )
        password_put_success = (
            password_response.status_code == 200
            and isinstance(password_body, dict)
            and password_body.get("response", {}).get("error") == 0
        )

        valid_id = get_success and address_put_success and password_put_success
        rejected = not valid_id
        result = "PASS" if (valid_id if should_pass else rejected) else "FAIL"

        ADDRESS_ROWS.append([
            run_time,
            f"Location ID: {test_location_id or 'EMPTY'}",
            "-",
            test_location_id,
            str(get_response.status_code),
            put_response.status_code if put_response else "Not Sent",
            password_response.status_code,
            get_message,
            address_message,
            password_message,
            result,
        ])
        save_address_report()

        assert result == "PASS", (
            f"Location ID={test_location_id!r}, GET={get_response.status_code}, "
            f"PUT={put_response.status_code if put_response else 'Not Sent'}"
        )


def get_response_message(body):
    if not isinstance(body, dict):
        return ""
    response = body.get("response")
    if isinstance(response, dict):
        return response.get("message") or response.get("sys_msg") or ""
    return body.get("message") or body.get("sys_msg") or ""


def set_api_response_details(request, calls):
    request.node.api_response_details = [
        (
            operation,
            {
                "http_status": response.status_code,
                "response_message": get_response_message(body) if body else (response.reason or ""),
                "response_body": json.dumps(body, indent=2, ensure_ascii=False) if body else response.text[:2000],
            },
        )
        for operation, response, body in calls
    ]
