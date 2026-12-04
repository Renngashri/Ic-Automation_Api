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
