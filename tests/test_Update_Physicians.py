"""Live C# physician update verification. Enable with RUN_UPDATE_PHYSICIANS=1."""
import copy
import json
import os
from pathlib import Path
from urllib.parse import quote

import pytest
import requests
from dotenv import load_dotenv

with (Path(__file__).resolve().parents[1] / "config.json").open(encoding="utf-8") as config_file:
    CONFIG = json.load(config_file)["CONFIG"]

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
CFG = CONFIG["update_physicians"]


def value_at_path(value, path):
    for key in path:
        if not isinstance(value, dict) or key not in value:
            pytest.fail(f"Missing response field: {key}", pytrace=False)
        value = value[key]
    return value


def render(value, inputs):
    """Expand placeholders in configured JSON while preserving case ID type."""
    if isinstance(value, dict):
        return {key: render(item, inputs) for key, item in value.items()}
    if isinstance(value, list):
        return [render(item, inputs) for item in value]
    if isinstance(value, str):
        for key, item in inputs.items():
            if value == "{" + key + "}":
                return item
        return value.format(**inputs)
    return value


def endpoint(base, path, **inputs):
    encoded = {key: quote(str(value), safe="") for key, value in inputs.items()}
    return base.rstrip("/") + "/" + path.format(**encoded).lstrip("/")


@pytest.fixture
def physician_context():
    if os.getenv("RUN_UPDATE_PHYSICIANS") != "1":
        pytest.skip("Set RUN_UPDATE_PHYSICIANS=1 to enable the live update test")
    assert CFG["update_method"] and CFG["update_path"] and CFG["update_payload"] is not None, (
        "Configure the C# update method, path and JSON payload in config.py"
    )
    token = os.getenv("UAT_API_TOKEN", "").strip()
    worklist_base = os.getenv("UAT_BASE_URL", "").strip()
    csharp_base = os.getenv("ANALYTICS_UAT_BASE_URL", "").strip()
    assert token and worklist_base and csharp_base, (
        "Set UAT_API_TOKEN, UAT_BASE_URL and ANALYTICS_UAT_BASE_URL"
    )
    with requests.Session() as session:
        scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
        session.headers["Authorization"] = f"{scheme} {token}" if scheme else token
        yield session, worklist_base, csharp_base


def get_json(session, url, api_activity, operation, inputs=None):
    response = session.get(url, timeout=CONFIG["request_timeout_seconds"])
    try:
        response_body = json.dumps(
            response_summary(response.json(), operation), indent=2, ensure_ascii=False
        )
    except ValueError:
        response_body = response.text
    # This report only records physician update requests, never supporting GETs.
    if api_activity is not None and operation == "Update study physicians":
        api_activity({"operation": operation, "method": "GET", "url": url,
                      "http_status": response.status_code, "inputs": inputs or {},
                      "response_message": response.reason, "response_body": response_body,
                      "response_fields_only": True})
    assert response.status_code == 200, f"GET returned HTTP {response.status_code}"
    try:
        return response.json()
    except ValueError:
        pytest.fail("GET response is not JSON")


def contains_physician(doctors, physician, fields):
    return any(isinstance(doctor, dict) and all(doctor.get(k) == physician[k] for k in fields) for doctor in doctors)


def contains_all_physicians(doctors, physicians, fields):
    return all(contains_physician(doctors, physician, fields) for physician in physicians)


def response_summary(body, operation):
    """Keep the report focused on response fields used by this scenario."""
    if not isinstance(body, dict):
        return body
    if operation == "Get worklist":
        cases = value_at_path(body, CFG["worklist_list_path"])
        return {"case_ids": [
            next((case[field] for field in CFG["worklist_case_id_fields"]
                  if case.get(field) not in (None, "")), None)
            for case in cases if isinstance(case, dict)
        ]}
    if operation in {
        "Get case before update",
        "Verify case after update",
        "Verify other study after update",
        "Verify restored physicians",
    }:
        detail = value_at_path(body, CFG["case_detail_object_path"])
        physicians = detail.get(CFG["physicians_field"], [])
        return {
            "case_id": value_at_path(detail, CFG["case_id_path"]),
            "study_id": value_at_path(detail, CFG["study_id_path"]),
            "requesting_physician": [
                {field: doctor.get(field) for field in CFG["verification_fields"]}
                for doctor in physicians if isinstance(doctor, dict)
            ],
        }
    if operation == "Update study physicians":
        content = body.get("content", {})
        if not isinstance(content, dict):
            content = {}
        if "response" in body:
            return {
                "message": content.get("message", body.get("message")),
                "response": body["response"],
            }
    return body


