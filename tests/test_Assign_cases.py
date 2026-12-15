import json
import os
from pathlib import Path

import pytest
import requests
from dotenv import load_dotenv

with (Path(__file__).resolve().parents[1] / "config.json").open(encoding="utf-8") as config_file:
    CONFIG = json.load(config_file)["CONFIG"]


PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")

ASSIGN_CONFIG = CONFIG["assign_cases"]
TEST_CASES = [
    pytest.param(test_id, case_config, id=test_id)
    for test_id, case_config in ASSIGN_CONFIG["test_cases"].items()
    if "cases" not in case_config
] + [
    pytest.param(
        test_id,
        {**case_config, "case": case},
        id=f"{test_id}-{case['worklist']}-{case['case_number']}",
    )
    for test_id, case_config in ASSIGN_CONFIG["test_cases"].items()
    for case in case_config.get("cases", [])
]


@pytest.fixture
def api_activity(request):
    """Collect API activity for this test and expose it to report hooks."""
    calls = []
    request.node.api_activity = calls

    def add_call(activity):
        calls.append(activity)

    add_call.calls = calls
    return add_call


def make_payload(test_config):
    category_config = ASSIGN_CONFIG["categories"][test_config["category"]]
    case_inputs = {
        key: value
        for key, value in test_config["case"].items()
        if key != "worklist"
    }
    if "worklist" in test_config["case"] and "case_status" not in case_inputs:
        case_inputs["case_status"] = test_config["case"]["worklist"]
    case_payload = {
        **ASSIGN_CONFIG["case_defaults"],
        "assign_overflow_type": category_config["assign_overflow_type"],
        **test_config.get("case_overrides", {}),
        **case_inputs,
    }
    payload = {
        **ASSIGN_CONFIG["payload_defaults"],
        "img_center_id": ASSIGN_CONFIG["img_center_id"],
        **test_config.get("payload_overrides", {}),
        "cases": [case_payload],
    }
    for field in test_config.get("remove_fields", []):
        payload.pop(field, None)
    return payload


def response_reports_error(response):
    """Recognize common C# API error envelopes without requiring one exact shape."""
    try:
        body = response.json()
    except ValueError:
        return False

    if not isinstance(body, dict):
        return False
    if body.get("success") is False:
        return True
    for container in (body, body.get("response"), body.get("content")):
        if isinstance(container, dict):
            error = container.get("error")
            if error not in (None, False, 0, "0", ""):
                return True
    return False


def response_summary(response):
    try:
        body = response.json()
    except ValueError:
        return response.reason or "No response message"
    if isinstance(body, dict):
        for container in (body, body.get("response"), body.get("content")):
            if isinstance(container, dict):
                for field in ("message", "sys_msg", "detail"):
                    if container.get(field):
                        return str(container[field])
    return response.reason or "No response message"


def lookup_worklist_case(test_config, case_number, api_activity):
    """Resolve the supplied case number to the case_id required by assignment."""
    token = os.getenv("UAT_API_TOKEN", "").strip()
    base_url = os.getenv("UAT_BASE_URL", "").strip()
    assert token, "UAT_API_TOKEN must be set in the environment."
    assert base_url, "UAT_BASE_URL must be set in the environment."

    auth_scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
    headers = {
        "Authorization": f"{auth_scheme} {token}" if auth_scheme else token
    }
    worklist_config = CONFIG["view_docs"]
    path = worklist_config["worklist_path"].format(
        worklist=test_config["worklist"],
        imaging_center_id=test_config["lookup_img_center_id"],
    )
    url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
    response = requests.get(
        url,
        headers=headers,
        timeout=CONFIG["request_timeout_seconds"],
    )
    try:
        worklist_body = response.json()
    except ValueError:
        worklist_body = None
    api_activity({
        "operation": f"Find case {case_number} in {test_config['worklist']} worklist",
        "method": "GET",
        "url": url,
        "inputs": {
            "worklist": test_config["worklist"],
            "imaging_center_id": test_config["lookup_img_center_id"],
            "case_number": case_number,
        },
        "http_status": response.status_code,
        "response_message": response_summary(response),
        "response_body": "Worklist response received; searching for the configured case.",
    })
    response.raise_for_status()
    body = worklist_body if worklist_body is not None else response.json()
    cases = body.get(worklist_config["worklist_content_field"], [])
    if not isinstance(cases, list):
        raise AssertionError(
            f"{test_config['worklist']} worklist response did not contain a case list."
        )

    case_number_fields = ASSIGN_CONFIG["case_number_fields"]
    matching_case = next(
        (
            record
            for record in cases
            if isinstance(record, dict)
            and any(
                str(record.get(field)) == str(case_number)
                for field in case_number_fields
                if record.get(field) is not None
            )
        ),
        None,
    )
    assert matching_case is not None, (
        f"Case number {case_number} was not found in the "
        f"{test_config['worklist']} worklist."
    )
    case_id = next(
        (
            matching_case[field]
            for field in ASSIGN_CONFIG["case_id_fields"]
            if matching_case.get(field) is not None
        ),
        None,
    )
    assert case_id is not None, (
        f"Worklist record for case number {case_number} has no case_id."
    )
    api_activity.calls[-1]["inputs"]["resolved_case_id"] = case_id
    api_activity.calls[-1]["response_body"] = json.dumps(
        {"matched_case": matching_case}, indent=2, ensure_ascii=False
    )
    case_fields = {
        field: matching_case[field]
        for field in ("state", "modality", "modality_group", "case_status")
        if matching_case.get(field) not in (None, "")
    }
    return {
        **test_config,
        "case": {
            **test_config["case"],
            "case_id": case_id,
            **case_fields,
        },
    }


