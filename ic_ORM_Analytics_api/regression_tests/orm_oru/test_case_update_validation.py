"""Validation contracts use mocked API responses; never contact UAT."""
import copy
import json

import pytest
import requests

import case_create as case
import orm_workflow as orm
import oru_workflow as oru


@pytest.fixture(autouse=True)
def block_live_requests(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError("Unexpected live request")
    monkeypatch.setattr(requests.sessions.Session, "request", reject)


@pytest.fixture
def sent_order():
    return {
        "RequestProcedure": "PET CT", "ReasonForStudy": "Reason<br />study",
        "Notes": "Clinical note", "ClinicalDetails": "Different details",
        "InsurancePlanId": "100", "InsurancePlanType": "test",
        "CustomFields": {"CONTRAST_DOSAGE": "100ml", "RADIATION_DOSAGE": "1.2", "EQUIPMENT_USED": "1.5"},
        "ReferringDoctorGivenName": "Doctor Test", "RequestProcedureCode": "7007",
        "PerformedState": "AL", "PhoneNumber": "87877878734",
    }


@pytest.fixture
def detail_record():
    return {
        "case_id": 20263293, "requested_procedure": "PET CT", "reason_for_study": "Reason<br />study",
        "clinical_notes": "Clinical note", "insurance": [{"PlanId": 100, "PlanName": "test"}],
        "custom_fields": json.dumps({"CONTRAST_DOSAGE": "100ml", "RADIATION_DOSAGE": "1.2", "EQUIPMENT_USED": "1.5"}),
        "requesting_physician": "Doctor Test", "requested_procedure_code": "7007", "state": "AL",
        "patient_contactno": "87877878734", "other_attachments": [{"display_name": "SAMPLE"}],
    }


@pytest.fixture
def validation_settings(monkeypatch):
    settings = copy.deepcopy(case.VALIDATION_SETTINGS)
    settings.update(MAX_ATTEMPTS=2, WAIT_SECONDS=0)
    monkeypatch.setattr(case, "VALIDATION_SETTINGS", settings)
    return settings


def test_all_orm_fields_and_json_custom_fields_match(sent_order, detail_record, validation_settings):
    assert orm.validate_orm_case_details(detail_record, sent_order) == "Successfully updated"
    detail_record["insurance"] = json.dumps(detail_record["insurance"])
    assert orm.validate_orm_case_details(detail_record, sent_order) == "Successfully updated"


@pytest.mark.parametrize("field", ["requested_procedure", "reason_for_study", "clinical_notes", "insurance", "custom_fields", "requesting_physician", "requested_procedure_code", "state", "patient_contactno"])
@pytest.mark.parametrize("mode", ["missing", "mismatch"])
def test_orm_missing_or_wrong_fields_fail(field, mode, sent_order, detail_record, validation_settings):
    if mode == "missing":
        del detail_record[field]
    else:
        detail_record[field] = "WRONG"
    with pytest.raises(AssertionError, match=field):
        orm.validate_orm_case_details(detail_record, sent_order)


@pytest.mark.parametrize("key", ["CONTRAST_DOSAGE", "RADIATION_DOSAGE", "EQUIPMENT_USED"])
def test_each_custom_field_is_checked(key, sent_order, detail_record, validation_settings):
    custom = json.loads(detail_record["custom_fields"])
    custom[key] = "WRONG"
    detail_record["custom_fields"] = custom
    with pytest.raises(AssertionError, match=key):
        orm.validate_orm_case_details(detail_record, sent_order)


def test_clinical_notes_compare_sent_notes_only(sent_order, detail_record, validation_settings):
    assert sent_order["ClinicalDetails"] != sent_order["Notes"]
    assert orm.validate_orm_case_details(detail_record, sent_order) == "Successfully updated"
    detail_record["clinical_notes"] = sent_order["ClinicalDetails"]
    with pytest.raises(AssertionError, match="clinical_notes"):
        orm.validate_orm_case_details(detail_record, sent_order)


def test_oru_display_name_is_scoped_to_attachments(detail_record, validation_settings):
    payload = {"Reports": [{"FileDescription": "SAMPLE"}]}
    assert oru.validate_oru_case_details(detail_record, payload) == "Successfully updated"
    detail_record["unrelated"] = {"display_name": "SAMPLE"}
    detail_record["other_attachments"] = [{"display_name": "OTHER"}]
    with pytest.raises(AssertionError, match="display_name mismatch"):
        oru.validate_oru_case_details(detail_record, payload)


def test_oru_every_report_needs_matching_attachment(detail_record, validation_settings):
    with pytest.raises(AssertionError, match="ORU attachment pending"):
        oru.validate_oru_case_details(detail_record, {"Reports": [{"FileDescription": "SAMPLE"}, {"FileDescription": "SECOND"}]})


class JsonResponse:
    def __init__(self, body):
        self.body = body

    def json(self):
        return copy.deepcopy(self.body)


@pytest.fixture
def row():
    return {"patient_mrn": "PID_TEST", "patient_accession": "ACN_TEST", "hl7_order": "After", "oru_order": "After"}


@pytest.fixture
def routing_body():
    return {"content": [{"primary": {"case_id": 20263293, "case_number": 2072260, "patent_id": "PID_TEST", "assession_number": "ACN_TEST"}, "priors": [{"case_id": 999}]}], "response": {"error": 0}}


def test_routing_id_used_in_get_and_validation_retries_reads_only(monkeypatch, validation_settings, row, routing_body, detail_record, sent_order):
    calls = []
    stale = copy.deepcopy(detail_record)
    stale["requested_procedure"] = "not updated yet"
    replies = [routing_body, {"content": [stale]}, routing_body, {"content": [detail_record]}]

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return JsonResponse(replies.pop(0))

    monkeypatch.setattr(case, "api_request", request)
    capture = {}
    case.verify_case_updates(row, 123, 2072260, {"request_payload": sent_order}, {"request_payload": {"Reports": [{"FileDescription": "SAMPLE"}]}}, capture)
    assert capture["status"] == "Successfully updated"
    assert capture["attempts"] == 2
    assert capture["case_id"] == "20263293"
    assert [call[0] for call in calls] == ["POST", "GET", "POST", "GET"]
    assert calls[0][2]["json_payload"] == {"search_by": "mrn", "search_value": "PID_TEST"}
    assert "/case/20263293?" in calls[1][1]
    assert "user_id=4110&viewer_local_accelerator=undefined&prior=true" in calls[1][1]
    assert "error" not in capture


def test_persistent_mismatch_fails_with_expected_actual(monkeypatch, validation_settings, row, routing_body, detail_record, sent_order):
    detail_record["state"] = "TX"
    monkeypatch.setattr(case, "api_request", lambda method, *a, **kw: JsonResponse(routing_body if method == "POST" else {"content": [detail_record]}))
    capture = {}
    with pytest.raises(AssertionError, match="state: expected='AL', actual='TX'"):
        case.verify_case_updates(row, 123, 2072260, {"request_payload": sent_order}, {"request_payload": {"Reports": [{"FileDescription": "SAMPLE"}]}}, capture)
    assert capture["status"] == "FAIL"
    assert capture["attempts"] == 2


@pytest.mark.parametrize("mode", ["wrong_case", "prior_only", "business_error", "ambiguous"])
def test_routing_wrong_or_failed_case_rejected(monkeypatch, validation_settings, row, routing_body, mode):
    primary = routing_body["content"][0]["primary"]
    if mode == "wrong_case":
        primary["case_number"] = 999
    elif mode == "prior_only":
        del routing_body["content"][0]["primary"]
    elif mode == "business_error":
        routing_body["response"]["error"] = 1
    else:
        routing_body["content"].append(copy.deepcopy(routing_body["content"][0]))
    monkeypatch.setattr(case, "api_request", lambda *a, **kw: JsonResponse(routing_body))
    with pytest.raises(AssertionError):
        case.fetch_routed_case_id(row, 123, 2072260, {})


def test_get_wrong_case_rejected(monkeypatch, validation_settings):
    monkeypatch.setattr(case, "api_request", lambda *a, **kw: JsonResponse({"content": [{"case_id": 999}]}))
    with pytest.raises(AssertionError, match="does not contain routed case ID"):
        case.fetch_case_detail_record(20263293, {})


@pytest.mark.parametrize("disabled", ["ORM", "ORU", "both"])
def test_disabled_integrations_are_not_validated(monkeypatch, validation_settings, row, disabled):
    row["hl7_order"] = "No ORM" if disabled in ("ORM", "both") else "After"
    row["oru_order"] = "No ORU" if disabled in ("ORU", "both") else "After"
    calls = []
    monkeypatch.setattr(case, "fetch_routed_case_id", lambda *a: calls.append("routing") or "20263293")
    monkeypatch.setattr(case, "fetch_case_detail_record", lambda *a: {})
    monkeypatch.setattr(orm, "validate_orm_case_details", lambda *a: calls.append("ORM"))
    monkeypatch.setattr(oru, "validate_oru_case_details", lambda *a: calls.append("ORU"))
    case.verify_case_updates(row, 1, 2, {}, {}, {})
    assert ("ORM" in calls) == (disabled == "ORU")
    assert ("ORU" in calls) == (disabled == "ORM")
    assert ("routing" in calls) == (disabled != "both")


@pytest.fixture
def nested_snapshot(validation_settings):
    from pathlib import Path
    path = Path(__file__).parent / "fixtures" / "case_details_nested.json"
    return json.loads(path.read_text())


@pytest.fixture
def sent_report():
    return {"Reports": [{"PatientMrn": "PID_TEST", "AccessionNumber": "ACN_TEST", "ImageCenterId": "4110",
                         "DocumentUniqueId": "000121", "FileDescription": "SAMPLE", "ContentType": "PDFBASE64",
                         "StudyDateTime": "20241220114500"}]}


def test_user_snapshot_nested_get_is_unwrapped(monkeypatch, nested_snapshot):
    monkeypatch.setattr(case, "api_request", lambda *a, **kw: JsonResponse(nested_snapshot))
    result = case.fetch_case_detail_record(20263292, {})
    assert result["case"]["case_number"] == "2072259"
    assert result["patient"]["patient_id"] == "PID_TEST"
    with pytest.raises(AssertionError, match="does not match routed ID"):
        case.fetch_case_detail_record(999, {})


def test_user_snapshot_pending_orm_must_fail(nested_snapshot, sent_order):
    sent_order.update(ReferringDoctorPhoneNumber="5550199", ReferringDoctorEmail="orm@example.invalid")
    with pytest.raises(AssertionError) as error:
        orm.validate_orm_case_details(nested_snapshot["data"], sent_order)
    for field in ("requesting_physician", "reason_for_study", "clinical_notes", "CONTRAST_DOSAGE", "patient_contactno"):
        assert field in str(error.value)


def test_user_snapshot_oru_display_name_matches_generated_format(nested_snapshot, sent_report):
    # Display date is Nov-30-2026 from study metadata, not 2024 from the ORU payload.
    assert oru.validate_oru_case_details(nested_snapshot["data"], sent_report) == "Successfully updated"


def test_nested_oru_wrong_display_name_cannot_pass(nested_snapshot, sent_report):
    nested_snapshot["data"]["documents"]["tech_notes"][0]["display_name"] = "WRONG"
    with pytest.raises(AssertionError, match="mismatch"):
        oru.validate_oru_case_details(nested_snapshot["data"], sent_report)


@pytest.mark.parametrize("field", ["patient_id", "accession_number", "name", "file_name_prefix", "type"])
def test_oru_unrequested_blank_attachment_fields_are_ignored(field, nested_snapshot, sent_report):
    del nested_snapshot["data"]["documents"]["tech_notes"][0][field]
    assert oru.validate_oru_case_details(nested_snapshot["data"], sent_report) == "Successfully updated"


@pytest.fixture
def updated_nested_record(nested_snapshot, sent_order):
    sent_order.update(ReferringDoctorPhoneNumber="5550199", ReferringDoctorEmail="orm@example.invalid")
    data = nested_snapshot["data"]
    data["patient"]["patient_contactno"] = "87877878734"
    data["study"].update(requested_procedure="PET CT", requested_procedure_code="7007")
    data["facility"]["state"] = "AL"
    data["clinical_context"].update(
        clinical_notes="Clinical note", insurance=[{"PlanId": "100", "PlanName": "test"}],
        clinical_data={"reason_for_study": "Reason<br />study"},
        custom_fields=json.dumps({"CONTRAST_DOSAGE": "100ml", "RADIATION_DOSAGE": "1.2", "EQUIPMENT_USED": "1.5"}))
    data["requesting_physician"].append({"physician_name": "Doctor Test", "physician_contactno": "5550199", "physician_email": "orm@example.invalid", "source": "hl7"})
    return data


def test_nested_updated_orm_matches_all_fields(updated_nested_record, sent_order):
    assert orm.validate_orm_case_details(updated_nested_record, sent_order) == "Successfully updated"


@pytest.mark.parametrize("field", ["physician_name"])
def test_nested_physician_compares_requested_name(field, updated_nested_record, sent_order):
    updated_nested_record["requesting_physician"][1][field] = "WRONG"
    with pytest.raises(AssertionError, match="requesting_physician mismatch"):
        orm.validate_orm_case_details(updated_nested_record, sent_order)


def test_nested_full_validation_uses_route_id_and_row_identity(monkeypatch, updated_nested_record, sent_order, sent_report, routing_body, row):
    routing_body["content"][0]["primary"].update(case_id=20263292, case_number=2072259)
    monkeypatch.setattr(case, "api_request", lambda method, *a, **kw: JsonResponse(routing_body if method == "POST" else {"data": updated_nested_record}))
    capture = {}
    case.verify_case_updates(row, 123, 2072259, {"request_payload": sent_order}, {"request_payload": sent_report}, capture)
    assert capture["status"] == "Successfully updated"
    assert capture["ORM"] == "Successfully updated"
    assert capture["ORU"] == "Successfully updated"
    # Unrequested case/patient/accession metadata does not participate in field validation.
    del updated_nested_record["patient"]["patient_id"]
    del updated_nested_record["study"]["accession_number"]
    del updated_nested_record["case"]["case_number"]
    routing_body["content"][0]["primary"]["patent_id"] = None
    routing_body["content"][0]["primary"]["assession_number"] = None
    case.verify_case_updates(row, 123, 2072259, {"request_payload": sent_order}, {"request_payload": sent_report}, {})


@pytest.fixture
def received_order_record(validation_settings):
    from pathlib import Path
    return json.loads((Path(__file__).parent / "fixtures" / "case_details_order_received.json").read_text())["data"]


@pytest.fixture
def captured_current_order(monkeypatch):
    class AcceptedResponse:
        status_code = 200
        from datetime import timedelta
        elapsed = timedelta(milliseconds=1)

        def json(self):
            return {"success": True}

    monkeypatch.setattr(orm, "api_request", lambda *a, **kw: AcceptedResponse())
    capture = {}
    orm.send_hl7_request(
        {"patient_mrn": "PID_TEST", "patient_name": "TEST", "patient_accession": "ACN_TEST",
         "hl7_order_condition": "name & number & email"},
        [{"is_primary": True, "study_date": "20261130", "modality": "OT", "study_instance_uid": "1.2.3"}],
        response_capture=capture)
    return capture["request_payload"]


def test_populated_user_sample_matches_captured_orm_payload(received_order_record, captured_current_order):
    assert orm.validate_orm_case_details(received_order_record, captured_current_order) == "Successfully updated"


@pytest.mark.parametrize("field", ["PlanId", "PlanName"])
def test_populated_insurance_still_rejects_wrong_values(field, received_order_record, captured_current_order):
    insurance = json.loads(received_order_record["clinical_context"]["insurance"])
    insurance[0][field] = "WRONG"
    received_order_record["clinical_context"]["insurance"] = json.dumps(insurance)
    with pytest.raises(AssertionError, match="insurance mismatch"):
        orm.validate_orm_case_details(received_order_record, captured_current_order)


def test_family_name_cannot_be_dropped(received_order_record, captured_current_order):
    received_order_record["requesting_physician"][0]["physician_name"] = captured_current_order["ReferringDoctorGivenName"]
    with pytest.raises(AssertionError, match="requesting_physician mismatch"):
        orm.validate_orm_case_details(received_order_record, captured_current_order)


@pytest.mark.parametrize("field", ["source", "physician_contactno", "physician_email"])
def test_unrequested_physician_fields_may_be_blank(field, received_order_record, captured_current_order):
    for physician in received_order_record["requesting_physician"]:
        physician.pop(field, None)
    assert orm.validate_orm_case_details(received_order_record, captured_current_order) == "Successfully updated"


def test_unsent_blank_policy_number_does_not_need_validation(received_order_record, captured_current_order):
    insurance = json.loads(received_order_record["clinical_context"]["insurance"])
    del insurance[0]["PolicyNumber"]
    received_order_record["clinical_context"]["insurance"] = json.dumps(insurance)
    assert orm.validate_orm_case_details(received_order_record, captured_current_order) == "Successfully updated"


def test_nonblank_sent_policy_number_is_checked(received_order_record, captured_current_order):
    captured_current_order["PolicyNumber"] = "SENT-POLICY"
    with pytest.raises(AssertionError, match="insurance mismatch"):
        orm.validate_orm_case_details(received_order_record, captured_current_order)


@pytest.mark.parametrize("mrn", ["PID_ROW_ONE", "PID_ROW_TWO"])
def test_routing_search_uses_each_input_rows_mrn(monkeypatch, validation_settings, row, routing_body, mrn):
    row["patient_mrn"] = mrn
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, kwargs["json_payload"]))
        return JsonResponse(routing_body)

    monkeypatch.setattr(case, "api_request", request)
    assert case.fetch_routed_case_id(row, 123, 2072260, {}) == "20263293"
    assert calls == [("POST", {"search_by": "mrn", "search_value": mrn})]


