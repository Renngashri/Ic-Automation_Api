"""Offline regression checks; no DICOM uploads or live API requests."""
import csv
import threading
from datetime import timedelta

import pytest
import requests

import case_create as case
import orm_workflow as orm
import oru_workflow as oru


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError("Offline tests must not call a live API")
    monkeypatch.setattr(requests.sessions.Session, "request", reject)


@pytest.mark.parametrize("value", [None, "", " ", "null", "NULL", "None", float("nan"), "empty"])
def test_blank_columns_skip_their_own_integration(value):
    assert case.normalize_hl7_order(value) == "No ORM"
    assert case.normalize_oru_check(value, "Before") == "No ORU"


def test_explicit_same_as_hl7():
    assert case.normalize_oru_check("same as hl7", "After") == "After"
    assert case.normalize_oru_check("same as hl7", "No ORM") == "No ORU"


@pytest.mark.parametrize("entrypoint", ["case", "orm", "oru"])
@pytest.mark.parametrize("orm_timing", ["", "Before", "After", "Simultaneous"])
@pytest.mark.parametrize("oru_timing", ["null", "Before", "After", "Simultaneous"])
def test_csv_routing_and_timing(tmp_path, monkeypatch, entrypoint, orm_timing, oru_timing):
    input_path = tmp_path / "orm_oru_workflow_input.csv"
    with input_path.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["Patient_MRN", "Patient_Name", "Patient_Accession", "HL7_Order", "oru_check"])
        writer.writerow(["test-mrn", "test-name", "test-accession", orm_timing, oru_timing])
    monkeypatch.setattr(case, "INPUT_SHEET_PATH", str(input_path))
    monkeypatch.setattr(case, "Sample_studies_path", str(tmp_path))
    monkeypatch.setattr(case, "Anonymized_studies_targetpath", str(tmp_path / "dicom"))
    monkeypatch.setattr(case, "OUTPUT_RESULT_PATH", str(tmp_path))
    monkeypatch.setattr(case, "POST_UPLOAD_STUDY_SETTLE_SECONDS", 0)
    monkeypatch.setattr(case, "DELETE_ANONYMIZED_FOLDER_AFTER_SUCCESS", False)
    events = []
    study = {"study_instance_uid": "1.2.3", "image_count": 1}
    monkeypatch.setattr(case, "anonymize_primary_study", lambda row: ["generated"])
    monkeypatch.setattr(case, "read_studies_from_output_folders", lambda folders: [study])
    monkeypatch.setattr(case, "check_study_in_docpanel", lambda uid: None)
    monkeypatch.setattr(case, "upload_study_to_dcm4chee", lambda study: events.append("upload") or 1)
    monkeypatch.setattr(case, "verify_study_in_dcm4chee", lambda uid: None)
    simultaneous_count = 1 + (orm_timing == "Simultaneous") + (oru_timing == "Simultaneous")
    barrier = threading.Barrier(simultaneous_count)

    def record(name, timing):
        events.append(name)
        if timing == "Simultaneous" or (name == "case" and simultaneous_count > 1):
            barrier.wait(timeout=5)

    def create(studies, capture):
        record("case", "")
        response = {"caseId": 1, "caseNumber": "TEST-1"}
        capture.update(status_code=200, response=response)
        return response

    def send_order(row, studies, timing, capture):
        record("orm", orm_timing)
        response = {"success": True, "_http_status_code": 200}
        capture.update(status_code=200, response=response)
        return response

    def send_report(row, timing, capture):
        record("oru", oru_timing)
        response = {"success": True, "_http_status_code": 200}
        capture.update(status_code=200, response=response, job_status="UNVERIFIED")
        return response

    def apply_settings(capture):
        events.append("orm_settings")
        capture["response"] = {"response": {"error": 0}}
        return 0
    monkeypatch.setattr(orm, "apply_orm_matched_state", apply_settings)

    def verify(row, created_case_id, case_number, orm_capture, report_capture, capture):
        assert events.count("case") == 1
        assert created_case_id == 1 and case_number == "TEST-1"
        if row["hl7_order"] != "No ORM" or row["oru_order"] != "No ORU":
            events.append("validation")
            capture["status"] = "Successfully updated"
    monkeypatch.setattr(case, "verify_case_updates", verify)
    monkeypatch.setattr(case, "create_case", create)
    monkeypatch.setattr(orm, "send_hl7_request", send_order)
    monkeypatch.setattr(oru, "send_report_request", send_report)
    results, report = {"case": case.run_case_workflow, "orm": orm.run_orm_workflow, "oru": oru.run_oru_workflow}[entrypoint]()
    case.assert_workflow_results(results, report)
    from pathlib import Path
    html_report = Path(report).with_suffix(".html")
    assert html_report.is_file()
    assert "Workflow API Report" in html_report.read_text()
    assert events.count("case") == 1
    assert events.count("orm_settings") == (orm_timing != "")
    if orm_timing:
        assert events.index("orm_settings") < events.index("orm")
        assert events.index("orm_settings") < events.index("case")
    for name, timing in [("orm", orm_timing), ("oru", oru_timing)]:
        if timing in ("", "null"):
            assert name not in events
            assert results[0]["ORM Response" if name == "orm" else "ORU Response"].startswith("Skipped")
        else:
            assert events.count(name) == 1
            if timing == "Before":
                assert events.index(name) < events.index("upload") < events.index("case")
            elif timing == "After":
                assert events.index("case") < events.index(name)
            else:
                assert events.index("upload") < events.index(name)
    from openpyxl import load_workbook
    workbook = load_workbook(report)
    assert workbook.active.max_row == 2
    workbook.close()


class ApiResponse:
    status_code = 200
    elapsed = timedelta(milliseconds=1)

    def json(self):
        return {"success": True, "jobId": "test-job"}


def test_extracted_api_functions_build_patient_payloads(monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        calls.append(kwargs["json_payload"])
        return ApiResponse()

    monkeypatch.setattr(orm, "api_request", request)
    monkeypatch.setattr(oru, "api_request", request)
    monkeypatch.setattr(orm, "HL7_REQUEST_URL", "https://example.invalid/orm")
    monkeypatch.setattr(oru, "REPORT_REQUEST_URL", "https://example.invalid/oru")
    monkeypatch.setattr(oru, "report_config", {"REPORT_PAYLOAD": {"Reports": [{"ContentType": "TEXT", "Content": "test report"}]}})
    row = {"patient_mrn": "test-mrn", "patient_name": "test-name", "patient_accession": "test-accession"}
    studies = [{"is_primary": True, "study_date": "20261130", "modality": "CT", "study_instance_uid": "1.2.3"}]
    orm_capture, oru_capture = {}, {}
    orm.assert_hl7_order_updated(orm.send_hl7_request(row, studies, response_capture=orm_capture))
    oru.assert_report_post_updated(oru.send_report_request(row, response_capture=oru_capture))
    assert orm_capture["request_payload"] == calls[0]
    assert oru_capture["request_payload"] == calls[1]
    assert orm_capture["request_payload"] is not calls[0]
    assert oru_capture["request_payload"] is not calls[1]
    assert calls[0]["PatientMrn"] == "test-mrn"
    assert "test-accession" in calls[0]["ORMMessage"]
    assert calls[1]["Reports"][0]["PatientName"] == "test-name"
    assert calls[1]["Reports"][0]["PatientMrn"] == "test-mrn"
    assert calls[1]["Reports"][0]["AccessionNumber"] == "test-accession"
    assert "PatientMrn" not in oru.report_config["REPORT_PAYLOAD"]["Reports"][0]