@pytest.mark.parametrize("test_id,test_config", TEST_CASES)
def test_assign_cases(test_id, test_config, api_activity, record_property):
    """Exercise configured Ready to Assign positive, negative, and payload cases."""
    record_property("Scenario", f"{test_id} - {test_config['scenario']}")
    if "worklist" in test_config["case"] and not test_config["case"].get("case_id"):
        test_config = lookup_worklist_case(
            test_config, test_config["case"]["case_number"], api_activity
        )

    payload = make_payload(test_config)

    # This case checks the generated request data only, so it does not assign a
    # second time to a case already covered by ASSIGN-002.
    if test_config["expected"] == "payload":
        for field, expected_value in test_config["expected_payload"].items():
            assert payload[field] == expected_value, (
                f"{test_id}: payload field {field!r} did not match configuration."
            )
        assert payload["cases"][0]["case_id"] == test_config["case"]["case_id"]
        api_activity({
            "operation": "Validate generated assignment request payload (no API request sent)",
            "method": "LOCAL",
            "url": ASSIGN_CONFIG["url"],
            "inputs": payload,
            "http_status": "N/A",
            "response_message": "Payload fields match the configured expected values.",
        })
        return

    auth_mode = test_config.get("auth", "uat")
    headers = {}
    if auth_mode == "uat":
        token = os.getenv("UAT_API_TOKEN", "").strip()
        assert token, "UAT_API_TOKEN must be set in the environment."
        auth_scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
        headers["Authorization"] = (
            f"{auth_scheme} {token}" if auth_scheme else token
        )
    elif auth_mode == "invalid":
        # An intentionally invalid sentinel for the negative authentication test.
        auth_scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
        invalid_token = "invalid-test-token"
        headers["Authorization"] = (
            f"{auth_scheme} {invalid_token}" if auth_scheme else invalid_token
        )

    try:
        response = requests.request(
            ASSIGN_CONFIG["method"],
            ASSIGN_CONFIG["url"],
            headers=headers,
            json=payload,
            timeout=CONFIG["request_timeout_seconds"],
        )
    except requests.RequestException as exc:
        api_activity({
            "operation": f"{test_id} - {test_config['scenario']}",
            "method": ASSIGN_CONFIG["method"],
            "url": ASSIGN_CONFIG["url"],
            "inputs": payload,
            "http_status": "",
            "response_message": str(exc),
            "response_body": "",
        })
        raise

    try:
        response_body = response.json()
        response_body_text = json.dumps(response_body, indent=2, ensure_ascii=False)
    except ValueError:
        response_body = None
        response_body_text = response.text
    activity = {
        "operation": f"{test_id} - {test_config['scenario']}",
        "method": ASSIGN_CONFIG["method"],
        "url": ASSIGN_CONFIG["url"],
        "inputs": payload,
        "http_status": response.status_code,
        "response_message": (
            response_body_text
            if test_config.get("report_full_response_as_message")
            and response_body is not None
            else response_summary(response)
        ),
    }
    if not test_config.get("report_full_response_as_message"):
        activity["response_body"] = response_body_text
    api_activity(activity)

    case = test_config["case"]
    detail = (
        f"{test_id} ({test_config['scenario']}) for case_number="
        f"{case.get('case_number')}, case_id={case.get('case_id')} returned "
        f"HTTP {response.status_code}: {response.text}"
    )
    if test_config["expected"] == "success":
        assert 200 <= response.status_code < 300, detail
        assert not response_reports_error(response), detail
    elif test_config["expected"] == "pmt_validation_error":
        assert 200 <= response.status_code < 300, detail
        assert isinstance(response_body, dict), (
            f"{test_id}: expected a JSON PMT validation response. {detail}"
        )
        expected_body = test_config["expected_response"]
        assert response_body.get("content") == expected_body["content"], (
            f"{test_id}: unexpected content field. {detail}"
        )
        business_response = response_body.get("response")
        assert isinstance(business_response, dict), (
            f"{test_id}: response field must be an object. {detail}"
        )
        for field, expected_value in expected_body["response"].items():
            assert business_response.get(field) == expected_value, (
                f"{test_id}: response.{field} was "
                f"{business_response.get(field)!r}; expected {expected_value!r}. "
                f"{detail}"
            )
    else:
        rejected = response.status_code >= 400 or response_reports_error(response)
        assert rejected, f"Expected API rejection, but request was accepted. {detail}"