def physician_signature(doctors):
    return [
        json.dumps(
            {key: value for key, value in doctor.items() if key != "source_ts"},
            sort_keys=True,
            ensure_ascii=False,
        )
        for doctor in doctors if isinstance(doctor, dict)
    ]


def restore_original_physicians(session, update_url, detail_url, study_id, case_id,
                                original_doctors, api_activity):
    restore_payload = render(
        CFG["update_payload"],
        {"study_id": study_id, "physicians": original_doctors},
    )
    response = session.request(
        CFG["update_method"], update_url, json=restore_payload,
        timeout=CONFIG["request_timeout_seconds"],
    )
    try:
        response_body = json.dumps(
            response_summary(response.json(), "Update study physicians"),
            indent=2, ensure_ascii=False,
        )
    except ValueError:
        response_body = response.text
    assert response.status_code == CFG["expected_update_status"], (
        "Unexpected physician changes were detected and restoration failed"
    )
    restored_case = value_at_path(get_json(
        session, detail_url, api_activity, "Verify restored physicians",
        {"case_id": case_id},
    ), CFG["case_detail_object_path"])
    restored_doctors = restored_case.get(CFG["physicians_field"], [])
    assert physician_signature(restored_doctors) == physician_signature(original_doctors), (
        "Original physician details were not restored"
    )


def restore_if_changed(session, update_url, detail_url, study_id, case_id,
                       original_doctors, api_activity):
    """Restore a study's physician list after a test, including assertion failures."""
    current = value_at_path(get_json(
        session, detail_url, None, "Get case before update", {"case_id": case_id}
    ), CFG["case_detail_object_path"])
    current_doctors = current.get(CFG["physicians_field"], [])
    assert isinstance(current_doctors, list), "Current physician list is not a list"
    if physician_signature(current_doctors) != physician_signature(original_doctors):
        restore_original_physicians(
            session, update_url, detail_url, study_id, case_id,
            original_doctors, api_activity,
        )


