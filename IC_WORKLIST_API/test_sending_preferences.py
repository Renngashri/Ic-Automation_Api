import copy
import json
import os
import time
from datetime import datetime

import pytest
import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

import config


IMG_CENTER_ID = int(os.getenv("SENDING_PREFERENCE_IMG_CENTER_ID", "4118"))
BASE_URL = config.SENDING_PREFERENCE_BASE_URL
GET_URL = f"{BASE_URL}/radiologypreferences/{IMG_CENTER_ID}"
POST_URL = GET_URL
REPORT_FILE = os.getenv(
    "SENDING_PREFERENCE_REPORT",
    os.path.join(os.path.dirname(__file__), "sending_preference_validation.xlsx"),
)
RESTORE_AFTER_TEST = os.getenv("SENDING_PREFERENCE_RESTORE", "false").lower() in {
    "1", "true", "yes"
}
RUN_ID = datetime.now().strftime("%Y%m%d-%H%M%S")
REPORT_ROWS = []

ROTATION_STATE_FILE = os.getenv(
    "SENDING_PREFERENCE_ROTATION_STATE",
    os.path.join(os.path.dirname(__file__), "sending_preference_rotation.json"),
)

PREFERENCE_PATTERNS = [
    ["love"] * 3 + ["yes"] * 3 + ["no"] * 4,
    ["no"] * 3 + ["yes"] * 3 + ["love"] * 4,
]


def _headers():
    token = config.TOKEN or os.getenv("SENDING_PREFERENCE_AUTH") or os.getenv("API_AUTH_TOKEN")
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


def get_preferences(session):
    global LAST_GET_STATUS
    response = session.get(GET_URL, headers=_headers(), timeout=30)
    LAST_GET_STATUS = response.status_code
    body = _json(response)
    assert "sections" in body, body
    return body


LAST_POST_STATUS = None
LAST_GET_STATUS = None
LAST_POST_MESSAGE = ""


def get_response_message(body):
    if isinstance(body, dict):
        response = body.get("response")
        if isinstance(response, dict):
            return response.get("message") or response.get("sys_msg") or ""
        if "message" in body:
            return body.get("message") or ""
    return str(body)


def post_preferences(session, payload):
    global LAST_POST_STATUS, LAST_POST_MESSAGE

    response = session.post(POST_URL, headers=_headers(), json=payload, timeout=30)
    body = _json(response)
    LAST_POST_STATUS = response.status_code
    LAST_POST_MESSAGE = get_response_message(body)

    if isinstance(body, dict):
        assert body.get("response", {}).get("error") != 1, body
    return body


def find_section_room(preferences, section_key, room_key):
    for section in preferences["sections"]:
        if section["key"] == section_key:
            for room in section["rooms"]:
                if room["key"] == room_key:
                    return section, room
    pytest.fail(f"Room not found: section={section_key}, room={room_key}")


def find_region(room, region_key):
    for region in room.get("regions", []):
        if region["key"] == region_key:
            return region
    pytest.fail(f"Region not found: key={region_key}")


