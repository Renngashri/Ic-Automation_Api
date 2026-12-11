"""ORU report API, PDF validation, and pytest entrypoint."""
import base64
import binascii
import json
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, quote

from case_create import (
    ORU_JOB_FILTER_URL,
    REPORT_REQUEST_URL, REPORT_METHOD, REPORT_CONTENT_TYPE, report_config,
    token, api_request, extract_http_details, _find_key_value_recursive,
    run_case_workflow, assert_workflow_results, value_at_path, assert_validation_api_body,
)





class OruJobFailed(AssertionError):
    """An explicitly failed ORU job should not wait for field-polling timeout."""


def current_oru_date_range(now=None):
    """The system's current local calendar day as inclusive UTC timestamps."""
    now = now or datetime.now().astimezone()
    assert now.tzinfo is not None, "ORU date range requires a timezone-aware time"
    date = now.astimezone().date()
    # Resolve each local midnight separately so DST days can be 23 or 25 hours.
    midnight = datetime(date.year, date.month, date.day)
    start = midnight.astimezone(timezone.utc)
    end = (midnight + timedelta(days=1)).astimezone(timezone.utc) - timedelta(seconds=1)
    return start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")


def update_oru_job_status(row, response_capture):
    """Read today's jobs and select this submission by CSV MRN and POST job ID."""
    start, end = current_oru_date_range()
    params = {"DestinationGuid": "all", "JobStatus": "all", "JobType": "orupush",
              "FromDate": start, "ToDate": end}
    url = ORU_JOB_FILTER_URL + "?" + urlencode(params, quote_via=quote)
    response_capture["job_filter_url"] = url
    authorization = token if token.lower().startswith("bearer ") else "Bearer " + token
    try:
        response = api_request("GET", url, headers={"Authorization": authorization, "Accept": "application/json"})
        response_capture["job_filter_status_code"] = response.status_code
        body = response.json()
        assert_validation_api_body(body)
        jobs = body.get("content") if isinstance(body, dict) else None
        assert isinstance(jobs, list), "ORU Admin Filter content must be a job list"
        expected_id = str(response_capture.get("job_id") or "").strip()
        matches = [job for job in jobs if isinstance(job, dict)
                   and str(job.get("patientMRN") or "").strip() == row["patient_mrn"]
                   and str(job.get("jobtype") or "").upper() == "ORUPUSH"
                   and (not expected_id or str(job.get("jobid") or "").lower() == expected_id.lower())]
        if not matches:
            response_capture["job_status"] = "NOT FOUND (today's ORU jobs)"
            raise AssertionError("ORU job not returned for MRN={} jobid={} in today's date range".format(row["patient_mrn"], expected_id or "not supplied"))
        if len(matches) != 1:
            response_capture["job_status"] = "AMBIGUOUS"
            raise AssertionError("ORU job lookup is ambiguous for MRN={} jobid={}".format(row["patient_mrn"], expected_id or "not supplied"))
        job = matches[0]
        status = str(job.get("jobstatus") or "").strip()
        assert status, "Matched ORU job has no jobstatus"
        response_capture.update(job_id=str(job.get("jobid") or expected_id), job_status=status,
                                job_details=job, job_checked_at=datetime.now().astimezone().isoformat(timespec="seconds"))
        response_capture.pop("job_check_error", None)
        if status.upper() in ("FAILED", "FAILURE", "ERROR", "CANCELED", "CANCELLED"):
            raise OruJobFailed("ORU job {} returned jobstatus={}".format(response_capture["job_id"], status))
        return status
    except AssertionError as error:
        response_capture["job_check_error"] = str(error)
        raise
    except Exception as error:
        response_capture["job_status"] = "LOOKUP FAILED"
        response_capture["job_check_error"] = str(error)
        raise

def validate_report_pdf(report):
    """Reject broken PDF payloads before the asynchronous API accepts them."""
    if str(report.get("ContentType", "")).upper() != "PDFBASE64":
        return
    try:
        pdf = base64.b64decode(report.get("Content", ""), validate=True)
    except (ValueError, TypeError, binascii.Error) as error:
        raise ValueError("ORU Content is not valid Base64") from error
    if not pdf.startswith(b"%PDF-") or not pdf.rstrip().endswith(b"%%EOF"):
        raise ValueError("ORU Content is not a complete PDF")
    pdfinfo = shutil.which("pdfinfo")
    if not pdfinfo:
        raise RuntimeError("Install poppler-utils (pdfinfo) to validate ORU PDFs before sending")
    with tempfile.NamedTemporaryFile(suffix=".pdf") as document:
        document.write(pdf)
        document.flush()
        checked = subprocess.run(
            [pdfinfo, document.name], capture_output=True, text=True, timeout=30,
        )
    if checked.returncode != 0:
        raise ValueError("ORU PDF validation failed: {}".format(checked.stderr.strip()))