def test_mrn_search_selects_created_case_among_other_patient_cases(monkeypatch, validation_settings, row, routing_body):
    other = copy.deepcopy(routing_body["content"][0])
    other["primary"].update(case_id=999, case_number=111)
    routing_body["content"].insert(0, other)
    monkeypatch.setattr(case, "api_request", lambda *a, **kw: JsonResponse(routing_body))
    assert case.fetch_routed_case_id(row, 123, 2072260, {}) == "20263293"


def test_invalid_routing_payload_is_not_retried(monkeypatch, validation_settings, row):
    calls = []

    def request(method, url, **kwargs):
        calls.append(method)
        return JsonResponse({"content": [], "response": {"error": 1, "message": "Invalid Payload"}})

    monkeypatch.setattr(case, "api_request", request)
    monkeypatch.setattr(case.time, "sleep", lambda *a: pytest.fail("Invalid payload must not be retried"))
    capture = {}
    with pytest.raises(case.RoutingPayloadError, match="Invalid Payload"):
        case.verify_case_updates(row, 123, 2072260, {}, {}, capture)
    assert calls == ["POST"]
    assert capture["attempts"] == 1
    assert capture["status"] == "FAIL"
    assert "search_by=mrn" in capture["error"]
    assert capture["routing_request"] == {"search_by": "mrn", "search_value": row["patient_mrn"]}


