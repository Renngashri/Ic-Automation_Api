"""HL7 / ORM request payload, response validation, and pytest entrypoint."""
import json
import logging
import time
import uuid
from datetime import datetime

from case_create import (
    ORM_MATCHED_STATE_URL,
    HL7_REQUEST_URL, HL7_IMAGE_CENTER_ID, HL7_CONTENT_TYPE, HL7_METHOD,
    REQUIRE_HL7_SUCCESS, token, api_request, extract_http_details,
    build_orm_order_physician_fields, build_hl7_referring_doctor_xcn,
    _find_key_value_recursive, run_case_workflow, assert_workflow_results,
    assert_case_fields, value_at_path,
    hl7_config, auth_headers_json, assert_validation_api_body,
)





def get_orm_matched_state():
    value = hl7_config.get("orm_matched_state", 0)
    assert not isinstance(value, bool) and str(value) in ("0", "1"), "hl7.orm_matched_state must be 0 or 1"
    return int(value)


def apply_orm_matched_state(response_capture=None):
    """Set the configured center preference once, before any ORM/case work."""
    state = get_orm_matched_state()
    payload = {
        "img_center_id": str(HL7_IMAGE_CENTER_ID),
        "orm_matched_state": state,
        "orm_delay_time": "",
    }
    if response_capture is not None:
        response_capture["request_payload"] = payload.copy()
    response = api_request("POST", ORM_MATCHED_STATE_URL, headers=auth_headers_json(), json_payload=payload)
    body = response.json()
    if response_capture is not None:
        response_capture.update(status_code=response.status_code, response=body)
    assert_validation_api_body(body)
    logging.info("ORM matched-state preference applied: img_center_id=%s orm_matched_state=%s", HL7_IMAGE_CENTER_ID, state)
    return state


def assert_orm_dashboard_status(actual_status, matched_state):
    """Assert the dashboard from the selected routing primary's status."""
    assert not isinstance(matched_state, bool) and str(matched_state) in ("0", "1"), "Invalid applied ORM matched state"
    expected_key, expected_name = ("unassigned", "Unassigned") if int(matched_state) == 1 else ("readytoassign", "Ready to Assign")
    actual_key = "".join(character.lower() for character in str(actual_status or "") if character.isalnum())
    assert actual_key == expected_key, "ORM dashboard mismatch: orm_matched_state={} expected={} actual_status={!r}".format(
        matched_state, expected_name, actual_status)
    return expected_name

def is_hl7_success_response(response_data):
    """HTTP success plus positive application-level acknowledgement."""
    if not isinstance(response_data, dict):
        return False
    status = response_data.get("_http_status_code")
    if status is not None and not (200 <= int(status) < 300):
        return False
    # An accepted/queued ORM order may have success: true without a message
    # containing the word "success". A queued order is an API acceptance,
    # not evidence that all downstream processing is complete.
    explicit_success = _find_key_value_recursive(response_data, "success")
    if explicit_success is not None and str(explicit_success).strip().lower() in ("true", "1"):
        return True
    error_value = _find_key_value_recursive(response_data, "error")
    if error_value is not None:
        return str(error_value).strip().lower() in ("0", "false")
    for source in (response_data.get("content"), response_data.get("response"), response_data):
        if isinstance(source, dict):
            status_text = str(source.get("status", "")).strip().lower()
            if status_text in ("failed", "failure", "error"):
                return False
            if status_text in ("success", "successful"):
                return True
            msg = str(source.get("message", "")).strip().lower()
            if "success" in msg or "successfully received" in msg:
                return True
    return False


def assert_hl7_order_updated(hl7_response):
    if not REQUIRE_HL7_SUCCESS:
        logging.warning("HL7 success validation is disabled by config.")
        return True

    if not is_hl7_success_response(hl7_response):
        raise AssertionError(
            "HL7/order update failed or success was not confirmed. "
            "HL7 response: {}".format(hl7_response)
        )

    logging.info("HL7/order update success confirmed.")
    return True