def send_report_request(row, order_timing=None, response_capture=None):
    if not REPORT_REQUEST_URL:
        raise AssertionError("REPORT_REQUEST_URL could not be built. Check MIDDLEWARE_DOMAIN in .env.")
    payload_template = report_config.get("REPORT_PAYLOAD")
    if not isinstance(payload_template, dict):
        raise AssertionError("REPORT_PAYLOAD must be configured as an object in orm_oru_config.json.")
    payload = json.loads(json.dumps(payload_template))
    reports = payload.get("Reports")
    if not isinstance(reports, list) or not reports or not isinstance(reports[0], dict):
        raise AssertionError("REPORT_PAYLOAD.Reports must contain at least one report object.")

    reports[0]["PatientMrn"] = row["patient_mrn"]
    reports[0]["AccessionNumber"] = row["patient_accession"]
    reports[0]["PatientName"] = row["patient_name"]
    for report in reports:
        validate_report_pdf(report)

    if response_capture is not None:
        response_capture["request_payload"] = json.loads(json.dumps(payload))

    headers = {
        "Authorization": token,
        "Content-Type": REPORT_CONTENT_TYPE,
        "Accept": "application/json",
    }
    request_start = datetime.now().astimezone()
    request_start_perf = time.perf_counter()
    if order_timing is not None:
        order_timing["start"] = request_start.isoformat(timespec="milliseconds")
    try:
        response = api_request(
            REPORT_METHOD,
            REPORT_REQUEST_URL,
            headers=headers,
            json_payload=payload,
        )
    except Exception as error:
        if response_capture is not None:
            http_status, error_body = extract_http_details(error)
            response_capture["status_code"] = http_status
            response_capture["response"] = error_body
        raise
    finally:
        request_end = datetime.now().astimezone()
        if order_timing is not None:
            order_timing["end"] = request_end.isoformat(timespec="milliseconds")
            order_timing["seconds"] = round(time.perf_counter() - request_start_perf, 3)

    try:
        result = response.json()
    except ValueError:
        result = {"response_text": response.text}
    if not isinstance(result, dict):
        result = {"raw_response": result}
    result["_http_status_code"] = response.status_code
    result["_api_elapsed_seconds"] = round(response.elapsed.total_seconds(), 3)
    if response_capture is not None:
        response_capture["status_code"] = response.status_code
        response_capture["response"] = {"report_post": result.copy()}
        response_capture["oru_submitted"] = True
        response_capture["job_status"] = "PENDING LOOKUP"

    job_id = _find_key_value_recursive(result, "jobId")
    if job_id and response_capture is not None:
        response_capture["job_id"] = str(job_id)
        response_capture["job_status"] = "PENDING LOOKUP"
    return result


def assert_report_post_updated(report_response):
    status = report_response.get("_http_status_code")
    if status is None or not 200 <= int(status) < 300:
        raise AssertionError("Report POST failed. Response: {}".format(report_response))

    api_status = str(_find_key_value_recursive(report_response, "status") or "").strip().casefold()
    if api_status in ("failed", "failure", "error", "cancelled", "canceled"):
        raise AssertionError("Report API returned failure status. Response: {}".format(report_response))

    api_error = _find_key_value_recursive(report_response, "error")
    if api_error is not None and str(api_error).strip().casefold() not in ("0", "false", "none", ""):
        raise AssertionError("Report API returned an error. Response: {}".format(report_response))

    api_success = _find_key_value_recursive(report_response, "success")
    if api_success is not None and str(api_success).strip().casefold() not in ("true", "1", "yes", "success"):
        raise AssertionError("Report API did not confirm success. Response: {}".format(report_response))

    if api_error is None and api_success is None and api_status not in ("success", "successful"):
        message = str(_find_key_value_recursive(report_response, "message") or "").casefold()
        if not any(marker in message for marker in ("success", "successfully", "received")):
            raise AssertionError(
                "Report API response did not confirm success. Response: {}".format(report_response)
            )
    return True