def save_excel_report():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sending Preference Results"

    headers = [
        "Room", "Previous Value", "Changed Value", "Value After POST/GET",
        "Run Date", "Run Duration", "POST Status", "GET Status",
        "POST Response", "GET Response", "Overall Result",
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


def get_next_preference_pattern():
    try:
        with open(ROTATION_STATE_FILE, "r", encoding="utf-8") as state_file:
            next_index = int(json.load(state_file).get("next_index", 0))
    except (FileNotFoundError, json.JSONDecodeError, ValueError, TypeError):
        next_index = 0

    pattern = PREFERENCE_PATTERNS[next_index % len(PREFERENCE_PATTERNS)]

    with open(ROTATION_STATE_FILE, "w", encoding="utf-8") as state_file:
        json.dump({"next_index": (next_index + 1) % len(PREFERENCE_PATTERNS)}, state_file)

    return copy.deepcopy(pattern)


def test_change_and_verify_first_ten_sending_rooms():
    run_started_at = datetime.now()
    run_start_timer = time.perf_counter()

    with requests.Session() as session:
        original = get_preferences(session)

        target_rooms = []
        for section in original["sections"]:
            for room in section.get("rooms", []):
                target_rooms.append((section["key"], room["key"], room["name"]))
                if len(target_rooms) == 10:
                    break
            if len(target_rooms) == 10:
                break

        pattern = get_next_preference_pattern()
        payload = copy.deepcopy(original)
        previous_values = {}

        for index, (section_key, room_key, room_name) in enumerate(target_rooms):
            preference = pattern[index]

            _, original_room = find_section_room(original, section_key, room_key)
            previous_value = original_room.get("preference")
            if previous_value is None:
                region_preferences = [
                    region.get("roomRegionModalityPreference")
                    for region in original_room.get("regions", [])
                ]
                previous_value = (
                    region_preferences[0]
                    if region_preferences
                    else original_room.get("roomRegionModalityPreference")
                )
            previous_values[room_key] = previous_value

            _, payload_room = find_section_room(payload, section_key, room_key)
            payload_room["selected"] = True
            payload_room["preference"] = preference

            for region in payload_room.get("regions", []):
                region["selected"] = True
                region["roomRegionModalityPreference"] = preference

            if "room_Region_Modality_Id" in payload_room:
                payload_room["roomRegionModalityPreference"] = preference

        post_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        run_start = time.time()
        post_preferences(session, payload)
        updated = get_preferences(session)
        run_duration = time.time() - run_start

        for index, (section_key, room_key, room_name) in enumerate(target_rooms):
            preference = pattern[index]
            _, updated_room = find_section_room(updated, section_key, room_key)

            actual_value = updated_room.get("preference")
            if actual_value is None:
                region_preferences = [
                    region.get("roomRegionModalityPreference")
                    for region in updated_room.get("regions", [])
                ]
                actual_value = (
                    region_preferences[0]
                    if region_preferences
                    else updated_room.get("roomRegionModalityPreference")
                )

            REPORT_ROWS.append([
                room_name,
                previous_values[room_key],
                preference,
                actual_value,
                datetime.fromtimestamp(run_start).strftime("%Y-%m-%d"),
                f"{run_duration:.2f} seconds",
                LAST_POST_STATUS,
                LAST_GET_STATUS,
                LAST_POST_MESSAGE,
                "PASS" if actual_value == preference else "FAIL",
            ])
            save_excel_report()

            assert actual_value == preference, (
                f"Room {room_name} mismatch: "
                f"expected={preference!r}, actual={actual_value!r}"
            )


@pytest.mark.parametrize(
    "test_location_id,should_pass",
    [(str(IMG_CENTER_ID), True), ("", False), ("invalid", False)],
)
def test_sending_preferences_location_id_validation(test_location_id, should_pass):
    run_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    url = f"{BASE_URL}/radiologypreferences/{test_location_id}"

    with requests.Session() as session:
        get_response = session.get(url, headers=_headers(), timeout=30)
        get_body = _json(get_response) if get_response.status_code == 200 else None
        valid_get = get_response.status_code == 200 and isinstance(get_body, dict)

        post_response = None
        post_body = None
        if valid_get:
            post_response = session.post(
                url,
                headers=_headers(),
                json={"sections": get_body.get("sections", [])},
                timeout=30,
            )
            post_body = _json(post_response) if post_response.status_code == 200 else None

        accepted = valid_get and (
            post_response is not None
            and post_response.status_code == 200
            and isinstance(post_body, dict)
        )
        rejected = not accepted
        result = "PASS" if (accepted if should_pass else rejected) else "FAIL"

        post_message = get_response_message(post_body) if post_body else "Not Sent"
        if get_body and isinstance(get_body, dict):
            get_message = get_response_message(get_body)
            if not get_message:
                get_message = "Success"
        else:
            get_message = get_response.text[:200] if get_response.text else "No Response"

        REPORT_ROWS.append([
            "Location ID " + (test_location_id or "EMPTY"),
            "-",
            "-",
            "-",
            run_time,
            "0.00 seconds",
            post_response.status_code if post_response else "Not Sent",
            get_response.status_code,
            post_message,
            get_message,
            result,
        ])
        save_excel_report()

        assert result == "PASS", (
            f"Location ID={test_location_id!r}, GET={get_response.status_code}, "
            f"POST={post_response.status_code if post_response else 'Not Sent'}"
        )