def send_hl7_request(row, studies, order_timing=None, response_capture=None):
    if not HL7_REQUEST_URL:
        raise AssertionError(
            "HL7_V1_REQUEST_URL could not be built. Check ANALYTICS_DOMAIN in .env."
        )

    primary_study = next((study for study in studies if study["is_primary"]), None)

    assert primary_study, "Primary study not found while preparing HL7 request."

    orm_physician = build_orm_order_physician_fields(row.get("hl7_order_condition", ""))
    orm_referring_doctor_xcn = build_hl7_referring_doctor_xcn(orm_physician["name"])

    # DocPanel HL7/order APIs expect PascalCase fields.
    # The endpoint URL is selected from CASE_CREATION_VERSION:
    # V1 -> HL7_V1_REQUEST_URL
    # V2 -> HL7_V2_REQUEST_URL
    payload = {
    "PatientMrn": row["patient_mrn"],
    "PatientGivenName": row["patient_name"],
    "PatientFamilyName": row["patient_name"],
    "PatientMiddleName": "",
    "PatientInitial": " ",
    "PatientNamePrefix": "",
    "DateOfBirth": "20000210",
    "Gender": primary_study.get("patient_sex", ""),
    "PhoneNumber": "87877878734",

    "AttendingDoctorID": "",
    "AttendingDoctorFamilyName": "",
    "AttendingDoctorGivenName": "",

    "ReferringDoctorID": "",
    "ReferringDoctorFamilyName": orm_physician["family_name"],
    "ReferringDoctorGivenName": orm_physician["name"],
    "ReferringDoctorPhoneNumber": orm_physician["phone"],
    "ReferringDoctorEmail": orm_physician["email"],

    "ConsultingDoctorID": "",
    "ConsultingDoctorFamilyName": "",
    "ConsultingDoctorGivenName": "",

    "OrderControl": "NW",
    "AccessionNumber": row["patient_accession"],
    "StudyDateTime": primary_study["study_date"],
    "PerformedState": "AL",
    "Modality": primary_study["modality"],

    "ReasonForStudy": "G35 - Multiple sclerosis<br />G35.D - Multiple sclerosis, unspecified&.",
    "BodyHeight": "5.0",
    "ReportStatus": "U",
    "BodyWeight": "60",
    "RequestProcedure": "PET CT",
    "DiagnosisDescription": "",

    "InsurancePlanId": "100",
    "InsurancePlanType": "test",
    "PolicyNumber": "",

    "ClinicalDetails": "Dose Length Product (mGycm): 919.38; Order History: worsening low back, concern for spondylolysis; <OBR.13.1><OBR.13.1.1>Previous Exam: JXR - MR L spine 2/26/2025  </OBR.13.1.1><OBR.13.1.2> OAH</OBR.13.1.2></OBR.13.1>; Number of Series: 11; Dose Reduction Technique: Automated exposure control",

    "Notes": "evaluation was initiated on 07-02-2026 following the onset of symptoms on 05-02-2026. The patient was referred from the Neurology department after emergency assessment and was admitted for further evaluation. This imaging study is being conducted as part of an urgent diagnostic workup with same-day reporting requested to guide further management.",

    "ImageCenterName": "KKDI Test IC",
    "Location": "",
    "ImageCenterId": HL7_IMAGE_CENTER_ID,
    "RequestReason": "",
    "RequestProcedureCode": "7007",
    "Priors": "",

    "ORMMessage": "MSH|^~    &|HS|TestingUAT|DocPanel||20240717085505||ORM^O01|2844607|P|2.3  rPID||1476481|1476481||CLARK^DAVID^RAY||20140730|M||||||||||423531364  rPV1|1||RAD^^|||||758706^CATTIER^CARINE^MARIE||||||||||||||||||||||||||||||||||||20240717070909  rORC|NW|3153880358|DX-42305535||CM|||||||758706^CATTIER^CARINE^MARIE||(206)987-3463  rOBR||DX-42305535|3153880358|IMG1349^X-RAY KNEE 1-2 VIEWS BILATERAL|||20240717085453|20240717085453|||||Perform routine exam. Any radiologist can read this as a clinical exam.|||758706^CATTIER^CARINE^MARIE|(206)987-3463|||||20240717083900|||||^^^20240717083859^20240717085453^ROUTINE||||Research Study � EPIK-L1. Medication monitoring in patient with lymphatic malformation. Assess bone development. Any radiologist can read as a clinical exam.^Research Study � EPIK-L1. Medication monitoring in patient with lymphatic malformation. Assess bone development.Tested for Accession no : AN_161220241234.  rOBX|1|CE|1||Exam Date Only^07/17/2024  rOBX|2|CE|1||Exam Time Only^08:54  rOBX|3|TX|Exam Date Only^^||07/17/2024||||||S|||20240717085514  rOBX|4|TX|Exam Time Only^^||08:54||||||S|||20240717085514  r",

    "WorkerComp": "",

    "CustomFields": {
        "CONTRAST_DOSAGE": "100ml",
        "RADIATION_DOSAGE": "1.2",
        "EQUIPMENT_USED": "1.5",
        "MRI_FIELD_STRENGTH": "1.8",
        "NuanceCustomFields": {
            "Referring-Physician-contact": orm_physician["contact"],
            "DocPanel-Contact": "+18562427343, support@docpanel.com",
            "Critical-Finding-contact": "John Doe ONE, +13765165693, johndoe@mailinator.com"
        }
    },

    # Extra study matching/debugging keys
    "PatientAccession": row["patient_accession"],
    "StudyInstanceUID": primary_study["study_instance_uid"],
    "StudyInstanceUid": primary_study["study_instance_uid"],
    "StudyDate": primary_study["study_date"]
}

    # Build a matching HL7 message from THIS input row, instead of reusing
    # the source script's static MRN/accession/name from a different patient.
    hl7_ts = datetime.now().strftime("%Y%m%d%H%M%S")
    message_control_id = uuid.uuid4().hex[:20]
    referring_xcn = orm_referring_doctor_xcn
    def hl7_safe(value):
        return str(value or "").replace("|", " ").replace("\r", " ").replace("\n", " ")
    payload["ORMMessage"] = "\r".join([
        "MSH|^~\\&|DocPanelTest|UAT|DocPanel|UAT|{}||ORM^O01|{}|P|2.3".format(hl7_ts, message_control_id),
        "PID|||{}||{}^{}||20000210|{}".format(
            hl7_safe(row["patient_mrn"]), hl7_safe(row["patient_name"]),
            hl7_safe(row["patient_name"]), hl7_safe(primary_study.get("patient_sex", ""))),
        "PV1|1||RAD|||||{}".format(hl7_safe(referring_xcn)),
        "ORC|NW|{}|{}|||||||||{}".format(
            hl7_safe(row["patient_accession"]), hl7_safe(row["patient_accession"]), hl7_safe(referring_xcn)),
        "OBR|1|{}|{}|7007^PET CT|||{}||||||||{}|{}".format(
            hl7_safe(row["patient_accession"]), hl7_safe(row["patient_accession"]),
            hl7_ts, hl7_safe(referring_xcn), hl7_safe(orm_physician["phone"])),
    ]) + "\r"

    logging.info("Anonymized condition from sheet: {} | normalized: {}".format(
        row.get("anonymized_condition", ""),
        row.get("anonymized_condition_normalized", "")
    ))
    logging.info("HL7 order condition from sheet: {} | normalized: {}".format(
        row.get("hl7_order_condition", ""),
        row.get("hl7_order_condition_normalized", "")
    ))
    logging.info("HL7 request URL: {}".format(HL7_REQUEST_URL))
    logging.info("HL7 request payload:")
    logging.info(json.dumps(payload, indent=2))

    headers = {
        "Authorization": "Bearer {}".format(token),
        "Content-Type": HL7_CONTENT_TYPE,
        "Accept": "application/json",
    }

    if response_capture is not None:
        response_capture["request_payload"] = json.loads(json.dumps(payload))

    # Measure the ORM HTTP call only (not DICOM, upload, or case creation).
    # Record timings even when the API times out or returns an HTTP error.
    request_start = datetime.now().astimezone()
    request_start_perf = time.perf_counter()
    if order_timing is not None:
        order_timing["start"] = request_start.isoformat(timespec="milliseconds")
    try:
        try:
            if "application/json" in HL7_CONTENT_TYPE.lower():
                response = api_request(
                    HL7_METHOD,
                    HL7_REQUEST_URL,
                    headers=headers,
                    json_payload=payload,
                )
            else:
                response = api_request(
                    HL7_METHOD,
                    HL7_REQUEST_URL,
                    headers=headers,
                    data=json.dumps(payload),
                )
        except Exception as error:
            if response_capture is not None:
                http_status, error_body = extract_http_details(error)
                response_capture["status_code"] = http_status
                response_capture["response"] = error_body
            raise
    finally:
        api_duration = round(time.perf_counter() - request_start_perf, 3)
        request_end = datetime.now().astimezone()
        if order_timing is not None:
            order_timing["end"] = request_end.isoformat(timespec="milliseconds")
            order_timing["seconds"] = api_duration
        logging.info("ORM API timing: start=%s end=%s duration=%ss",
                     request_start.isoformat(timespec="milliseconds"),
                     request_end.isoformat(timespec="milliseconds"), api_duration)

    try:
        result = response.json()
    except ValueError:
        result = {"response_text": response.text}
    if not isinstance(result, dict):
        result = {"raw_response": result}
    if response_capture is not None:
        response_capture["status_code"] = response.status_code
        response_capture["response"] = result.copy()
    result["_http_status_code"] = response.status_code
    # Response.elapsed includes time until response headers were received.
    result["_api_elapsed_seconds"] = round(response.elapsed.total_seconds(), 3)
    return result