def validate_oru_case_details(record, sent_payload):
    """Check display_name only inside the configured report/attachment collection."""
    assert isinstance(sent_payload, dict), "Sent ORU payload was not captured"
    reports = sent_payload.get("Reports")
    assert isinstance(reports, list) and reports, "Sent ORU payload has no reports"
    nested = isinstance(record.get("case"), dict)
    path = "documents.tech_notes" if nested else "other_attachments"
    attachments = value_at_path(record, path)
    if isinstance(attachments, str):
        attachments = json.loads(attachments)
    assert isinstance(attachments, list), "{} must contain an attachment list".format(path)
    remaining = list(attachments)
    expected_path = "FileDescription"
    template = "{file_description}   {modality_group} {description} {study_date}.pdf" if nested else "{file_description}"
    for report in reports:
        description = value_at_path(report, expected_path)
        assert isinstance(description, str) and description.strip(), "Expected ORU display_name is blank"
        values = {"file_description": description}
        if nested:
            # The UI name uses case-study metadata, not the report payload's DateTime.
            date = datetime.strptime(value_at_path(record, "study.study_date")[:10], "%Y-%m-%d")
            months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
            values.update(modality_group=value_at_path(record, "study.modality_group"),
                          description=value_at_path(record, "study.description"),
                          study_date="{}-{:02d}-{}".format(months[date.month - 1], date.day, date.year))
        expected = template.format(**values)
        matching = [item for item in remaining if isinstance(item, dict) and item.get("display_name") == expected]
        assert remaining, "ORU attachment pending: display_name is not available yet; expected={!r}".format(expected)
        assert matching, "ORU display_name mismatch: expected={!r}; actual={!r}".format(
            expected, [item.get("display_name") for item in remaining if isinstance(item, dict)])
        remaining.remove(matching[0])
    return "Successfully updated"

def run_oru_workflow():
    """Create or reuse cases and run ORM/ORU checks enabled by each CSV row."""
    return run_case_workflow("oru")


def run_oru_workflow_entrypoint():
    assert_workflow_results(*run_oru_workflow())


if __name__ == "__main__":
    run_oru_workflow_entrypoint()


# Offline pytest checks originally in test_oru_job_status.py.

from datetime import datetime, timezone
import time
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

import case_create as case
import oru_workflow as oru


@pytest.fixture(autouse=True)
def no_live_requests(monkeypatch):
    def reject(*a, **kw):
        raise AssertionError('Tests must not contact live APIs')
    monkeypatch.setattr(requests.sessions.Session, 'request', reject)


class Response:
    status_code = 200
    def __init__(self, jobs):
        self.jobs = jobs
    def json(self):
        return {'content': self.jobs}


@pytest.mark.parametrize('system_zone,now,expected', [
    ('Asia/Kolkata', datetime(2026, 11, 30, 10, tzinfo=timezone.utc), ('2026-11-29 18:30:00', '2026-11-30 18:29:59')),
    ('Asia/Kolkata', datetime(2026, 11, 30, 19, tzinfo=timezone.utc), ('2026-11-30 18:30:00', '2026-12-01 18:29:59')),
    ('UTC', datetime(2026, 1, 1, 0, tzinfo=timezone.utc), ('2026-01-01 00:00:00', '2026-01-01 23:59:59')),
    ('America/New_York', datetime(2026, 1, 1, 0, tzinfo=timezone.utc), ('2025-12-31 05:00:00', '2026-01-01 04:59:59')),
    ('America/New_York', datetime(2026, 3, 8, 12, tzinfo=timezone.utc), ('2026-03-08 05:00:00', '2026-03-09 03:59:59')),
    ('America/New_York', datetime(2026, 11, 1, 12, tzinfo=timezone.utc), ('2026-11-01 04:00:00', '2026-11-02 04:59:59')),
])
def test_current_day_uses_system_timezone_including_dst(monkeypatch, system_zone, now, expected):
    try:
        with monkeypatch.context() as local_patch:
            local_patch.setenv('TZ', system_zone)
            time.tzset()
            assert oru.current_oru_date_range(now) == expected
    finally:
        time.tzset()


def test_lookup_matches_csv_mrn_and_post_job_id(monkeypatch):
    calls = []
    jobs = [
        {'patientMRN': 'OTHER', 'jobid': 'new-job', 'jobtype': 'ORUPUSH', 'jobstatus': 'FAILED'},
        {'patientMRN': 'CSV-MRN', 'jobid': 'old-job', 'jobtype': 'ORUPUSH', 'jobstatus': 'FAILED'},
        {'patientMRN': 'CSV-MRN', 'jobid': 'new-job', 'jobtype': 'ORUPUSH', 'jobstatus': 'SUCCESS'},
    ]
    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return Response(jobs)
    monkeypatch.setattr(oru, 'api_request', request)
    monkeypatch.setattr(oru, 'token', 'test-token')
    monkeypatch.setattr(oru, 'current_oru_date_range', lambda: ('2026-11-29 18:30:00', '2026-11-30 18:29:59'))
    capture = {'job_id': 'new-job', 'job_status': 'PENDING LOOKUP'}
    assert oru.update_oru_job_status({'patient_mrn': 'CSV-MRN'}, capture) == 'SUCCESS'
    assert capture['job_status'] == 'SUCCESS'
    assert capture['job_details'] == jobs[2]
    assert calls[0][0] == 'GET'
    assert calls[0][2]['headers']['Authorization'] == 'Bearer test-token'
    query = parse_qs(urlsplit(calls[0][1]).query)
    assert query == {'DestinationGuid': ['all'], 'JobStatus': ['all'], 'JobType': ['orupush'],
                     'FromDate': ['2026-11-29 18:30:00'], 'ToDate': ['2026-11-30 18:29:59']}