def test_oru_delayed_beyond_six_reads_can_still_pass(monkeypatch, validation_settings, row, detail_record, sent_order):
    validation_settings.update(MAX_ATTEMPTS=60, WAIT_SECONDS=5, TIMEOUT_SECONDS=300)
    clock = [0.0]
    monkeypatch.setattr(case.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(case.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    reads = []
    monkeypatch.setattr(case, "fetch_routed_case_id", lambda *a: "20263293")

    def detail(*args):
        reads.append(clock[0])
        result = copy.deepcopy(detail_record)
        if len(reads) <= 6:
            result["other_attachments"] = []
        return result

    monkeypatch.setattr(case, "fetch_case_detail_record", detail)
    capture = {}
    case.verify_case_updates(row, 1, 2072260, {"request_payload": sent_order}, {"request_payload": {"Reports": [{"FileDescription": "SAMPLE"}]}}, capture)
    assert capture["status"] == "Successfully updated"
    assert capture["attempts"] == 7
    assert capture["elapsed_seconds"] == 30
    assert capture["ORM"] == "Successfully updated"
    assert capture["ORU"] == "Successfully updated"
    assert "error" not in capture


def test_missing_oru_stops_at_time_budget_without_false_pass(monkeypatch, validation_settings, row, detail_record, sent_order):
    validation_settings.update(MAX_ATTEMPTS=60, WAIT_SECONDS=5, TIMEOUT_SECONDS=12)
    clock = [0.0]
    monkeypatch.setattr(case.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(case.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(case, "fetch_routed_case_id", lambda *a: "20263293")
    detail_record["other_attachments"] = []
    reads = []
    monkeypatch.setattr(case, "fetch_case_detail_record", lambda *a: reads.append(clock[0]) or detail_record)
    capture = {}
    with pytest.raises(AssertionError, match="timed out.*ORU attachment pending"):
        case.verify_case_updates(row, 1, 2072260, {"request_payload": sent_order}, {"request_payload": {"Reports": [{"FileDescription": "SAMPLE"}]}}, capture)
    assert reads == [0, 5, 10]
    assert clock[0] == 12
    assert capture["status"] == "FAIL"
    assert capture["ORM"] == "Successfully updated"
    assert "ORU attachment pending" in capture["ORU"]