def get_hl7_response_message(hl7_response):
    """
    Extract the correct message from the V1 Order / HL7 API response.

    For both Before and After order responses, Excel column
    'Order Received Message' must use:

        content.message

    Examples:

    Before response:
      {
        "content": {"message": "Successfully received the ORM message."},
        "response": {"error": 0, "sys_msg": "", "message": "Success"}
      }

      Excel Order Received Message:
        Successfully received the ORM message.

    After response:
      {
        "content": {"message": "update a case status success"},
        "response": {"error": 0, "sys_msg": "", "message": "Successfully received the ORM message."}
      }

      Excel Order Received Message:
        update a case status success
    """

    if not hl7_response:
        return ""

    def try_parse_json_string(value):
        if isinstance(value, str):
            text_value = value.strip()
            if text_value:
                try:
                    return json.loads(text_value)
                except Exception:
                    return value
        return value

    def get_content_message(value):
        """
        First priority:
        Always get content.message from the V1 order API response.
        """
        value = try_parse_json_string(value)

        if isinstance(value, dict):
            content_obj = value.get("content")

            if isinstance(content_obj, dict):
                message = content_obj.get("message") or content_obj.get("Message")
                if message not in [None, ""]:
                    return str(message)

            # response_text may contain the actual JSON body.
            response_text = value.get("response_text")
            if response_text:
                parsed_response_text = try_parse_json_string(response_text)
                found = get_content_message(parsed_response_text)
                if found:
                    return found

            # Search nested dict/list for content.message.
            for nested_value in value.values():
                found = get_content_message(nested_value)
                if found:
                    return found

        elif isinstance(value, list):
            for item in value:
                found = get_content_message(item)
                if found:
                    return found

        return ""

    def get_fallback_message(value):
        """
        Fallback only:
        Use response.message or any message only if content.message is not available.
        """
        value = try_parse_json_string(value)

        if isinstance(value, dict):
            response_obj = value.get("response")
            if isinstance(response_obj, dict):
                for key in ["message", "Message", "sys_msg", "sysMsg", "errorMessage", "ErrorMessage"]:
                    msg = response_obj.get(key)
                    if msg not in [None, ""]:
                        return str(msg)

            for key in ["message", "Message", "sys_msg", "sysMsg", "errorMessage", "ErrorMessage"]:
                if key in value:
                    msg = value.get(key)
                    if msg not in [None, ""]:
                        return str(msg)

            response_text = value.get("response_text")
            if response_text:
                parsed_response_text = try_parse_json_string(response_text)
                found = get_fallback_message(parsed_response_text)
                if found:
                    return found

            for nested_value in value.values():
                found = get_fallback_message(nested_value)
                if found:
                    return found

        elif isinstance(value, list):
            for item in value:
                found = get_fallback_message(item)
                if found:
                    return found

        return ""

    content_message = get_content_message(hl7_response)
    if content_message:
        return content_message

    fallback_message = get_fallback_message(hl7_response)
    if fallback_message:
        return fallback_message

    if isinstance(hl7_response, dict):
        status_code = hl7_response.get("status_code")
        if status_code:
            return "Order API response status: {}".format(status_code)

    return ""



