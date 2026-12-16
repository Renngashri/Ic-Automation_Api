"""Offline checks for independent Posted-case selection; no API calls."""
from types import SimpleNamespace

import pytest
import test_addradiologists as module


@pytest.fixture
def lookup(monkeypatch):
    monkeypatch.setattr(module, 'ADD_RADIOLOGIST_CASE_NUMBER', '101,102,103')
    monkeypatch.setattr(module, 'MISSING_POSTED_CASE_NUMBERS', [])
    monkeypatch.setattr(module, 'CASE_NUMBER_BY_ID', {})

    def run(records):
        response = SimpleNamespace(status=200, headers={'content-type': 'application/json'},
                                   json=lambda: {'content': records})
        monkeypatch.setattr(module, 'checked_api_call', lambda *args, **kwargs: response)
        api = SimpleNamespace(get=lambda *args, **kwargs: pytest.fail('Unexpected live request'))
        return module.posted_case_ids.__wrapped__(api)
    return run


def test_missing_input_does_not_block_available_posted_cases(lookup):
    ids = lookup([{'case_number': '101', 'case_id': 1001, 'case_status': 'posted'},
                  {'case_number': '103', 'case_id': 1003, 'case_status': 'posted'}])
    assert ids == [1001, 1003]
    assert module.MISSING_POSTED_CASE_NUMBERS == ['102']
    assert module.CASE_NUMBER_BY_ID == {1001: '101', 1003: '103'}


def test_other_status_is_excluded_without_blocking_posted_case(lookup):
    ids = lookup([{'case_number': '101', 'case_id': 1001, 'case_status': 'readytoassign'},
                  {'case_number': '102', 'case_id': 1002, 'case_status': 'posted'}])
    assert ids == [1002]
    assert module.MISSING_POSTED_CASE_NUMBERS == ['101', '103']


def test_no_usable_cases_skips_with_explicit_reason(lookup):
    with pytest.raises(pytest.skip.Exception, match='No configured add-radiologist cases'):
        lookup([])
    assert module.MISSING_POSTED_CASE_NUMBERS == ['101', '102', '103']


def test_partial_lookup_is_recorded_in_report(lookup):
    lookup([{'case_number': '101', 'case_id': 1001, 'case_status': 'posted'}])
    saved = {}
    fixture = module.record_posted_case_lookup.__wrapped__(lambda key, value: saved.update({key: value}))
    next(fixture)
    with pytest.raises(StopIteration):
        next(fixture)
    assert saved == {'unavailable_configured_case_numbers': ['102', '103']}