@pytest.mark.parametrize('jobs,expected_status', [([], 'NOT FOUND'),
    ([{'patientMRN': 'CSV-MRN', 'jobid': 'old-job', 'jobtype': 'ORUPUSH', 'jobstatus': 'SUCCESS'}], 'NOT FOUND')])
def test_old_success_does_not_satisfy_current_job(monkeypatch, jobs, expected_status):
    monkeypatch.setattr(oru, 'api_request', lambda *a, **kw: Response(jobs))
    capture = {'job_id': 'current-job'}
    with pytest.raises(AssertionError, match='not returned'):
        oru.update_oru_job_status({'patient_mrn': 'CSV-MRN'}, capture)
    assert capture['job_status'].startswith(expected_status)


def test_ambiguous_mrn_without_post_job_id_is_not_guessed(monkeypatch):
    jobs = [{'patientMRN': 'CSV-MRN', 'jobid': str(n), 'jobtype': 'ORUPUSH', 'jobstatus': 'SUCCESS'} for n in range(2)]
    monkeypatch.setattr(oru, 'api_request', lambda *a, **kw: Response(jobs))
    capture = {}
    with pytest.raises(AssertionError, match='ambiguous'):
        oru.update_oru_job_status({'patient_mrn': 'CSV-MRN'}, capture)
    assert capture['job_status'] == 'AMBIGUOUS'


def test_failed_job_is_recorded_and_fails_without_wait(monkeypatch):
    monkeypatch.setattr(oru, 'api_request', lambda *a, **kw: Response([
        {'patientMRN': 'CSV-MRN', 'jobid': 'new-job', 'jobtype': 'ORUPUSH', 'jobstatus': 'FAILED'}]))
    monkeypatch.setattr(case, 'fetch_routed_case_id', lambda *a: '123')
    monkeypatch.setattr(case, 'fetch_case_detail_record', lambda *a: {})
    monkeypatch.setattr(case.time, 'sleep', lambda *a: pytest.fail('A failed job must not be polled again'))
    capture = {'job_id': 'new-job', 'oru_submitted': True}
    with pytest.raises(oru.OruJobFailed, match='FAILED'):
        case.verify_case_updates({'patient_mrn': 'CSV-MRN', 'hl7_order': 'No ORM', 'oru_order': 'Existing'}, '123', '456', {}, capture, {})
    assert capture['job_status'] == 'FAILED'


def test_pending_job_is_refreshed_until_success(monkeypatch):
    monkeypatch.setattr(case, 'VALIDATION_SETTINGS', {'MAX_ATTEMPTS': 2, 'WAIT_SECONDS': 0, 'TIMEOUT_SECONDS': 30})
    monkeypatch.setattr(case, 'fetch_routed_case_id', lambda *a: '123')
    monkeypatch.setattr(case, 'fetch_case_detail_record', lambda *a: {})
    monkeypatch.setattr(oru, 'validate_oru_case_details', lambda *a: 'Successfully updated')
    statuses = iter(['PROCESSING', 'SUCCESS'])
    monkeypatch.setattr(oru, 'api_request', lambda *a, **kw: Response([
        {'patientMRN': 'CSV-MRN', 'jobid': 'new-job', 'jobtype': 'ORUPUSH', 'jobstatus': next(statuses)}]))
    job_capture, validation = {'job_id': 'new-job', 'oru_submitted': True}, {}
    case.verify_case_updates({'patient_mrn': 'CSV-MRN', 'hl7_order': 'No ORM', 'oru_order': 'Existing'}, '123', '456', {}, job_capture, validation)
    assert job_capture['job_status'] == 'SUCCESS'
    assert validation['status'] == 'Successfully updated'
    assert validation['attempts'] == 2


def test_filter_auth_failure_is_recorded(monkeypatch):
    def fail(*a, **kw):
        raise requests.HTTPError('401 Unauthorized')
    monkeypatch.setattr(oru, 'api_request', fail)
    capture = {'job_id': 'new-job'}
    with pytest.raises(requests.HTTPError):
        oru.update_oru_job_status({'patient_mrn': 'CSV-MRN'}, capture)
    assert capture['job_status'] == 'LOOKUP FAILED'
    assert '401' in capture['job_check_error']