def validate_orm_case_details(record, sent_payload):
    """Verify persisted case fields against this row's actual outgoing ORM payload."""
    assert isinstance(sent_payload, dict), "Sent ORM payload was not captured"
    expected = {
        "requested_procedure": sent_payload["RequestProcedure"],
        "reason_for_study": sent_payload["ReasonForStudy"],
        "clinical_notes": sent_payload["Notes"],
        "insurance": [{"PlanId": sent_payload["InsurancePlanId"], "PlanName": sent_payload["InsurancePlanType"]}],
        "custom_fields.CONTRAST_DOSAGE": sent_payload["CustomFields"]["CONTRAST_DOSAGE"],
        "custom_fields.RADIATION_DOSAGE": sent_payload["CustomFields"]["RADIATION_DOSAGE"],
        "custom_fields.EQUIPMENT_USED": sent_payload["CustomFields"]["EQUIPMENT_USED"],
        "requesting_physician": sent_payload["ReferringDoctorGivenName"],
        "requested_procedure_code": sent_payload["RequestProcedureCode"],
        "state": sent_payload["PerformedState"],
        "patient_contactno": sent_payload["PhoneNumber"],
    }
    if str(sent_payload.get("PolicyNumber") or "").strip():
        expected["insurance"][0]["PolicyNumber"] = sent_payload["PolicyNumber"]
    paths = {
        "requested_procedure": "study.requested_procedure",
        "reason_for_study": "clinical_context.clinical_data.reason_for_study",
        "clinical_notes": "clinical_context.clinical_notes",
        "insurance": "clinical_context.insurance",
        "custom_fields.CONTRAST_DOSAGE": "clinical_context.custom_fields.CONTRAST_DOSAGE",
        "custom_fields.RADIATION_DOSAGE": "clinical_context.custom_fields.RADIATION_DOSAGE",
        "custom_fields.EQUIPMENT_USED": "clinical_context.custom_fields.EQUIPMENT_USED",
        "requesting_physician": "requesting_physician",
        "requested_procedure_code": "study.requested_procedure_code",
        "state": "facility.state",
        "patient_contactno": "patient.patient_contactno",
    } if isinstance(record.get("case"), dict) else {}
    errors = []
    insurance_expected = expected.pop("insurance")
    try:
        insurance = value_at_path(record, paths.get("insurance", "insurance"))
        if isinstance(insurance, str):
            insurance = json.loads(insurance)
        assert isinstance(insurance, list), "insurance must be a list"
        for plan in insurance_expected:
            matching_plans = []
            for actual_plan in insurance:
                if not isinstance(actual_plan, dict):
                    continue
                actual_plan = actual_plan.copy()
                if plan.get("PolicyNumber", "not_checked") is None and actual_plan.get("PolicyNumber") == "":
                    actual_plan["PolicyNumber"] = None
                try:
                    assert_case_fields(actual_plan, plan)
                    matching_plans.append(actual_plan)
                except AssertionError:
                    pass
            assert matching_plans, "insurance mismatch: expected={!r}, actual={!r}".format(plan, insurance)
    except (AssertionError, ValueError) as error:
        errors.append("insurance: {}".format(error))
    if isinstance(record.get("case"), dict):
        expected.pop("requesting_physician")
        try:
            physicians = value_at_path(record, paths["requesting_physician"])
            assert isinstance(physicians, list), "requesting_physician must be a list"
            wanted = {
                "physician_name": " ".join(str(sent_payload.get(key) or "").strip()
                                            for key in ("ReferringDoctorFamilyName", "ReferringDoctorGivenName")
                                            if str(sent_payload.get(key) or "").strip()),
            }
            matching = []
            for physician in physicians:
                if isinstance(physician, dict):
                    try:
                        assert_case_fields(physician, wanted)
                        matching.append(physician)
                    except AssertionError:
                        pass
            assert matching or (not physicians and not any(wanted.values())), "requesting_physician mismatch: expected={!r}, actual={!r}".format(wanted, physicians)
        except AssertionError as error:
            errors.append(str(error))
    try:
        assert_case_fields(record, expected, paths)
    except AssertionError as error:
        errors.append(str(error))
    assert not errors, " | ".join(errors)
    return "Successfully updated"

