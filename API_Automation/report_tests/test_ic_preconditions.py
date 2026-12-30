"""Offline regressions: unavailable inputs skip; API defects remain failures."""
import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def ic(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'IC_modules_API_tests'))
    return lambda name: importlib.import_module(name)


@pytest.mark.parametrize('raw', ['', 'not-a-number', '12,12'])
@pytest.mark.parametrize('name,fixture,key', [
    ('test_addtime', 'posted_worklist', 'ADD_TIME_CASE_NUMBER'),
    ('test_addradiologists', 'posted_case_ids', 'ADD_RADIOLOGIST_CASE_NUMBER'),
    ('test_setpriority', 'completed_case_ids', 'SET_PRIORITY_CASE_NUMBERS'),
])
def test_invalid_input_skips_before_api(ic, monkeypatch, raw, name, fixture, key):
    module = ic(name)
    monkeypatch.setattr(module, key, raw)
    with pytest.raises(pytest.skip.Exception, match=key):
        getattr(module, fixture).__wrapped__(None)


def test_missing_posted_cases_skip_with_numbers_and_dashboard(ic, monkeypatch):
    module = ic('test_addtime')
    monkeypatch.setattr(module, 'ADD_TIME_CASE_NUMBER', '123,456')
    monkeypatch.setattr(module, 'checked_api_call', lambda *a, **kw: SimpleNamespace(
        status=200, headers={'content-type': 'application/json'}))
    monkeypatch.setattr(module, 'response_json', lambda *a: {'content': []})
    with pytest.raises(pytest.skip.Exception, match=r'Posted cases.*123.*456'):
        module.posted_worklist.__wrapped__(SimpleNamespace(get=None))


def test_posted_api_server_error_still_fails(ic, monkeypatch):
    module = ic('test_addtime')
    monkeypatch.setattr(module, 'ADD_TIME_CASE_NUMBER', '123')
    monkeypatch.setattr(module, 'checked_api_call', lambda *a, **kw: SimpleNamespace(status=500))
    with pytest.raises(AssertionError, match='HTTP 500'):
        module.posted_worklist.__wrapped__(SimpleNamespace(get=None))


def test_missing_completed_case_skips_but_duplicate_api_rows_fail(ic, monkeypatch):
    module = ic('test_setpriority')
    monkeypatch.setattr(module, 'SET_PRIORITY_CASE_NUMBERS', '123')
    monkeypatch.setattr(module, 'checked_api_call', lambda *a, **kw: SimpleNamespace(status=200))
    body = {'content': []}
    monkeypatch.setattr(module, 'json_body', lambda *a: body)
    with pytest.raises(pytest.skip.Exception, match='123.*Completed dashboard'):
        module.completed_case_ids.__wrapped__(SimpleNamespace(get=None))
    body['content'] = [{'case_number': '123'}, {'case_number': '123'}]
    with pytest.raises(AssertionError, match='found 2'):
        module.completed_case_ids.__wrapped__(SimpleNamespace(get=None))


def test_hold_invalid_input_and_insufficient_cases_skip(ic, monkeypatch):
    module = ic('test_hold_case')
    monkeypatch.setattr(module, 'HOLD_CONFIG', {'case_numbers': 'abc'})
    with pytest.raises(pytest.skip.Exception, match='positive numeric'):
        module.select_ready_cases(None)
    monkeypatch.setattr(module, 'HOLD_CONFIG', {'case_numbers': '123'})
    monkeypatch.setattr(module, 'ready_case_records', lambda api: [])
    with pytest.raises(pytest.skip.Exception, match='Ready To Assign.*found 0'):
        module.select_ready_cases(None, count=2)


def test_configured_case_lookup_empty_skips_but_duplicate_ids_fail(ic, monkeypatch):
    module = ic('test_case_detail')
    monkeypatch.setattr(module, 'checked_api_call', lambda *a, **kw: SimpleNamespace(status=200, json=lambda: {}))
    body = {'content': []}
    monkeypatch.setattr(module, 'json_response', lambda *a, **kw: body)
    with pytest.raises(pytest.skip.Exception, match='123.*not found'):
        module.resolve_case_id_by_number(SimpleNamespace(get=None), '123')
    body['content'] = [{'case_number': 123, 'case_id': 1}, {'case_number': 123, 'case_id': 2}]
    with pytest.raises(AssertionError, match='exactly one'):
        module.resolve_case_id_by_number(SimpleNamespace(get=None), '123')


def test_lookup_only_not_found_skips(ic):
    helper = ic('ic_test_preconditions')
    with pytest.raises(pytest.skip.Exception, match='123.*Completed'):
        helper.require_case_lookup(SimpleNamespace(status=404), '123', 'Completed')
    with pytest.raises(pytest.skip.Exception, match='case not found'):
        helper.require_case_lookup(SimpleNamespace(status=200, json=lambda: {'response': {'message': 'Case not found'}}), '123', 'lookup')
    for status in (401, 403, 500):
        helper.require_case_lookup(SimpleNamespace(status=status), '123', 'lookup')
    def bad_json():
        raise ValueError('invalid JSON')
    helper.require_case_lookup(SimpleNamespace(status=200, json=bad_json), '123', 'lookup')


def test_split_needs_two_priors_before_action(ic):
    module = ic('ic_modules_api_support')
    runner = object.__new__(module.PriorSplitRunner)
    runner.name = 'POS-03'
    runner.scenario = {'flags': {'scan': True}, 'php': {'case_id': 123, 'study_ids': [1]}}
    runner.record_property = lambda *a: None
    runner.settings = {'selection': {}}
    with pytest.raises(pytest.skip.Exception, match='123.*at least 2 priors.*configured 1'):
        runner.run()


def test_post_write_readback_missing_case_still_fails(ic, monkeypatch):
    module = ic('test_addtime')
    monkeypatch.setattr(module, 'checked_api_call', lambda *a, **kw: SimpleNamespace(
        status=200, headers={'content-type': 'application/json'}))
    monkeypatch.setattr(module, 'response_json', lambda *a: {'content': []})
    with pytest.raises(pytest.fail.Exception, match='not present after refreshing Posted'):
        module.posted_case_snapshot(SimpleNamespace(get=None), 123)


def test_skip_reason_saved_in_report_and_cleanup_errors_stay_errors():
    from swagger_report import collect_report
    config = SimpleNamespace(_swagger_results={})
    item = SimpleNamespace(name='test_case', path=Path('IC_modules_API_tests/test_example.py'), _swagger_calls=[])
    def report(when, *, skipped=False, failed=False, detail=''):
        return SimpleNamespace(nodeid='IC_modules_API_tests/test_example.py::test_case', duration=0,
                               user_properties=[], failed=failed, skipped=skipped,
                               when=when, longrepr=detail, longreprtext=str(detail), extras=[])
    reason = 'Skipped: Case 123 is not in the Posted dashboard'
    collect_report(config, report('setup', skipped=True, detail=('file.py', 42, reason)), item)
    row = next(iter(config._swagger_results.values()))
    assert row['status'] == 'SKIPPED'
    assert row['details'] == reason
    assert row['properties']['skip_reason'] == reason
    collect_report(config, report('teardown', failed=True, detail='Restore failed'), item)
    assert row['status'] == 'ERROR'
    assert row['details'] == 'Restore failed'