@pytest.mark.parametrize("test_config", [pytest.param(case, id=name) for name, case in CFG["test_cases"].items()])
def test_update_physicians(physician_context, test_config, record_property,
                           api_activity, request):
    """Exercise configured physician update and validation scenarios."""
    record_property("Scenario", test_config["scenario"])
    physicians = test_config.get("physicians", [])
    expected_outcome = test_config["expected_outcome"]
    valid_update = expected_outcome in {"success", "conditional_success"}
    session, worklist_base, csharp_base = physician_context
    if valid_update:
        empty_list_case = test_config.get("payload_overrides", {}).get("physicianlist") == []
        assert physicians or test_config.get("requires_existing_physician") or empty_list_case, (
            "Configure physician data or an existing physician update in config.py"
        )
        required_fields = ("physician_name", "physician_email", "physician_contactno")
        for index, physician in enumerate(physicians, start=1):
            assert all(physician.get(field) for field in required_fields), (
                f"Configure physician name, email and contact number for physician {index} in config.py"
            )
    worklist_url = endpoint(worklist_base, CFG["worklist_path"], worklist=CFG["worklist"], img_center_id=CFG["img_center_id"])
    worklist_inputs = {"worklist": CFG["worklist"], "img_center_id": CFG["img_center_id"]}
    cases = value_at_path(get_json(
        session, worklist_url, None, "Get worklist", worklist_inputs
    ), CFG["worklist_list_path"])
    assert isinstance(cases, list), "Worklist must contain a list of cases"
    case_ids = [next((case[field] for field in CFG["worklist_case_id_fields"] if case.get(field) not in (None, "")), None) for case in cases if isinstance(case, dict)]
    case_ids = [case_id for case_id in case_ids if case_id is not None]
    assert case_ids, "No case IDs were found in the configured worklist"
    case_ids.sort(key=str)

    request_study_id = None
    if test_config.get("verify_other_study_unchanged"):
        candidates = []
        for candidate_id in case_ids:
            candidate_url = endpoint(
                csharp_base, CFG["case_detail_path"], case_id=candidate_id
            )
            candidate = value_at_path(get_json(
                session, candidate_url, None,
                "Get case before update", {"case_id": candidate_id},
            ), CFG["case_detail_object_path"])
            candidate_study_id = value_at_path(candidate, CFG["study_id_path"])
            candidate_doctors = candidate.get(CFG["physicians_field"])
            if candidate_study_id in (None, "") or not isinstance(candidate_doctors, list):
                continue
            if candidates and str(candidate_study_id) != str(candidates[0]["study_id"]):
                case_id = candidates[0]["case_id"]
                study_id = candidates[0]["study_id"]
                detail_url = candidates[0]["url"]
                before = candidates[0]["detail"]
                doctors = candidates[0]["physicians"]
                other_case_id = candidate_id
                other_study_id = candidate_study_id
                other_detail_url = candidate_url
                other_before = candidate
                record_property("other_case_id", other_case_id)
                record_property("other_study_id", other_study_id)
                assert str(value_at_path(before, CFG["case_id_path"])) == str(case_id)
                assert str(value_at_path(other_before, CFG["case_id_path"])) == str(other_case_id)
                break
            candidates.append({
                "case_id": candidate_id,
                "study_id": candidate_study_id,
                "url": candidate_url,
                "detail": candidate,
                "physicians": candidate_doctors,
            })
        else:
            pytest.fail("Worklist did not contain two cases with different study IDs")
    elif test_config.get("study_id_from_other_worklist_case"):
        candidates = []
        for candidate_id in case_ids:
            candidate_url = endpoint(
                csharp_base, CFG["case_detail_path"], case_id=candidate_id
            )
            candidate = value_at_path(get_json(
                session, candidate_url, None,
                "Get case before update", {"case_id": candidate_id},
            ), CFG["case_detail_object_path"])
            candidate_study_id = value_at_path(candidate, CFG["study_id_path"])
            candidate_doctors = candidate.get(CFG["physicians_field"])
            if candidate_study_id in (None, "") or not isinstance(candidate_doctors, list):
                continue
            if candidates and str(candidate_study_id) != str(candidates[0]["study_id"]):
                if contains_all_physicians(
                    candidate_doctors, physicians, CFG["verification_fields"]
                ):
                    candidates.append({"case_id": candidate_id, "study_id": candidate_study_id})
                    continue
                # Use a study ID from a different worklist case, then verify
                # the physician list for the case belonging to that target study.
                source_case_id = candidates[0]["case_id"]
                case_id = source_case_id
                study_id = candidates[0]["study_id"]
                detail_url = candidates[0]["url"]
                before = candidates[0]["detail"]
                doctors = candidates[0]["physicians"]
                request_study_id = candidate_study_id
                other_case_id = candidate_id
                other_study_id = candidate_study_id
                other_detail_url = candidate_url
                other_before = candidate
                assert str(value_at_path(before, CFG["case_id_path"])) == str(case_id), (
                    "Target case detail returned an unexpected case"
                )
                record_property("source_case_id", source_case_id)
                record_property("target_case_id", case_id)
                record_property("source_study_id", candidates[0]["study_id"])
                record_property("foreign_case_id", other_case_id)
                record_property("foreign_study_id", other_study_id)
                break
            candidates.append({
                "case_id": candidate_id,
                "study_id": candidate_study_id,
                "url": candidate_url,
                "detail": candidate,
                "physicians": candidate_doctors,
            })
        else:
            pytest.fail("Worklist did not contain two cases with different study IDs")
    else:
        for case_id in case_ids:
            detail_url = endpoint(csharp_base, CFG["case_detail_path"], case_id=case_id)
            before = value_at_path(get_json(
                session, detail_url, None, "Get case before update", {"case_id": case_id}
            ), CFG["case_detail_object_path"])
            assert str(value_at_path(before, CFG["case_id_path"])) == str(case_id), "Case detail returned an unexpected case"
            study_id = value_at_path(before, CFG["study_id_path"])
            if study_id in (None, ""):
                continue
            doctors = before.get(CFG["physicians_field"])
            assert isinstance(doctors, list), "Case detail must contain a requesting physician list"
            if test_config.get("requires_existing_physician"):
                if not doctors:
                    continue
                break
            if not valid_update or not contains_all_physicians(
                doctors, physicians, CFG["verification_fields"]
            ):
                break
        else:
            pytest.fail("No case with a study ID and different physician details was found")

    if test_config.get("existing_physician_updates"):
        existing = copy.deepcopy(doctors[0])
        existing.update(test_config["existing_physician_updates"])
        physicians = [existing]
    if valid_update:
        empty_list_case = test_config.get("payload_overrides", {}).get("physicianlist") == []
        assert physicians or empty_list_case, "No physician inputs were selected for this update"
        for index, physician in enumerate(physicians, start=1):
            assert all(physician.get(field) for field in required_fields), (
                f"Configure physician name, email and contact number for physician {index} in config.py"
            )

    record_property("case_id", case_id)
    record_property("study_id", study_id)
    if request_study_id is not None:
        record_property("requested_study_id", request_study_id)
    payload_inputs = {
        "physicians": physicians,
        "case_id": case_id,
        "study_id": request_study_id if request_study_id is not None else study_id,
    }
    payload = render(CFG["update_payload"], payload_inputs)
    for field in test_config.get("remove_payload_fields", []):
        payload.pop(field, None)
    payload.update(test_config.get("payload_overrides", {}))
    update_url = endpoint(csharp_base, CFG["update_path"])
    protected_states = [(case_id, study_id, detail_url,
                        copy.deepcopy(before.get(CFG["physicians_field"], [])))]
    if test_config.get("verify_other_study_unchanged") or test_config.get(
        "study_id_from_other_worklist_case"
    ):
        protected_states.append((
            other_case_id, other_study_id, other_detail_url,
            copy.deepcopy(other_before.get(CFG["physicians_field"], [])),
        ))

    def cleanup_physician_records():
        for protected_case, protected_study, protected_url, original_list in protected_states:
            restore_if_changed(
                session, update_url, protected_url, protected_study,
                protected_case, original_list, api_activity,
            )

    request.addfinalizer(cleanup_physician_records)
    auth_header = session.headers.get("Authorization")
    if test_config.get("without_auth"):
        session.headers.pop("Authorization", None)
    response = session.request(
        CFG["update_method"], update_url, json=payload,
        timeout=CONFIG["request_timeout_seconds"],
    )
    if auth_header is not None:
        session.headers["Authorization"] = auth_header
    try:
        response_body = json.dumps(
            response_summary(response.json(), "Update study physicians"),
            indent=2, ensure_ascii=False,
        )
    except ValueError:
        response_body = response.text
    report_inputs = {
        **payload,
        "selected_case_id": case_id,
        "selected_study_id": study_id,
        "requested_study_id": payload_inputs["study_id"],
    }
    api_activity({"operation": "Update study physicians", "method": CFG["update_method"],
                  "url": update_url, "http_status": response.status_code,
                  "inputs": report_inputs,
                  "response_message": response.reason, "response_body": response_body,
                  "response_fields_only": True})
    repeat_count = test_config.get("repeat_request_count", 1)
    for repeat_index in range(1, repeat_count):
        repeated_response = session.request(
            CFG["update_method"], update_url, json=payload,
            timeout=CONFIG["request_timeout_seconds"],
        )
        try:
            repeated_body = repeated_response.json()
            repeated_summary = json.dumps(
                response_summary(repeated_body, "Update study physicians"),
                indent=2, ensure_ascii=False,
            )
        except ValueError:
            repeated_body = None
            repeated_summary = repeated_response.text
        api_activity({
            "operation": "Update study physicians",
            "method": CFG["update_method"], "url": update_url,
            "http_status": repeated_response.status_code,
            "inputs": report_inputs, "response_message": repeated_response.reason,
            "response_body": repeated_summary, "response_fields_only": True,
        })
        assert repeated_response.status_code == CFG["expected_update_status"], (
            f"Repeated update returned HTTP {repeated_response.status_code}; "
            f"expected {CFG['expected_update_status']}"
        )
        repeated_error = repeated_body
        for key in CFG["expected_update_error_path"]:
            repeated_error = repeated_error.get(key) if isinstance(repeated_error, dict) else None
        assert repeated_error == CFG["expected_update_error"], (
            f"Repeated update response error value {repeated_error!r} was unexpected"
        )
        response = repeated_response
    if test_config.get("without_auth"):
        expected_status = 401
    elif test_config.get("study_id_from_other_worklist_case"):
        expected_status = 403
    else:
        # The physician API contract uses HTTP 200 with response.error for
        # validation outcomes; the missing-token contract returns HTTP 401.
        expected_status = CFG["expected_update_status"]
    try:
        update_body = response.json()
    except ValueError:
        update_body = None
    error_value = update_body
    for key in CFG["expected_update_error_path"]:
        error_value = error_value.get(key) if isinstance(error_value, dict) else None
    if expected_outcome == "success" or expected_outcome == "conditional_success":
        expected_error = CFG["expected_update_error"]
    elif expected_outcome == "validation_error":
        expected_error = 1
    else:
        expected_error = None

    if valid_update:
        assert response.status_code == expected_status, (
            f"Update returned HTTP {response.status_code}; expected {expected_status}"
        )
        assert update_body is not None, "Update response is not JSON"
        assert error_value == expected_error, (
            f"Update response error value {error_value!r}; expected {expected_error}"
        )
        if error_value == 0:
            assert update_body is not None, "Successful update response is not JSON"
            returned_doctors = value_at_path(update_body, CFG["update_response_list_path"])
            assert isinstance(returned_doctors, list), "Update response must contain a physician list"
            assert contains_all_physicians(returned_doctors, physicians, CFG["update_response_fields"]), (
                "Update response does not contain all expected physicians"
            )
            expected_primary = test_config.get("expected_primary_physician")
            if expected_primary:
                primary_doctors = [doctor for doctor in returned_doctors
                                   if doctor.get("is_primary") is True]
                assert len(primary_doctors) == 1, "Expected exactly one primary physician"
                assert primary_doctors[0].get("physician_name") == expected_primary, (
                    "The configured primary physician was not marked primary"
                )

    after = value_at_path(get_json(
        session, detail_url, None, "Verify case after update", {"case_id": case_id}
    ), CFG["case_detail_object_path"])
    assert str(value_at_path(after, CFG["case_id_path"])) == str(case_id), "Verification returned an unexpected case"
    doctors = after.get(CFG["physicians_field"])
    assert isinstance(doctors, list), "Verification response must contain a requesting physician list"
    if valid_update and error_value == 0:
        assert contains_all_physicians(doctors, physicians, CFG["verification_fields"]), (
            "Not all updated physician details were found on the selected case"
        )
        expected_primary_count = test_config.get("expected_primary_count")
        if expected_primary_count is not None:
            primary_count = sum(doctor.get("is_primary") is True for doctor in doctors)
            if primary_count != expected_primary_count:
                original_doctors = before.get(CFG["physicians_field"], [])
                restore_original_physicians(
                    session, update_url, detail_url, study_id, case_id,
                    original_doctors, api_activity,
                )
                pytest.fail(
                    f"Expected {expected_primary_count} primary physician(s), "
                    f"got {primary_count}; original list restored"
                )
        if test_config.get("expected_list_behavior") in {
            "replace", "replace_with_single_updated_entry"
        }:
            fields = CFG["update_response_fields"]
            saved_signature = [tuple(doctor.get(field) for field in fields)
                               for doctor in doctors if isinstance(doctor, dict)]
            expected_signature = [tuple(doctor.get(field) for field in fields)
                                  for doctor in physicians]
            assert saved_signature == expected_signature, (
                "Saved physician list does not match the configured replacement list"
            )
        duplicate_count = test_config.get("expected_duplicate_occurrences")
        if duplicate_count is not None:
            for physician in physicians:
                occurrences = sum(
                    all(doctor.get(field) == physician.get(field)
                        for field in CFG["update_response_fields"])
                    for doctor in doctors if isinstance(doctor, dict)
                )
                assert occurrences == duplicate_count, (
                    f"Expected {duplicate_count} saved occurrence(s) for a physician, got {occurrences}"
                )
    elif test_config.get("verify_unchanged"):
        original_doctors = before.get(CFG["physicians_field"], [])
        if physician_signature(doctors) != physician_signature(original_doctors):
            restore_original_physicians(
                session, update_url, detail_url, study_id, case_id,
                original_doctors, api_activity,
            )
            pytest.fail("Validation request unexpectedly changed physician details; original list restored")

    if test_config.get("study_id_from_other_worklist_case"):
        other_after = value_at_path(get_json(
            session, other_detail_url, api_activity, "Verify other study after update",
            {"case_id": other_case_id},
        ), CFG["case_detail_object_path"])
        other_doctors = other_after.get(CFG["physicians_field"], [])
        original_other_doctors = other_before.get(CFG["physicians_field"], [])
        assert physician_signature(other_doctors) == physician_signature(original_other_doctors), (
            "Cross-study authorization request changed the foreign study's physician list"
        )

    if test_config.get("verify_other_study_unchanged"):
        other_after = value_at_path(get_json(
            session, other_detail_url, api_activity, "Verify other study after update",
            {"case_id": other_case_id},
        ), CFG["case_detail_object_path"])
        other_doctors = other_after.get(CFG["physicians_field"], [])
        original_other_doctors = other_before.get(CFG["physicians_field"], [])
        if physician_signature(other_doctors) != physician_signature(original_other_doctors):
            restore_original_physicians(
                session, update_url, other_detail_url, other_study_id, other_case_id,
                original_other_doctors, api_activity,
            )
            pytest.fail("Updating one study changed another study; the other list was restored")

    if not valid_update:
        assert response.status_code == expected_status, (
            f"Update returned HTTP {response.status_code}; expected {expected_status}"
        )
        if expected_outcome == "validation_error":
            assert update_body is not None, "Validation response is not JSON"
            assert error_value == expected_error, (
                f"Update response error value {error_value!r}; expected {expected_error}"
            )