def run_orm_workflow():
    """Create or reuse cases and run ORM/ORU checks enabled by each CSV row."""
    return run_case_workflow("orm")


def run_orm_workflow_entrypoint():
    assert_workflow_results(*run_orm_workflow())


if __name__ == "__main__":
    run_orm_workflow_entrypoint()


# Offline pytest checks originally in test_orm_dashboard.py.

"""Offline settings and routing-dashboard assertions; no center settings are changed."""
import pytest
import requests

import case_create as case
import orm_workflow as orm


@pytest.fixture(autouse=True)
def prevent_network(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError("Unexpected live request")
    monkeypatch.setattr(requests.sessions.Session, "request", reject)


class JsonResponse:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


@pytest.mark.parametrize("state", [0, 1])
def test_apply_setting_posts_configured_value(state, monkeypatch):
    monkeypatch.setattr(orm, "hl7_config", {"orm_matched_state": state})
    monkeypatch.setattr(orm, "HL7_IMAGE_CENTER_ID", "4110")
    calls = []
    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return JsonResponse({"response": {"error": 0, "message": "Success"}})
    monkeypatch.setattr(orm, "api_request", request)
    capture = {}
    assert orm.apply_orm_matched_state(capture) == state
    assert calls[0][0:2] == ("POST", orm.ORM_MATCHED_STATE_URL)
    assert calls[0][2]["json_payload"] == {"img_center_id": "4110", "orm_matched_state": state, "orm_delay_time": ""}
    assert capture["status_code"] == 200


@pytest.mark.parametrize("value", [2, -1, "", None, True, "unassigned"])
def test_invalid_setting_is_rejected_before_request(value, monkeypatch):
    monkeypatch.setattr(orm, "hl7_config", {"orm_matched_state": value})
    with pytest.raises(AssertionError, match="must be 0 or 1"):
        orm.apply_orm_matched_state()


def test_failed_settings_response_stops_before_orders(monkeypatch):
    monkeypatch.setattr(orm, "hl7_config", {"orm_matched_state": 1})
    monkeypatch.setattr(orm, "api_request", lambda *a, **kw: JsonResponse({"response": {"error": 1, "message": "Denied"}}))
    with pytest.raises(AssertionError, match="Denied"):
        orm.apply_orm_matched_state()


@pytest.mark.parametrize("state,status,expected", [(1, "unassigned", "Unassigned"), (1, "Unassigned", "Unassigned"), (0, "readytoassign", "Ready to Assign"), (0, "ready_to_assign", "Ready to Assign"), (0, "Ready to Assign", "Ready to Assign")])
def test_dashboard_status_matches_setting(state, status, expected):
    assert orm.assert_orm_dashboard_status(status, state) == expected


@pytest.mark.parametrize("state,status", [(0, "unassigned"), (1, "readytoassign"), (1, None), (0, ""), (0, "assigned")])
def test_wrong_or_missing_dashboard_fails(state, status):
    with pytest.raises(AssertionError, match="ORM dashboard mismatch"):
        orm.assert_orm_dashboard_status(status, state)


@pytest.mark.parametrize("state,final_status", [(0, "readytoassign"), (1, "unassigned")])
def test_dashboard_convergence_is_polled_with_field_validation(state, final_status, monkeypatch):
    monkeypatch.setattr(case, "VALIDATION_SETTINGS", {"MAX_ATTEMPTS": 2, "WAIT_SECONDS": 0, "TIMEOUT_SECONDS": 10})
    reads = []
    def routing(row, created_id, number, capture):
        reads.append(number)
        capture["routing_status"] = "processing" if len(reads) == 1 else final_status
        return "123"
    monkeypatch.setattr(case, "fetch_routed_case_id", routing)
    monkeypatch.setattr(case, "fetch_case_detail_record", lambda *a: {})
    monkeypatch.setattr(orm, "validate_orm_case_details", lambda *a: "Successfully updated")
    capture = {}
    case.verify_case_updates({"hl7_order": "After", "oru_order": "No ORU"}, 123, 456, {"orm_matched_state": state}, {}, capture)
    assert capture["status"] == "Successfully updated"
    assert capture["dashboard_validation"] == "PASS"
    assert capture["routing_status"] == final_status
    assert capture["attempts"] == 2


def test_dashboard_failure_prevents_pass_even_when_fields_match(monkeypatch):
    monkeypatch.setattr(case, "VALIDATION_SETTINGS", {"MAX_ATTEMPTS": 1, "WAIT_SECONDS": 0, "TIMEOUT_SECONDS": 10})
    def routing(row, created_id, number, capture):
        capture["routing_status"] = "readytoassign"
        return "123"
    monkeypatch.setattr(case, "fetch_routed_case_id", routing)
    monkeypatch.setattr(case, "fetch_case_detail_record", lambda *a: {})
    monkeypatch.setattr(orm, "validate_orm_case_details", lambda *a: "Successfully updated")
    capture = {}
    with pytest.raises(AssertionError, match="expected=Unassigned"):
        case.verify_case_updates({"hl7_order": "After", "oru_order": "No ORU"}, 123, 456, {"orm_matched_state": 1}, {}, capture)
    assert capture["status"] == "FAIL"
    assert capture["ORM"] == "Successfully updated"
    assert "mismatch" in capture["dashboard_validation"]


def test_existing_posted_case_skips_dashboard_assertion_and_wait(monkeypatch):
    monkeypatch.setattr(case, 'VALIDATION_SETTINGS', {'MAX_ATTEMPTS': 60, 'WAIT_SECONDS': 5, 'TIMEOUT_SECONDS': 300})
    def routing(row, created_id, number, capture):
        capture['routing_status'] = 'posted'
        return '123'
    monkeypatch.setattr(case, 'fetch_routed_case_id', routing)
    monkeypatch.setattr(case, 'fetch_case_detail_record', lambda *a: {})
    monkeypatch.setattr(orm, 'validate_orm_case_details', lambda *a: 'Successfully updated')
    def forbidden(*args):
        pytest.fail('Existing case must not assert matched-state dashboard or wait for it')
    monkeypatch.setattr(orm, 'assert_orm_dashboard_status', forbidden)
    monkeypatch.setattr(case.time, 'sleep', forbidden)
    capture = {}
    case.verify_case_updates({'hl7_order': 'Existing', 'oru_order': 'No ORU'}, 123, 456,
                             {'orm_matched_state': 1}, {}, capture)
    assert capture['status'] == 'Successfully updated'
    assert capture['dashboard_validation'] == 'Skipped (Existing case)'
    assert capture['routing_status'] == 'posted'
    assert capture['attempts'] == 1
