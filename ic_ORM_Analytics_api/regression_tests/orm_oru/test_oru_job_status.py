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
