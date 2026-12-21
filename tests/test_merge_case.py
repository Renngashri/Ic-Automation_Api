"""Merge tests. --run-live permits UAT merges/deletions; offline checks use mocks."""
import copy
import hashlib
import random
import time
from collections import Counter
from urllib.parse import quote, urljoin, urlsplit
import json
import os
from pathlib import Path
from contextlib import nullcontext
from unittest.mock import Mock

import pytest
import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / '.env')

with (Path(__file__).resolve().parents[1] / 'config.json').open(encoding='utf-8') as config_file:
    _config = json.load(config_file)
MERGE_CASE_CONFIG = _config['MERGE_CASE_CONFIG']
MERGE_CASE_PARAMETERS = _config['MERGE_CASE_PARAMETERS']
MERGE_CASE_SCENARIOS = _config['MERGE_CASE_SCENARIOS']
CONTROLLED_MERGE_PAIRS = _config['LIVE_CASE_INPUTS'].get('merge', {}).get('pairs') or {}
MERGE_CASE_CONFIG['merge_pairs'] = copy.deepcopy(CONTROLLED_MERGE_PAIRS)
from swagger_report import capture_response



@pytest.fixture(scope='module')
def merge_api():
    with requests.Session() as session:
        try:
            if MERGE_CASE_CONFIG['authentication']['mode'] == 'second_opinion_login':
                login = login_second_opinion(MERGE_CASE_CONFIG)
                api = MergeCaseAPI(session, token=login['token'], user=login)
            elif MERGE_CASE_CONFIG['authentication']['mode'] == 'env_token':
                api = MergeCaseAPI(session)
            else:
                raise ValueError('Unknown merge authentication mode')
            yield api
        except ConfigurationRequired as exc:
            pytest.skip(str(exc))


@pytest.fixture
def merge_parent(merge_api, request):
    """Use an explicit parent pair; missing IDs make live tests skip."""
    merge_api.observe = observe(request)
    for scenario, pairs in CONTROLLED_MERGE_PAIRS.items():
        pair = pairs.get('php', {})
        parent_id = pair.get('parent_case_id')
        if parent_id:
            details = merge_api.detail(parent_id)
            if details:
                return details[0]
    pytest.skip('Configure LIVE_CASE_INPUTS.merge.pairs with positive explicit parent/child IDs')


def observe(request):
    """Record actual PHP/C# responses, including messages and failed requests."""
    def capture(backend, response):
        capture_response(request.node, response, backend=backend)
    return capture


@pytest.mark.skip(reason='Legacy POS/NEG workflow replaced by the configured MERGE_001–006 runner.')
@pytest.mark.live
@pytest.mark.parametrize('scenario', MERGE_CASE_PARAMETERS['search'])
def test_search_valid_case(scenario, merge_api, merge_parent, request, record_property):
    """POS-01: both APIs must return the selected child's correct details."""
    merge_api.observe = observe(request)
    fields = MERGE_CASE_CONFIG['detail_fields']
    parent_id = value(merge_parent, fields['id'])

    # 1. Choose a child that differs from the parent.
    child_details = merge_api.select(
        MERGE_CASE_CONFIG['child_filters'], exclude=[parent_id],
    )
    child = child_details[0]
    record_property('parent_case_id', parent_id)
    record_property('child_case_id', value(child, fields['id']))

    # 2. Search the same child in PHP and C#.
    results = {}
    for backend in MERGE_CASE_CONFIG['apis']:
        rows, _ = merge_api.search(backend, child, merge_parent)
        results[backend] = rows

    # 3. Compare the responses with each other and the case details.
    merge_api.compare(results, child_details)


@pytest.mark.skip(reason='Legacy POS/NEG workflow replaced by the configured MERGE_001–006 runner.')
@pytest.mark.live
@pytest.mark.parametrize('scenario,profile', MERGE_CASE_PARAMETERS['eligibility'],
                         ids=[f'{scenario}-{profile}' for scenario, profile in MERGE_CASE_PARAMETERS['eligibility']])
def test_merge_eligibility(scenario, profile, merge_api, merge_parent, request, record_property):
    """POS-02: check the configured eligible and ineligible examples."""
    try:
        test_case = merge_api.eligibility_profile(profile)
    except ConfigurationRequired as exc:
        pytest.skip(str(exc))
    merge_api.observe = observe(request)
    fields = MERGE_CASE_CONFIG['detail_fields']
    parent_id = value(merge_parent, fields['id'])
    case_numbers = test_case.get('case_numbers', [])
    expected_eligible = test_case['expected']
    strategy = MERGE_CASE_CONFIG['eligibility']['strategy']
    record_property('parent_case_id', parent_id)
    record_property('expected_eligible', expected_eligible)

    # An excluded case number may have no detail record. Check search directly.
    if case_numbers and not expected_eligible and strategy == 'membership':
        case_number = case_numbers[0]
        record_property('child_case_number', case_number)
        for backend in MERGE_CASE_CONFIG['apis']:
            rows, _ = merge_api.search_number(backend, case_number, merge_parent)
            if rows:
                pytest.fail(f'{backend}: known ineligible input was returned as a merge candidate')
        return
    # Existing cases are also checked against their original detail records.
    child_details = merge_api.select(
        test_case['detail_filters'],
        exclude=[parent_id],
        case_ids=test_case['case_ids'],
        case_numbers=case_numbers,
    )
    child = child_details[0]
    record_property('child_case_id', value(child, fields['id']))

    results = {}
    for backend in MERGE_CASE_CONFIG['apis']:
        rows, body = merge_api.search(backend, child, merge_parent)
        results[backend] = rows
        actual_eligible = merge_api.eligible(backend, rows, body)
        assert actual_eligible is expected_eligible, f'{backend}: unexpected merge eligibility'

    # With a flag-based API, ineligible cases still appear with a false flag.
    expected_present = expected_eligible or strategy == 'field'
    merge_api.compare(results, child_details, expected_present=expected_present)


@pytest.mark.skip(reason='Legacy POS/NEG workflow replaced by the configured MERGE_001–006 runner.')
@pytest.mark.live
@pytest.mark.parametrize('scenario', MERGE_CASE_PARAMETERS['merge'])
def test_merge_selected_data(scenario, merge_api, request, record_property):
    """POS-03–06 and VAL-01: merge independent pairs and verify artifacts."""
    merge_api.observe = observe(request)
    options = MERGE_CASE_SCENARIOS[scenario]['options']
    record_property('merge_options', options)

    # 1. Select and validate BOTH pairs before either API modifies UAT.
    try:
        reuse = MERGE_CASE_CONFIG['split_reuse']
        if reuse['enabled'] and scenario in reuse['before_merge_scenarios']:
            recovered = merge_api.recover_before_merge(scenario, options)
            record_property('pre_merge_split_recovery', recovered)
        pairs = merge_api.prepare_merge_pairs(scenario)
    except ConfigurationRequired as exc:
        record_property('selection_diagnostics', {
            backend: dict(reasons) for backend, reasons in merge_api.selection_diagnostics.items()
        })
        pytest.skip(str(exc))

    verify_worklist = MERGE_CASE_SCENARIOS[scenario].get('verify_parent_in_worklist', False)
    if verify_worklist:
        merge_api.verify_unassigned_parents([pair['parent_case_id'] for pair in pairs.values()])

    failures = []
    for backend, pair in pairs.items():
        parent_id = pair['parent_case_id']
        child_id = pair['child_case_id']
        record_property(f'{backend}_parent_case_id', parent_id)
        record_property(f'{backend}_child_case_id', child_id)
        record_property(f'{backend}_child_artifact_counts', {
            category: len(pair['child_before'].get(category, set()))
            for category in MERGE_CASE_CONFIG['merge_verification']['categories']})

        # 2. Submit one merge using this backend's independent pair.
        try:
            readiness = merge_api.verify_before_merge(backend, pair)
            record_property(f'{backend}_pre_merge_readiness', readiness)
            merge_api.merge(backend, parent_id, child_id, options)

            # 3. Check actual artifacts, disabled categories and child availability.
            changes = merge_api.verify_merge(
                parent_id, child_id,
                pair['parent_before'], pair['child_before'], options,
                **({'reject_duplicates': True}
                   if MERGE_CASE_SCENARIOS[scenario].get('reject_duplicates') else {}),
            )
            if verify_worklist:
                merge_api.verify_unassigned_parents([parent_id])
                record_property(f'{backend}_parent_in_unassigned_worklist', True)
            record_property(f'{backend}_merged_counts', changes)
            record_property(f'{backend}_category_coverage', {
                category: ('Not covered: child has no data' if not pair['child_before'].get(category)
                           else 'Verified against initial parent and child data')
                for category in MERGE_CASE_CONFIG['merge_verification']['categories']})
            reuse = MERGE_CASE_CONFIG['split_reuse']
            if reuse['enabled'] and scenario in reuse['scenarios'] and not options['delete']:
                record_property(f'{backend}_split_reuse_status', 'started')
                restored = merge_api.split_and_restore(backend, pair, options)
                record_property(f'{backend}_split_restored_pair', restored)
                record_property(f'{backend}_split_reuse_status', 'verified')
        except (AssertionError, RuntimeError) as exc:
            failures.append(f'{backend}: {exc}')
        # Each API must satisfy the same artifact-transfer rules. Random cases
        # can have different numbers of scans, reports or attachments.
    if failures:
        pytest.fail('\n'.join(failures))


@pytest.mark.skip(reason='Legacy POS/NEG workflow replaced by the configured MERGE_001–006 runner.')
@pytest.mark.live
@pytest.mark.parametrize('scenario,case_number', MERGE_CASE_PARAMETERS['negative_search'])
def test_search_nonexistent_case(scenario, case_number, merge_api, merge_parent, request):
    """NEG-01: each API must return empty data or a configured rejection."""
    merge_api.observe = observe(request)
    failures = []
    for backend in MERGE_CASE_CONFIG['apis']:
        try:
            response = merge_api.request(backend, 'GET',
                                        merge_api.search_path(backend, case_number, merge_parent))
            body = decode(response)
            contract = MERGE_CASE_CONFIG['response']
            if response.status_code in contract['statuses'] and value(body, contract['error_path']) == contract['error_value']:
                merge_api.check_response(backend, response, contract)
                rows = value(body, MERGE_CASE_CONFIG['search_rows_path'][backend])
                assert isinstance(rows, list) and not rows, f'{backend}: nonexistent case returned results'
            else:
                merge_api.check_rejection(backend, response)
        except (AssertionError, RuntimeError, ValueError):
            failures.append(f'{backend}: expected empty search results or a configured JSON rejection')
    if failures:
        pytest.fail('\n'.join(failures))


@pytest.mark.skip(reason='Legacy POS/NEG workflow replaced by the configured MERGE_001–006 runner.')
@pytest.mark.live
@pytest.mark.parametrize('scenario,variant', MERGE_CASE_PARAMETERS['negative_merge'],
                         ids=[f'{scenario}-{variant}' for scenario, variant in
                              MERGE_CASE_PARAMETERS['negative_merge']])
def test_invalid_merge_preserves_case_data(scenario, variant, merge_api, request, record_property):
    """NEG-02–04: reject invalid requests and independently check unchanged data."""
    merge_api.observe = observe(request)
    settings = MERGE_CASE_CONFIG['negative_inputs'][scenario]
    if scenario == 'NEG-02':
        merge_api.check_invalid_case_absent(settings['invalid_case_id'])
    pairs = merge_api.prepare_negative_cases()
    failures = []
    for backend, pair in pairs.items():
        parent_id, child_id = pair['parent_case_id'], pair['child_case_id']
        record_property(f'{backend}_parent_case_id', parent_id)
        record_property(f'{backend}_child_case_id', child_id)
        if scenario == 'NEG-02':
            if variant == 'parent':
                parent_id = settings['invalid_case_id']
            else:
                child_id = settings['invalid_case_id']
        elif scenario == 'NEG-04':
            child_id = parent_id
        payload = (copy.deepcopy(settings['payload']) if scenario == 'NEG-03' else
                   build_merge_payload(backend, [child_id], MERGE_CASE_CONFIG,
                                       options=MERGE_CASE_CONFIG['negative_options']))
        try:
            response = merge_api.negative_merge(backend, parent_id, payload, pair['before'])
            if scenario == 'NEG-04':
                record_property(f'{backend}_self_merge_http_status', response.status_code)
            merge_api.check_rejection(backend, response)
        except (AssertionError, RuntimeError) as exc:
            if scenario == 'NEG-04':
                failures.append(
                    f'{backend}: self-merge API defect for case {parent_id}: '
                    f'{exc}. Expected a validation rejection; fix the backend validation.')
            else:
                failures.append(f'{backend}: {exc}')
        finally:
            # Still check for side effects after an unexpected success/timeout.
            for case_id, before in pair['before'].items():
                try:
                    after = merge_api.case_state(case_id)
                    if after != before:
                        failures.append(f'{backend}: case {case_id} changed after an invalid merge request')
                except (AssertionError, RuntimeError) as exc:
                    failures.append(f'{backend}: cannot verify case {case_id} remained unchanged: {exc}')
    if failures:
        pytest.fail('\n'.join(failures))


# Offline checks below use mock responses and never call UAT.

@pytest.fixture
def offline_api(monkeypatch):
    """Create a client with a fake token and mocked HTTP session."""
    config = copy.deepcopy(MERGE_CASE_CONFIG)
    config['merge_verification']['prior_studies']['enabled'] = False
    # Offline checks must not depend on the tester's live case selections.
    config['random_merge_selection']['enabled'] = True
    for pairs in config['merge_pairs'].values():
        for pair in pairs.values():
            pair['parent_case_id'] = None
            pair['child_case_id'] = None
    monkeypatch.setenv(config['token_env'], 'offline-secret')
    return MergeCaseAPI(Mock(spec=requests.Session), config)


def mock_response(body, status=200):
    result = Mock(status_code=status, headers={'Content-Type': 'application/json'})
    result.url = 'https://example.test/api'
    result.request.method = 'GET'
    result.request.body = None
    result.request.headers = {}
    result.json.return_value = body
    return result


def test_logged_in_session_token_and_user_headers_override_env_token(offline_api):
    session = Mock(spec=requests.Session)
    session.request.return_value = mock_response({'response': {'error': 0}})
    login = {'token': 'fresh-login-token', 'user_id': 320, 'role': 'rad_tech'}
    client = MergeCaseAPI(session, offline_api.config, token=login['token'], user=login)
    client.get('php', '/example')
    headers = session.request.call_args.kwargs['headers']
    assert headers['Authorization'] == 'Bearer fresh-login-token'
    assert headers['session-user-id'] == '320'
    assert headers['session-user-role'] == 'rad_tech'


@pytest.mark.parametrize('correct_account', [True, False])
def test_second_opinion_login_validates_account_and_closes_browser(monkeypatch, correct_account):
    import playwright.sync_api

    config = copy.deepcopy(MERGE_CASE_CONFIG)
    settings = config['authentication']
    monkeypatch.setenv(settings['username_env'], 'offline@example.test')
    monkeypatch.setenv(settings['password_env'], 'offline-password')
    monkeypatch.setenv(settings['login_url_env'], 'https://example.test/login')
    driver = Mock()
    browser = driver.chromium.launch.return_value
    page = browser.new_page.return_value
    page.evaluate.side_effect = [
        {'user_id': config['center_id'] if correct_account else -1,
         'email': 'offline@example.test', 'role': 'rad_tech'},
        'fresh-login-token',
    ]
    monkeypatch.setattr(playwright.sync_api, 'sync_playwright', lambda: nullcontext(driver))
    if correct_account:
        login = login_second_opinion(config)
        assert login['token'] == 'fresh-login-token'
        page.locator(settings['password_selector']).fill.assert_called_with('offline-password')
    else:
        with pytest.raises(RuntimeError, match='Second Opinion login failed'):
            login_second_opinion(config)
    browser.close.assert_called_once()


def test_sse_metadata_and_done_do_not_lose_worklist_rows(offline_api):
    event = Mock(status_code=200, headers={'Content-Type': 'text/event-stream'}, text=(
        ': heartbeat\n\ndata: {"content": [{"case_id": 1, "case_number": 10}],\n'
        'data: "response": {"error": 0}}\n\ndata: {"total": 1}\n\ndata: [DONE]\n\n'))
    offline_api.session.request.return_value = event
    assert offline_api.candidates() == [{'case_id': 1, 'case_number': 10}]
    assert len(decode(event)) == 2


@pytest.mark.parametrize('body,status', [
    ({'response': {'error': 1}, 'Casedetail': []}, 200),
    ({'response': {'error': 0}}, 302),
    ({'Casedetail': []}, 200),
])
def test_http_success_does_not_hide_application_or_auth_errors(offline_api, body, status):
    offline_api.session.request.return_value = mock_response(body, status)
    with pytest.raises(AssertionError):
        offline_api.get('php', '/search')


def test_transport_exception_does_not_expose_token_or_url(offline_api):
    offline_api.session.request.side_effect = requests.ConnectionError('https://host/?token=offline-secret')
    with pytest.raises(RuntimeError) as caught:
        offline_api.get('php', '/search')
    assert 'offline-secret' not in str(caught.value)
    assert caught.value.__suppress_context__


def test_search_uses_parent_case_number_and_environment_base(offline_api, monkeypatch):
    monkeypatch.setenv(offline_api.config['apis']['csharp']['base_url_env'], 'https://example.test/api/v2')
    offline_api.session.request.return_value = mock_response({'response': {'error': 0}, 'Casedetail': []})
    offline_api.search_number('csharp', '7045069447', {'case_id': 5, 'case_number': 50})
    args, kwargs = offline_api.session.request.call_args
    center_id = offline_api.config['center_id']
    assert args == ('GET', f'https://example.test/api/v2/ost/merge_case_from_backend/7045069447/50/5/{center_id}')
    assert kwargs['allow_redirects'] is False
    assert kwargs['headers']['Authorization'] == 'Bearer offline-secret'


def sample_case_details():
    return [{'case_id': 12, 'case_number': 120, 'study_id': 8, 'study_instance_id': 'uid'}]


def sample_search_row():
    return {'id': '12', 'number': '120', 'study': '8', 'study_uid': 'uid', 'status': 'unassigned'}


def test_parity_normalizes_numeric_ids_and_study_order(offline_api):
    offline_api.compare({'php': [sample_search_row()], 'csharp': [{**sample_search_row(), 'id': 12}]}, sample_case_details())


@pytest.mark.parametrize('kind', ['both_empty', 'wrong_case', 'missing_study', 'changed_field', 'duplicate'])
def test_parity_rejects_false_matches_without_printing_patient_data(offline_api, kind):
    php, csharp = [sample_search_row()], [sample_search_row()]
    if kind == 'both_empty':
        php, csharp = [], []
    elif kind == 'wrong_case':
        php[0]['id'] = '999'
    elif kind == 'missing_study':
        csharp = []
    elif kind == 'changed_field':
        csharp[0]['patient_name'] = 'private-patient-data'
        php[0]['patient_name'] = 'other-private-data'
    elif kind == 'duplicate':
        php *= 2
    with pytest.raises(AssertionError) as caught:
        offline_api.compare({'php': php, 'csharp': csharp}, sample_case_details())
    assert 'private' not in str(caught.value)


def test_known_eligibility_oracle_is_required(offline_api):
    offline_api.config['eligibility']['profiles']['eligible'] = {'case_ids': [], 'case_numbers': [], 'detail_filters': {}}
    with pytest.raises(ConfigurationRequired):
        offline_api.eligibility_profile('eligible')


def test_string_false_eligibility_is_not_truthy(offline_api):
    offline_api.config['eligibility'].update(strategy='field', field={'php': 'can_merge', 'csharp': 'can_merge'})
    body = {'Casedetail': [{'can_merge': 'false'}]}
    assert offline_api.eligible('php', [sample_search_row()], body) is False
    body['Casedetail'][0]['can_merge'] = 'maybe'
    with pytest.raises(AssertionError, match='undocumented'):
        offline_api.eligible('php', [sample_search_row()], body)


def test_candidate_selection_excludes_parent_and_checks_detail_filters(offline_api):
    offline_api.pool = [{'case_id': 1, 'case_number': 10}, {'case_id': 2, 'case_number': 20}]
    offline_api.detail = Mock(return_value=[{'case_id': 2, 'case_number': 20, 'case_status': 'unassigned'}])
    chosen = offline_api.select({'case_status': 'unassigned'}, exclude_numbers=[10])
    assert chosen[0]['case_id'] == 2
    offline_api.detail.assert_called_once_with(2)


def test_php_and_csharp_payloads_preserve_same_merge_intent():
    php = build_merge_payload('php', [42])['MergeCaseInfo'][0]
    csharp = build_merge_payload('csharp', [42])['mergeCaseInfo'][0]
    assert php == {'CaseId': '42', 'Scan': 'true', 'Attachment': 'true', 'Report': 'true',
                   'Collaboration': 'true', 'Delete': 'false'}
    assert csharp == {'caseId': 42, 'scan': True, 'attachment': True, 'report': True,
                      'collaboration': True, 'delete': False}


@pytest.mark.parametrize('scenario', MERGE_CASE_PARAMETERS['merge'])
def test_merge_verification_checks_selected_categories(scenario):
    options = MERGE_CASE_SCENARIOS[scenario]['options']
    parent = {}
    child = {}
    after = {}
    for category in MERGE_CASE_CONFIG['merge_verification']['categories']:
        parent[category] = {'original'}
        child[category] = {'from-child'}
        after[category] = {'original', 'from-child'} if options[category] else {'original'}

    changes = check_parent_artifacts(parent, child, after, options)
    for category in parent:
        assert changes[category] == int(options[category])


@pytest.mark.parametrize('mistake', ['missing_transfer', 'lost_parent_data', 'disabled_transferred'])
def test_merge_verification_rejects_incorrect_final_data(mistake):
    parent = {'scan': {'original'}, 'report': {'parent-report'}}
    child = {'scan': {'new'}, 'report': {'child-report'}}
    after = {'scan': {'original', 'new'}, 'report': {'parent-report'}}
    if mistake == 'missing_transfer':
        after['scan'] = {'original'}
    elif mistake == 'lost_parent_data':
        after['scan'] = {'new'}
    else:
        after['report'].add('child-report')
    with pytest.raises(AssertionError):
        check_parent_artifacts(parent, child, after, {'scan': True, 'report': False})


def test_report_copied_as_attachment_counts_as_report_not_extra_attachment():
    parent = {'attachment': {'old-file'}, 'report': set()}
    child = {'attachment': {'child-file'}, 'report': {'report-pdf-hash'}}
    after = {
        'attachment': {'old-file', 'child-file', 'copied-report'}, 'report': set(),
        '_attachment_pdf_hashes': {'copied-report': 'report-pdf-hash'},
    }
    changes = check_parent_artifacts(parent, child, after, {'attachment': True, 'report': True})
    assert changes == {'attachment': 1, 'report': 1}


def test_disabled_report_cannot_be_hidden_as_an_attachment():
    parent = {'attachment': {'old-file'}, 'report': set()}
    child = {'attachment': {'child-file'}, 'report': {'report-pdf-hash'}}
    after = {
        'attachment': {'old-file', 'child-file', 'copied-report'}, 'report': set(),
        '_attachment_pdf_hashes': {'copied-report': 'report-pdf-hash'},
    }
    with pytest.raises(AssertionError, match='attachment: parent artifacts differ'):
        check_parent_artifacts(parent, child, after, {'attachment': True, 'report': False})


def test_unrelated_pdf_attachment_does_not_prove_report_transfer():
    parent = {'attachment': set(), 'report': set()}
    child = {'attachment': {'child-file'}, 'report': {'expected-report-hash'}}
    after = {
        'attachment': {'child-file'}, 'report': set(),
        '_attachment_pdf_hashes': {'child-file': 'different-pdf-hash'},
    }
    with pytest.raises(AssertionError, match='report: parent artifacts differ'):
        check_parent_artifacts(parent, child, after, {'attachment': True, 'report': True})


def test_missing_artifact_contract_blocks_merge_before_requests(offline_api):
    offline_api.config['merge_verification']['categories']['report']['fields'] = []
    with pytest.raises(ConfigurationRequired, match='categories.report'):
        offline_api.merge_inputs('POS-03')
    offline_api.session.request.assert_not_called()


def test_default_merge_category_mappings_are_complete(offline_api):
    offline_api.config['merge_pairs']['POS-03'] = {
        'php': {'parent_case_id': 1001, 'child_case_id': 1002},
        'csharp': {'parent_case_id': 1003, 'child_case_id': 1004},
    }
    pairs = offline_api.merge_inputs('POS-03')
    assert set(pairs) == set(MERGE_CASE_CONFIG['apis'])
    offline_api.session.request.assert_not_called()


def test_attachment_without_optional_name_is_valid(offline_api):
    probe = offline_api.config['merge_verification']['categories']['attachment']
    offline_api.config['merge_verification']['categories'] = {'attachment': probe}
    offline_api.session.request.return_value = mock_response({
        'content': [{'other_attachments': [{'url': 'https://files.example.test/image.jpg'}]}],
        'response': {'error': 0},
    })
    assert len(offline_api.snapshot(1)['attachment']) == 1


def test_scan_snapshot_includes_studies_merged_as_priors(offline_api):
    settings = offline_api.config['merge_verification']
    settings['prior_studies']['enabled'] = True
    settings['categories'] = {'scan': settings['categories']['scan']}
    detail = {'content': [{'study_instance_id': 'primary', 'description': 'primary', 'modality': 'CT'}]}
    priors = {'content': [{'priors': [
        {'study_instance_id': 'merged-child', 'description': 'child', 'modality': 'MR'},
    ]}]}
    offline_api.get = Mock(side_effect=lambda backend, path, params=None:
                           priors if '/priors/' in path else detail)
    snapshot = offline_api.snapshot(1)
    assert len(snapshot['scan']) == 2
    offline_api.get.assert_any_call('php', '/case/priors/1', {'user_id': 320})


def test_both_backends_run_when_php_verification_fails():
    client = Mock()
    client.prepare_merge_pairs.return_value = {
        'php': {'parent_case_id': 1, 'child_case_id': 2, 'parent_before': {}, 'child_before': {}},
        'csharp': {'parent_case_id': 3, 'child_case_id': 4, 'parent_before': {}, 'child_before': {}},
    }
    client.verify_merge.side_effect = [AssertionError('scan check failed'), {'scan': 1}]
    with pytest.raises(pytest.fail.Exception, match='php: scan check failed'):
        test_merge_selected_data('POS-03', client, Mock(), Mock())
    assert client.merge.call_count == 2
    assert client.verify_merge.call_count == 2


def test_random_selection_rejects_invalid_report_before_merge(offline_api):
    parents = [{'case_id': n, 'case_number': n} for n in (1, 2)]
    children = [{'case_id': n, 'case_number': n} for n in (3, 4, 5)]
    offline_api.candidates = Mock(side_effect=lambda child=False: children if child else parents)
    offline_api.rng.choice = Mock(side_effect=[1, 3, 1, 4, 2, 5])
    offline_api.detail = Mock(side_effect=lambda case_id: [{
        'case_id': case_id, 'case_number': case_id, 'study_instance_id': f'uid-{case_id}',
        'case_status': offline_api.config['merge_child_filters']['case_status'] if case_id >= 3 else 'unassigned',
    }])
    offline_api.search = Mock(return_value=([sample_search_row()], {}))
    offline_api.compare = Mock()
    offline_api.eligible = Mock(return_value=True)

    def snapshot(case_id, require_data=False):
        if case_id == 3:
            raise ReportUnavailable('Report link did not return a PDF')
        return {'scan': {str(case_id)}, 'report': {str(case_id)}}

    offline_api.snapshot = Mock(side_effect=snapshot)
    pairs = offline_api.prepare_merge_pairs('POS-03')
    assert pairs['php']['child_case_id'] == 4
    assert pairs['csharp']['child_case_id'] == 5
    assert '3' in offline_api.rejected_merge_children
    offline_api.session.request.assert_not_called()


def test_report_snapshot_compares_pdf_content_when_links_change(offline_api):
    probe = offline_api.config['merge_verification']['categories']['report']
    offline_api.config['merge_verification']['categories'] = {'report': probe}
    pdf = Mock(status_code=200, content=b'%PDF-1.4\nreport content')
    current_report = {'content': [{
        'report_link': 'https://files.example.test/current.pdf', 'case_documents': None,
    }], 'response': {'error': 0}}
    merged_report = {'content': [{
        'report_link': '',
        'case_documents': [{'pdf_link': 'https://files.example.test/copied.pdf'}],
    }], 'response': {'error': 0}}
    offline_api.session.request.side_effect = [
        mock_response(current_report), pdf, mock_response(merged_report), pdf,
    ]
    before = offline_api.snapshot(10)
    after = offline_api.snapshot(11)
    assert len(before['report']) == 1
    assert before == after


def test_report_snapshot_handles_empty_reports_and_attachment_only_documents(offline_api):
    probe = offline_api.config['merge_verification']['categories']['report']
    offline_api.config['merge_verification']['categories'] = {'report': probe}
    offline_api.session.request.return_value = mock_response({
        'content': [{'report_link': '', 'case_documents': [
            {'other_attachments': [{'url': 'not-a-report'}]},
        ]}], 'response': {'error': 0},
    })
    assert offline_api.snapshot(10)['report'] == set()
    assert offline_api.session.request.call_count == 1


@pytest.mark.parametrize('external', [True, False])
def test_report_pdf_download_uses_api_proxy_without_sending_token_to_file_host(offline_api, external):
    api = offline_api.config['apis'][offline_api.config['read_backend']]
    base_url = os.getenv(api['base_url_env'], 'https://example.test').rstrip('/')
    url = 'https://files.example.test/report.pdf' if external else base_url + '/report.pdf'
    monkey_response = Mock(status_code=200, content=b'%PDF-1.4\nexample')
    offline_api.session.request.return_value = monkey_response
    checksum = offline_api.report_checksum(url)
    assert len(checksum) == 64
    args = offline_api.session.request.call_args.args
    kwargs = offline_api.session.request.call_args.kwargs
    assert args == ('POST', base_url + '/getfilecontent')
    assert kwargs['json'] == {'fileurl': url}
    assert kwargs['headers']['Authorization'] == 'Bearer offline-secret'
    assert kwargs['headers']['id'] == '320'
    assert kwargs['allow_redirects'] is False


def test_report_download_rejects_html_login_page(offline_api):
    offline_api.session.request.return_value = Mock(status_code=200, content=b'<html>Login</html>')
    with pytest.raises(AssertionError, match='did not return a PDF'):
        offline_api.report_checksum('https://files.example.test/report.pdf')


def test_report_snapshot_detects_content_changed_at_same_link(offline_api):
    probe = offline_api.config['merge_verification']['categories']['report']
    offline_api.config['merge_verification']['categories'] = {'report': probe}
    detail = mock_response({'content': [{
        'report_link': 'https://files.example.test/report.pdf', 'case_documents': None,
    }], 'response': {'error': 0}})
    offline_api.session.request.side_effect = [
        detail, Mock(status_code=200, content=b'%PDF-1.4\noriginal'),
        detail, Mock(status_code=200, content=b'%PDF-1.4\nchanged'),
    ]
    assert offline_api.snapshot(10) != offline_api.snapshot(10)


def configure_offline_merge(offline_api):
    """Synthetic contract and IDs used only by offline tests."""
    categories = offline_api.config['merge_verification']['categories']
    for category in ('report',):
        categories[category].update(path='/example/{case_id}', fields=['id'])
    offline_api.config['merge_pairs']['POS-03'] = {
        'php': {'parent_case_id': 1, 'child_case_id': 2},
        'csharp': {'parent_case_id': 3, 'child_case_id': 4},
    }


def test_missing_disposable_pair_blocks_merge_before_requests(offline_api):
    configure_offline_merge(offline_api)
    offline_api.config['random_merge_selection']['enabled'] = False
    offline_api.config['merge_pairs']['POS-03']['csharp']['child_case_id'] = None
    with pytest.raises(ConfigurationRequired, match='fresh disposable'):
        offline_api.merge_inputs('POS-03')
    offline_api.session.request.assert_not_called()


def test_shared_database_pairs_cannot_reuse_case_ids(offline_api):
    configure_offline_merge(offline_api)
    offline_api.config['merge_pairs']['POS-03']['csharp']['parent_case_id'] = 1
    with pytest.raises(AssertionError, match='distinct IDs'):
        offline_api.merge_inputs('POS-03')
    offline_api.session.request.assert_not_called()


def test_random_merge_pairs_are_distinct_and_reserve_search_examples(offline_api):
    configure_offline_merge(offline_api)
    offline_api.config['merge_pairs']['POS-03'] = {
        'php': {'parent_case_id': None, 'child_case_id': None},
        'csharp': {'parent_case_id': None, 'child_case_id': None},
    }
    pool = [{'case_id': number, 'case_number': number} for number in range(100, 110)]
    children = [{'case_id': number, 'case_number': number} for number in range(110, 120)]
    reserved_number = offline_api.config['eligibility']['profiles']['eligible']['case_numbers'][0]
    children.append({'case_id': 120, 'case_number': reserved_number})
    offline_api.candidates = Mock(side_effect=lambda child=False: children if child else pool)
    offline_api.detail = Mock(side_effect=lambda case_id: [{
        'case_id': case_id, 'case_number': case_id, 'study_instance_id': f'uid-{case_id}',
        'case_status': offline_api.config['merge_child_filters']['case_status'] if case_id >= 110 else 'unassigned',
    }])
    offline_api.search = Mock(return_value=([sample_search_row()], {}))
    offline_api.eligible = Mock(return_value=True)
    offline_api.compare = Mock()
    categories = offline_api.config['merge_verification']['categories']
    offline_api.snapshot = Mock(side_effect=lambda case_id, require_data=False: {
        category: {f'{case_id}-{category}'} for category in categories
    })

    selected = []
    for scenario in ('POS-03', 'POS-04'):
        pairs = offline_api.prepare_merge_pairs(scenario)
        for pair in pairs.values():
            assert pair['parent_case_id'] < 110
            assert pair['child_case_id'] >= 110
            selected.extend([pair['parent_case_id'], pair['child_case_id']])
    assert len(selected) == 8
    assert len(set(selected)) == 8
    assert 120 not in selected
    offline_api.session.request.assert_not_called()


def test_merge_does_not_start_if_both_pairs_cannot_be_prepared():
    client = Mock()
    client.selection_diagnostics = {}
    client.prepare_merge_pairs.side_effect = ConfigurationRequired('No eligible second pair')
    with pytest.raises(pytest.skip.Exception):
        test_merge_selected_data('POS-03', client, Mock(), Mock())
    client.merge.assert_not_called()


@pytest.mark.parametrize('backend', MERGE_CASE_CONFIG['apis'])
def test_merge_post_uses_scenario_options_and_prevents_reuse(offline_api, backend):
    pair = configure_pre_merge_readiness(offline_api)
    pair['reused_split'] = False
    offline_api.verify_before_merge(backend, pair)
    offline_api.session.request.return_value = mock_response({'response': {'error': 0}})
    options = MERGE_CASE_SCENARIOS['POS-06']['options']
    offline_api.merge(backend, 1, 2, options)
    args, kwargs = offline_api.session.request.call_args
    assert args[0] == 'POST'
    assert args[1].endswith('/case/merge/1')
    assert kwargs['json'] == build_merge_payload(backend, [2], offline_api.config, options=options)
    with pytest.raises(AssertionError, match='already used'):
        offline_api.merge(backend, 1, 2, options)
    assert offline_api.session.request.call_count == 1


def test_uncertain_merge_is_not_retried(offline_api):
    pair = configure_pre_merge_readiness(offline_api)
    pair['reused_split'] = False
    offline_api.verify_before_merge('php', pair)
    offline_api.session.request.side_effect = requests.Timeout('private transport detail')
    options = MERGE_CASE_SCENARIOS['POS-05']['options']
    with pytest.raises(RuntimeError, match='inspect case state'):
        offline_api.merge('php', 1, 2, options)
    with pytest.raises(AssertionError, match='already used'):
        offline_api.merge('php', 1, 2, options)
    assert offline_api.session.request.call_count == 1


@pytest.mark.parametrize('body', [
    {'response': {'error': 0}, 'content': []},
    {'response': {'error': 1}, 'content': [{'case_id': 2}]},
])
def test_delete_requires_application_error_and_empty_details(offline_api, body):
    offline_api.session.request.return_value = mock_response(body)
    with pytest.raises(AssertionError, match='Deleted child contract mismatch'):
        offline_api.check_deleted(2)


def test_verify_merge_waits_for_artifacts_and_checks_retained_child(offline_api):
    offline_api.config['merge_verification'].update(wait_seconds=1, poll_seconds=0)
    offline_api.detail = Mock()
    offline_api.snapshot = Mock(side_effect=[{'scan': {'old'}}, {'scan': {'old', 'new'}}])
    changes = offline_api.verify_merge(
        1, 2, {'scan': {'old'}}, {'scan': {'new'}}, {'scan': True, 'delete': False},
    )
    assert changes == {'scan': 1}
    assert offline_api.snapshot.call_count == 2
    offline_api.detail.assert_any_call(2)
    offline_api.session.request.assert_not_called()


def test_disabled_child_category_must_remain_unchanged(offline_api):
    offline_api.config['merge_verification']['wait_seconds'] = 0
    offline_api.detail = Mock()
    offline_api.snapshot = Mock(side_effect=[{'report': {'parent'}}, {'report': set()}])
    with pytest.raises(AssertionError, match='disabled child data changed'):
        offline_api.verify_merge(
            1, 2, {'report': {'parent'}}, {'report': {'child'}},
            {'report': False, 'delete': False},
        )


@pytest.mark.parametrize('backend', MERGE_CASE_CONFIG['apis'])
@pytest.mark.parametrize('body,status,accepted', [
    ({'response': {'error': 1}}, 200, True),
    ({'message': 'Invalid request'}, 422, True),
    ({'response': {'error': 0}}, 200, False),
    ({'response': {'error': 0}}, 400, False),
    ({'response': {'error': 1}}, 401, False),
    ({'response': {'error': 1}}, 403, False),
    ({'response': {'error': 1}}, 302, False),
    ({'response': {'error': 1}}, 500, False),
    ({}, 200, False),
])
def test_negative_response_requires_actual_rejection(offline_api, backend, body, status, accepted):
    response = mock_response(body, status)
    if accepted:
        assert offline_api.check_rejection(backend, response) == body
    else:
        with pytest.raises(AssertionError):
            offline_api.check_rejection(backend, response)


@pytest.mark.parametrize('body,status,absent', [
    ({'response': {'error': 1}, 'content': []}, 200, True),
    ({}, 404, True),
    ({'response': {'error': 0}, 'content': [{'case_id': 9}]}, 200, False),
    ({'response': {'error': 1}, 'content': [{'case_id': 9}]}, 200, False),
    ({'response': {'error': 1}, 'content': []}, 403, False),
])
def test_invalid_id_must_be_confirmed_absent_before_mutation(offline_api, body, status, absent):
    offline_api.session.request.return_value = mock_response(body, status)
    if absent:
        offline_api.check_invalid_case_absent(9)
    else:
        with pytest.raises(AssertionError):
            offline_api.check_invalid_case_absent(9)
    assert offline_api.session.request.call_args.args[0] == 'GET'


@pytest.mark.parametrize('scenario,variant', MERGE_CASE_PARAMETERS['negative_merge'])
def test_negative_live_flow_checks_every_guarded_case_even_after_unexpected_success(scenario, variant):
    client = Mock()
    client.prepare_negative_cases.return_value = {
        'php': {'parent_case_id': 1, 'child_case_id': 2, 'before': {1: 'before', 2: 'before'}},
        'csharp': {'parent_case_id': 3, 'child_case_id': 4, 'before': {3: 'before', 4: 'before'}},
    }
    client.check_rejection.side_effect = [AssertionError('request was not rejected'), None]
    client.case_state.return_value = 'before'
    with pytest.raises(pytest.fail.Exception, match='request was not rejected'):
        test_invalid_merge_preserves_case_data(scenario, variant, client, Mock(), Mock())
    assert client.negative_merge.call_count == 2
    assert client.case_state.call_count == 4
    for call in client.negative_merge.call_args_list:
        backend, parent, payload, _ = call.args
        if scenario == 'NEG-03':
            assert payload == MERGE_CASE_CONFIG['negative_inputs'][scenario]['payload']
        else:
            api = MERGE_CASE_CONFIG['apis'][backend]
            child = payload[api['payload_root']][0][api['payload_fields']['case_id']]
            if scenario == 'NEG-04':
                assert str(parent) == str(child)
            elif variant == 'parent':
                assert parent == MERGE_CASE_CONFIG['negative_inputs'][scenario]['invalid_case_id']
            else:
                assert str(child) == str(MERGE_CASE_CONFIG['negative_inputs'][scenario]['invalid_case_id'])


def test_rejected_merge_still_fails_if_case_data_changed():
    client = Mock()
    client.prepare_negative_cases.return_value = {
        'php': {'parent_case_id': 1, 'child_case_id': 2, 'before': {1: 'before', 2: 'before'}},
    }
    client.case_state.side_effect = ['changed', 'before']
    with pytest.raises(pytest.fail.Exception, match='changed after an invalid merge'):
        test_invalid_merge_preserves_case_data('NEG-03', 'missing_data', client, Mock(), Mock())


def test_negative_mutation_timeout_is_not_retried(offline_api):
    offline_api.session.request.side_effect = requests.Timeout('private detail')
    with pytest.raises(RuntimeError):
        offline_api.negative_merge('php', 1, {}, [1, 2])
    with pytest.raises(AssertionError, match='already used'):
        offline_api.negative_merge('php', 1, {}, [1, 2])
    assert offline_api.session.request.call_count == 1


@pytest.mark.parametrize('backend', MERGE_CASE_CONFIG['apis'])
def test_negative_self_merge_reaches_server_for_validation(offline_api, backend):
    payload = build_merge_payload(backend, [1], offline_api.config)
    offline_api.negative_merge(backend, 1, payload, [1])
    args, kwargs = offline_api.session.request.call_args
    assert args[0] == 'POST'
    assert args[1].endswith('/case/merge/1')
    assert kwargs['json'] == payload


def test_val01_detects_duplicate_records_that_sets_would_hide(offline_api):
    probe = offline_api.config['merge_verification']['categories']['attachment']
    offline_api.config['merge_verification']['categories'] = {'attachment': probe}
    item = {'url': 'https://files.example.test/image.jpg'}
    offline_api.session.request.return_value = mock_response({
        'content': [{'other_attachments': [item, item]}], 'response': {'error': 0},
    })
    after = offline_api.snapshot(1)
    assert len(after['attachment']) == 1
    assert after['_duplicates']['attachment']
    offline_api.detail = Mock()
    offline_api.snapshot = Mock(return_value=after)
    offline_api.config['merge_verification']['wait_seconds'] = 0
    with pytest.raises(AssertionError, match='duplicate artifact'):
        offline_api.verify_merge(1, 2, {'attachment': set()}, {'attachment': after['attachment']},
                                 {'attachment': True, 'delete': False}, reject_duplicates=True)


def test_val01_runs_artifact_verification_with_duplicate_detection():
    client = Mock()
    client.prepare_merge_pairs.return_value = {
        'php': {'parent_case_id': 1, 'child_case_id': 2, 'parent_before': {}, 'child_before': {}},
    }
    test_merge_selected_data('VAL-01', client, Mock(), Mock())
    assert client.verify_merge.call_args.kwargs == {'reject_duplicates': True}


@pytest.mark.parametrize('body,status,passes', [
    ({'response': {'error': 0}, 'Casedetail': []}, 200, True),
    ({'response': {'error': 1}}, 200, True),
    ({'message': 'Invalid case number'}, 422, True),
    ({'response': {'error': 0}, 'Casedetail': [{'CaseId': 12}]}, 200, False),
    ({'response': {'error': 1}}, 500, False),
])
def test_negative_search_requires_empty_results_or_validation(offline_api, body, status, passes):
    offline_api.session.request.return_value = mock_response(body, status)
    parent = {'case_number': 50}
    number = MERGE_CASE_CONFIG['negative_inputs']['NEG-01']['case_numbers'][0]
    if passes:
        test_search_nonexistent_case('NEG-01', number, offline_api, parent, Mock())
    else:
        with pytest.raises(pytest.fail.Exception):
            test_search_nonexistent_case('NEG-01', number, offline_api, parent, Mock())
    assert offline_api.session.request.call_count == len(MERGE_CASE_CONFIG['apis'])


def test_negative_cases_are_distinct_and_search_examples_are_reserved(offline_api):
    pool = [{'case_id': number, 'case_number': number} for number in range(1, 15)]
    pool.append({'case_id': 99, 'case_number':
                 offline_api.config['eligibility']['profiles']['eligible']['case_numbers'][0]})
    offline_api.pool = pool
    offline_api.detail = Mock(side_effect=lambda case_id: [{
        'case_id': case_id, 'case_number': case_id, 'case_status': 'unassigned',
    }])
    offline_api.case_state = Mock(return_value={'artifacts': {}, 'details': []})
    chosen = []
    for _ in range(2):
        pairs = offline_api.prepare_negative_cases()
        for pair in pairs.values():
            chosen.extend([pair['parent_case_id'], pair['child_case_id']])
            assert set(pair['before']) == {pair['parent_case_id'], pair['child_case_id']}
    assert len(chosen) == len(set(chosen)) == 8
    assert 99 not in chosen
    offline_api.session.request.assert_not_called()


@pytest.mark.parametrize('listed,status,passes', [
    (True, 'unassigned', True),
    (False, 'unassigned', False),
    (True, 'completed', False),
])
def test_parent_worklist_verification_refreshes_and_checks_selected_id(offline_api, listed, status, passes):
    # The cached row must not hide a parent removed from the live worklist.
    offline_api.pool = [{'case_id': 1, 'case_number': 10}]
    worklist = {'content': [{'case_id': 1 if listed else 2, 'case_number': 10}],
                'response': {'error': 0}}
    detail = {'content': [{'case_id': 1, 'img_center_id': offline_api.config['center_id'],
                           'case_status': status}], 'response': {'error': 0}}
    offline_api.session.request.side_effect = [mock_response(worklist), mock_response(detail)]
    if passes:
        offline_api.verify_unassigned_parents([1])
    else:
        with pytest.raises(AssertionError, match='Parent 1'):
            offline_api.verify_unassigned_parents([1])
    first = offline_api.session.request.call_args_list[0]
    assert first.args[0] == 'GET'
    assert first.args[1].endswith(offline_api.config['worklist_path'].format(
        center_id=offline_api.config['center_id']))


def test_val01_checks_same_selected_parent_before_and_after_merge():
    client = Mock()
    client.prepare_merge_pairs.return_value = {
        'php': {'parent_case_id': 1, 'child_case_id': 2, 'parent_before': {}, 'child_before': {}},
        'csharp': {'parent_case_id': 3, 'child_case_id': 4, 'parent_before': {}, 'child_before': {}},
    }
    test_merge_selected_data('VAL-01', client, Mock(), Mock())
    assert [call.args[0] for call in client.verify_unassigned_parents.call_args_list] == [[1, 3], [1], [3]]
    methods = [call[0] for call in client.mock_calls]
    assert methods.index('verify_unassigned_parents') < methods.index('merge')


def test_val01_blocks_merge_if_selected_parent_is_not_unassigned():
    client = Mock()
    client.prepare_merge_pairs.return_value = {
        'php': {'parent_case_id': 1, 'child_case_id': 2, 'parent_before': {}, 'child_before': {}},
    }
    client.verify_unassigned_parents.side_effect = AssertionError('Parent 1 is missing from the unassigned worklist')
    with pytest.raises(AssertionError, match='missing from the unassigned worklist'):
        test_merge_selected_data('VAL-01', client, Mock(), Mock())
    client.merge.assert_not_called()


def configure_selection_probe(offline_api, attempts):
    offline_api.config['random_merge_selection']['max_pair_attempts'] = attempts
    parents = [{'case_id': case_id, 'case_number': case_id} for case_id in (1, 2)]
    children = [{'case_id': case_id, 'case_number': case_id} for case_id in (3, 4)]
    offline_api.candidates = Mock(side_effect=lambda child=False: children if child else parents)
    offline_api.detail = Mock(side_effect=lambda case_id: [{
        'case_id': case_id, 'case_number': case_id, 'study_instance_id': f'uid-{case_id}',
        'case_status': offline_api.config['merge_child_filters']['case_status'] if case_id in (3, 4) else 'unassigned',
    }])
    offline_api.compare = Mock()
    offline_api.eligible = Mock(return_value=True)


def test_selection_reports_missing_category_and_sends_no_merge(offline_api):
    configure_selection_probe(offline_api, 2)
    offline_api.rng.choice = Mock(side_effect=[1, 3, 2, 4])
    offline_api.search = Mock(return_value=([sample_search_row()], {}))
    offline_api.snapshot = Mock(side_effect=MergeDataUnavailable('Child has no report data'))
    with pytest.raises(ConfigurationRequired, match='Child has no report data: 2'):
        offline_api.prepare_merge_pairs('VAL-01')
    assert offline_api.selection_diagnostics['php']['Child has no report data'] == 2
    offline_api.session.request.assert_not_called()


def test_selection_never_retries_same_ineligible_pair(offline_api):
    configure_selection_probe(offline_api, 4)
    offline_api.rng.choice = Mock(side_effect=[1, 3, 1, 4, 2, 3, 2, 4])
    offline_api.search = Mock(return_value=([], {}))
    with pytest.raises(ConfigurationRequired, match='child excluded by merge search: 4'):
        offline_api.prepare_merge_pairs('VAL-01')
    pairs = [(call.args[2]['case_id'], call.args[1]['case_id'])
             for call in offline_api.search.call_args_list]
    assert len(pairs) == len(set(pairs)) == 4
    offline_api.session.request.assert_not_called()


@pytest.mark.parametrize('backend', MERGE_CASE_CONFIG['apis'])
@pytest.mark.parametrize('status', [200, 422, 500])
def test_merge_html_contains_actual_responses_and_messages(backend, status, monkeypatch):
    import json
    from types import SimpleNamespace
    from swagger_report import render_report

    monkeypatch.setenv(MERGE_CASE_CONFIG['token_env'], 'offline-report-secret')
    response = requests.Response()
    response.status_code = status
    response.headers['Content-Type'] = 'application/json'
    response.url = 'https://example.test/case/merge/1?token=offline-report-secret'
    response.request = requests.Request('POST', response.url, json={'mergeCaseInfo': []},
                                        headers={'Authorization': 'Bearer offline-report-secret'}).prepare()
    response._content = json.dumps({
        'content': {'case_id': 1, 'notes': 'a' * 21000 + 'END_OF_COMPLETE_RESPONSE'},
        'response': {'error': int(status != 200), 'message': 'Actual backend message',
                     'sys_msg': '<script>server details</script>'},
        'token': 'fresh-token-must-not-appear',
    }).encode()
    node = SimpleNamespace()
    observe(SimpleNamespace(node=node))(backend, response)
    result = dict(title='NEG-04 · Self merge', method='POST', outcome='failed', duration=0,
                  expected='Reject the request', actual='HTTP response received', error='',
                  responses=node._api_responses, properties={},
                  nodeid='tests/test_merge_case.py::test_invalid_merge_preserves_case_data[NEG-04]')
    output = render_report([result], report_name='Merge Case')
    assert 'Actual backend message' in output
    assert 'END_OF_COMPLETE_RESPONSE' in output
    assert 'API messages' in output
    assert ('PHP · POST' if backend == 'php' else 'C# · POST') in output
    assert f'HTTP {status}' in output
    assert 'fresh-token-must-not-appear' not in output
    assert 'offline-report-secret' not in output
    assert '<script>server details</script>' not in output
    assert '&lt;script&gt;server details&lt;/script&gt;' in output
    assert 'Patient response body omitted' not in output


def test_merge_captures_non_json_500_response_before_rejection(offline_api):
    from types import SimpleNamespace

    response = requests.Response()
    response.status_code = 500
    response.headers['Content-Type'] = 'text/html'
    response.url = 'https://example.test/case/merge/1'
    response.request = requests.Request('POST', response.url, json={}).prepare()
    response._content = b'<html>Actual server failure message</html>'
    node = SimpleNamespace()
    offline_api.observe = observe(SimpleNamespace(node=node))
    offline_api.session.request.return_value = response
    received = offline_api.negative_merge('csharp', 1, {}, [1])
    with pytest.raises(AssertionError):
        offline_api.check_rejection('csharp', received)
    assert node._api_responses[0]['body'] == response.text
    assert node._api_responses[0]['backend'] == 'csharp'


def test_merge_report_keeps_sse_messages_and_binary_metadata():
    from types import SimpleNamespace

    node = SimpleNamespace()
    response = requests.Response()
    response.status_code = 200
    response.url = 'https://example.test/worklist'
    response.request = requests.Request('GET', response.url).prepare()
    response.headers['Content-Type'] = 'text/event-stream'
    response._content = b'data: {"content":[],"response":{"message":"Worklist loaded","error":0}}\n\ndata: [DONE]\n\n'
    capture_response(node, response, backend='php')
    assert 'Worklist loaded' in node._api_responses[0]['messages']
    response.headers['Content-Type'] = 'application/pdf'
    response._content = b'%PDF-1.4\nBinary report bytes'
    capture_response(node, response, backend='php')
    record = node._api_responses[1]
    assert 'application/pdf' in record['body']
    assert 'size_bytes' in record['body']
    assert 'Binary report bytes' not in record['body']


@pytest.mark.parametrize('backend', MERGE_CASE_CONFIG['apis'])
def test_split_payload_uses_selected_studies_and_backend_mapping(backend):
    config = MERGE_CASE_CONFIG
    api = config['apis'][backend]
    options = {'scan': True, 'attachment': False, 'collaboration': True, 'report': True, 'delete': False}
    payload = build_split_payload(backend, [123, 456], config, options)
    rows = payload[api['split_payload_root']]
    assert len(rows) == 2
    for row, study_id in zip(rows, ('123', '456')):
        fields = api['split_payload_fields']
        assert row == {fields['study_id']: study_id, fields['scan']: True,
                       fields['attachment']: False, fields['collaboration']: True}
    assert 'report' not in str(payload).lower()


def configure_split_restore_probe(offline_api):
    """A completed synthetic merge with a split that creates child ID 9."""
    config = offline_api.config
    config['split_reuse'].update(wait_seconds=0, poll_seconds=0)
    parent_row = {'case_id': 1, 'study_id': 10, 'study_instance_id': 'parent',
                  'case_status': 'unassigned'}
    child_row = {'case_id': 9, 'study_id': 30, 'study_instance_id': 'child',
                 'case_status': 'unassigned'}
    offline_api.detail = Mock(side_effect=lambda case_id: [parent_row if str(case_id) == '1' else child_row])
    config['merge_verification']['prior_studies']['enabled'] = True
    offline_api.get = Mock(return_value={'content': [{'priors': [
        {'study_id': 99, 'study_instance_id': 'child'},
    ]}]})
    categories = config['merge_verification']['categories']
    parent_before = {category: {f'parent-{category}'} for category in categories}
    parent_before['scan'] = {'["parent", "parent study", "CT"]'}
    child_before = {category: {f'child-{category}'} for category in categories}
    pair = {'parent_case_id': 1, 'child_case_id': 2, 'child_study_uids': ['child'],
            'parent_before': parent_before, 'child_before': child_before}
    offline_api.snapshot = Mock(side_effect=lambda case_id: parent_before if str(case_id) == '1' else child_before)
    before = [{'case_id': 1}, {'case_id': 2}]
    after = before + [{'case_id': 9}]
    offline_api.candidates = Mock(side_effect=[before, after, after])
    offline_api.search = Mock(return_value=([{'id': 9}], {}))
    offline_api.compare = Mock()
    offline_api.eligible = Mock(return_value=True)
    offline_api.used_merge_ids.update(['1', '2'])
    offline_api.reserved_merge_ids.update(['1', '2'])
    offline_api.session.request.return_value = mock_response({'response': {'error': 0}})
    return pair


@pytest.mark.parametrize('backend', MERGE_CASE_CONFIG['apis'])
def test_split_resolves_current_study_id_and_only_queues_verified_new_child(offline_api, backend):
    pair = configure_split_restore_probe(offline_api)
    options = MERGE_CASE_SCENARIOS['POS-03']['options']
    restored = offline_api.split_and_restore(backend, pair, options)
    assert restored == {'parent_case_id': 1, 'child_case_id': 9}
    args, kwargs = offline_api.session.request.call_args
    assert args[0] == 'POST' and args[1].endswith('/split_cases/1')
    api = offline_api.config['apis'][backend]
    # Resolve study 99 from the merged parent; do not reuse the old study ID 30.
    assert kwargs['json'][api['split_payload_root']][0][api['split_payload_fields']['study_id']] == '99'
    assert offline_api.reusable_pairs[backend] == restored
    assert {'1', '9'} <= offline_api.reserved_merge_ids
    assert '1' not in offline_api.used_merge_ids


def test_split_does_not_reuse_pair_when_report_was_not_restored(offline_api):
    pair = configure_split_restore_probe(offline_api)
    child_after = {**pair['child_before'], 'report': set()}
    offline_api.snapshot = Mock(side_effect=lambda case_id:
                                pair['parent_before'] if str(case_id) == '1' else child_after)
    with pytest.raises(AssertionError, match='did not restore original child report'):
        offline_api.split_and_restore('php', pair, MERGE_CASE_SCENARIOS['POS-03']['options'])
    assert not offline_api.reusable_pairs
    assert {'1', '2'} <= offline_api.used_merge_ids
    assert offline_api.session.request.call_count == 1


def test_split_transport_failure_is_never_retried(offline_api):
    pair = configure_split_restore_probe(offline_api)
    offline_api.candidates = Mock(return_value=[{'case_id': 1}, {'case_id': 2}])
    offline_api.session.request.side_effect = requests.Timeout('private transport detail')
    options = MERGE_CASE_SCENARIOS['POS-03']['options']
    with pytest.raises(RuntimeError):
        offline_api.split_and_restore('php', pair, options)
    with pytest.raises(AssertionError, match='Split already attempted'):
        offline_api.split_and_restore('php', pair, options)
    assert offline_api.session.request.call_count == 1
    assert not offline_api.reusable_pairs


def test_deleted_child_scenario_never_uses_automatic_split():
    client = Mock()
    client.prepare_merge_pairs.return_value = {
        'php': {'parent_case_id': 1, 'child_case_id': 2, 'parent_before': {}, 'child_before': {}},
    }
    test_merge_selected_data('POS-06', client, Mock(), Mock())
    client.split_and_restore.assert_not_called()


def test_failed_merge_verification_never_runs_split():
    client = Mock()
    client.prepare_merge_pairs.return_value = {
        'php': {'parent_case_id': 1, 'child_case_id': 2, 'parent_before': {}, 'child_before': {}},
    }
    client.verify_merge.side_effect = AssertionError('Missing transferred data')
    with pytest.raises(pytest.fail.Exception, match='Missing transferred data'):
        test_merge_selected_data('POS-03', client, Mock(), Mock())
    client.split_and_restore.assert_not_called()


def test_next_scenario_prepares_verified_split_pairs_without_random_selection(offline_api):
    offline_api.reusable_pairs = {
        'php': {'parent_case_id': 1, 'child_case_id': 9},
        'csharp': {'parent_case_id': 2, 'child_case_id': 10},
    }
    offline_api.reserved_merge_ids.update(['1', '9', '2', '10'])
    offline_api.candidates = Mock()
    offline_api.detail = Mock(side_effect=lambda case_id: [{
        'case_id': case_id, 'case_number': case_id, 'study_instance_id': f'uid-{case_id}',
        'case_status': 'unassigned',
    }])
    offline_api.search = Mock(return_value=([sample_search_row()], {}))
    offline_api.eligible = Mock(return_value=True)
    offline_api.compare = Mock()
    offline_api.snapshot = Mock(side_effect=lambda case_id, require_data=False: {
        category: {f'{case_id}-{category}'}
        for category in offline_api.config['merge_verification']['categories']
    })
    pairs = offline_api.prepare_merge_pairs('POS-04')
    assert pairs['php']['parent_case_id'] == 1
    assert pairs['php']['child_case_id'] == 9
    assert pairs['csharp']['parent_case_id'] == 2
    assert pairs['csharp']['child_case_id'] == 10
    assert offline_api.search.call_count == 2
    assert offline_api.snapshot.call_count == 4
    offline_api.candidates.assert_not_called()
    offline_api.session.request.assert_not_called()


def test_split_cannot_remove_an_original_parent_study(offline_api):
    pair = configure_split_restore_probe(offline_api)
    pair['child_study_uids'] = ['parent']
    with pytest.raises(AssertionError, match='originally belonging to the parent'):
        offline_api.split_and_restore('php', pair, MERGE_CASE_SCENARIOS['POS-03']['options'])
    offline_api.session.request.assert_not_called()


def test_rejected_split_response_does_not_release_cases_for_reuse(offline_api):
    pair = configure_split_restore_probe(offline_api)
    offline_api.session.request.return_value = mock_response({'response': {'error': 1}})
    with pytest.raises(AssertionError, match='application error'):
        offline_api.split_and_restore('csharp', pair, MERGE_CASE_SCENARIOS['POS-03']['options'])
    assert not offline_api.reusable_pairs
    assert {'1', '2'} <= offline_api.used_merge_ids


def test_pre_merge_recovery_does_not_split_an_unrelated_parent(offline_api):
    configured = {'parent_case_id': 1, 'child_case_id': 2}
    offline_api.detail = Mock(return_value=[{'study_instance_id': 'child'}])
    offline_api.get = Mock(return_value={'content': [{'priors': [{'study_instance_id': 'other'}]}]})
    offline_api.config['merge_verification']['prior_studies']['enabled'] = True
    offline_api.snapshot = Mock()
    result = offline_api.recover_existing_pair('php', configured, MERGE_CASE_SCENARIOS['VAL-01']['options'])
    assert result == {**configured, 'split_needed': False}
    offline_api.snapshot.assert_not_called()
    offline_api.session.request.assert_not_called()


def test_pre_merge_recovery_refuses_source_with_missing_attachments(offline_api):
    configure_split_restore_probe(offline_api)
    offline_api.snapshot = Mock(side_effect=MergeDataUnavailable('Child has no attachment data'))
    with pytest.raises(MergeDataUnavailable, match='no attachment data'):
        offline_api.recover_existing_pair('csharp', {'parent_case_id': 1, 'child_case_id': 2},
                                         MERGE_CASE_SCENARIOS['VAL-01']['options'])
    offline_api.session.request.assert_not_called()


def test_pre_merge_recovery_preserves_non_source_parent_artifacts(offline_api):
    pair = configure_split_restore_probe(offline_api)
    merged_parent = {category: pair['parent_before'][category] | pair['child_before'][category]
                     for category in offline_api.config['merge_verification']['categories']}
    offline_api.snapshot = Mock(side_effect=lambda case_id, require_data=False:
                                merged_parent if str(case_id) == '1' else pair['child_before'])
    offline_api.split_and_restore = Mock(return_value={'parent_case_id': 1, 'child_case_id': 9})
    result = offline_api.recover_existing_pair('csharp', {'parent_case_id': 1, 'child_case_id': 2},
                                               MERGE_CASE_SCENARIOS['VAL-01']['options'])
    assert result == {'parent_case_id': 1, 'child_case_id': 9, 'split_needed': True}
    split_pair = offline_api.split_and_restore.call_args.args[1]
    assert split_pair['parent_before'] == pair['parent_before']
    assert offline_api.split_and_restore.call_args.kwargs == {'recover_existing': True}


def test_pre_merge_recovery_keeps_configured_ids_and_tracks_new_child(offline_api):
    original = {
        'php': {'parent_case_id': 1, 'child_case_id': 2},
        'csharp': {'parent_case_id': 3, 'child_case_id': 4},
    }
    offline_api.config['merge_pairs']['VAL-01'] = copy.deepcopy(original)
    offline_api.recover_existing_pair = Mock(side_effect=[
        {**original['php'], 'split_needed': False},
        {'parent_case_id': 3, 'child_case_id': 9, 'split_needed': True},
    ])
    result = offline_api.recover_before_merge('VAL-01', MERGE_CASE_SCENARIOS['VAL-01']['options'])
    assert result['csharp']['child_case_id'] == 9
    assert offline_api.recovered_pairs[('VAL-01', 'csharp')] == {'parent_case_id': 3, 'child_case_id': 9}
    assert offline_api.config['merge_pairs']['VAL-01'] == original


def test_failed_recovery_rechecks_data_without_another_split(offline_api):
    blocked = offline_api.config['split_reuse']['blocked_recoveries'][0]
    configured = {key: blocked[key] for key in ('parent_case_id', 'child_case_id')}
    offline_api.detail = Mock(return_value=[{'case_status': 'unassigned'}])
    offline_api.snapshot = Mock(side_effect=MergeDataUnavailable('Child has no report data'))
    with pytest.raises(AssertionError, match='Child has no report data.*No repeat split or merge sent'):
        offline_api.recover_existing_pair(blocked['backend'], configured,
                                         MERGE_CASE_SCENARIOS['VAL-01']['options'])
    assert offline_api.snapshot.call_count == 1
    assert not offline_api.split_attempts
    offline_api.session.request.assert_not_called()


def test_repaired_split_child_can_be_reused_without_repeating_split(offline_api):
    blocked = offline_api.config['split_reuse']['blocked_recoveries'][0]
    configured = {key: blocked[key] for key in ('parent_case_id', 'child_case_id')}
    offline_api.detail = Mock(side_effect=lambda case_id: [{'case_id': case_id, 'case_status': 'unassigned'}])
    state = {category: {f'known-{category}'} for category in offline_api.config['merge_verification']['categories']}
    offline_api.snapshot = Mock(return_value=state)
    offline_api.search = Mock(return_value=([sample_search_row()], {}))
    offline_api.compare = Mock()
    offline_api.eligible = Mock(return_value=True)
    result = offline_api.recover_existing_pair(blocked['backend'], configured,
                                               MERGE_CASE_SCENARIOS['VAL-01']['options'])
    assert result['child_case_id'] == blocked['split_child_case_id']
    assert result['reused_existing_split'] is True
    assert result['split_performed'] is False
    assert not offline_api.split_attempts
    offline_api.session.request.assert_not_called()


def configure_pre_merge_readiness(offline_api):
    categories = offline_api.config['merge_verification']['categories']
    pair = {'parent_case_id': 1, 'child_case_id': 2, 'reused_split': True,
            'parent_before': {name: {f'parent-{name}'} for name in categories},
            'child_before': {name: {f'child-{name}'} for name in categories}}
    offline_api.detail = Mock(side_effect=lambda case_id: [{
        'case_id': case_id, 'case_number': case_id, 'case_status': 'unassigned',
    }])
    offline_api.snapshot = Mock(side_effect=lambda case_id, require_data=False:
                                pair['parent_before'] if case_id == 1 else pair['child_before'])
    offline_api.search = Mock(return_value=([sample_search_row()], {}))
    offline_api.compare = Mock()
    offline_api.eligible = Mock(return_value=True)
    return pair


def test_reused_pair_without_verified_split_is_blocked_before_reads_or_merge(offline_api):
    pair = configure_pre_merge_readiness(offline_api)
    with pytest.raises(AssertionError, match='no verified split'):
        offline_api.verify_before_merge('php', pair)
    offline_api.detail.assert_not_called()
    offline_api.session.request.assert_not_called()


def test_verified_split_pair_is_freshly_checked_before_reuse(offline_api):
    pair = configure_pre_merge_readiness(offline_api)
    offline_api.verified_split_pairs.add(('php', '1', '2'))
    assert offline_api.verify_before_merge('php', pair) == 'verified_split'
    assert offline_api.detail.call_count == 2
    assert offline_api.snapshot.call_count == 2
    offline_api.search.assert_called_once()
    offline_api.session.request.assert_not_called()


@pytest.mark.parametrize('case_id,category', [(1, 'attachment'), (2, 'report')])
def test_changed_restored_data_blocks_next_merge(offline_api, case_id, category):
    pair = configure_pre_merge_readiness(offline_api)
    offline_api.verified_split_pairs.add(('php', '1', '2'))
    def snapshot(selected_id, require_data=False):
        before = pair['parent_before'] if selected_id == 1 else pair['child_before']
        return {**before, category: {'changed'}} if selected_id == case_id else before
    offline_api.snapshot = Mock(side_effect=snapshot)
    with pytest.raises(AssertionError, match='changed before merge'):
        offline_api.verify_before_merge('php', pair)
    offline_api.session.request.assert_not_called()


def test_merge_consumes_split_verification_until_another_verified_split(offline_api):
    pair = configure_pre_merge_readiness(offline_api)
    key = ('php', '1', '2')
    offline_api.verified_split_pairs.add(key)
    offline_api.session.request.return_value = mock_response({'response': {'error': 0}})
    offline_api.verify_before_merge('php', pair)
    offline_api.merge('php', 1, 2, MERGE_CASE_SCENARIOS['POS-03']['options'])
    assert key not in offline_api.verified_split_pairs
    with pytest.raises(AssertionError, match='no verified split'):
        offline_api.verify_before_merge('php', pair)
    assert offline_api.session.request.call_count == 1


def test_failed_readiness_never_posts_merge_or_split():
    client = Mock()
    client.prepare_merge_pairs.return_value = {
        'php': {'parent_case_id': 1, 'child_case_id': 2, 'parent_before': {}, 'child_before': {}},
    }
    client.verify_before_merge.side_effect = AssertionError('No verified split; merge blocked')
    with pytest.raises(pytest.fail.Exception, match='merge blocked'):
        test_merge_selected_data('POS-03', client, Mock(), Mock())
    client.merge.assert_not_called()
    client.split_and_restore.assert_not_called()


def test_merge_lifecycle_orders_readiness_merge_verification_and_split():
    client = Mock()
    client.prepare_merge_pairs.return_value = {
        'php': {'parent_case_id': 1, 'child_case_id': 2, 'parent_before': {}, 'child_before': {}},
    }
    test_merge_selected_data('POS-03', client, Mock(), Mock())
    methods = [call[0] for call in client.mock_calls]
    assert methods.index('verify_before_merge') < methods.index('merge')
    assert methods.index('merge') < methods.index('verify_merge')
    assert methods.index('verify_merge') < methods.index('split_and_restore')


@pytest.mark.parametrize('backend', MERGE_CASE_CONFIG['apis'])
def test_merge_client_cannot_bypass_readiness_check(offline_api, backend):
    with pytest.raises(AssertionError, match='Verify pair readiness'):
        offline_api.merge(backend, 1, 2, MERGE_CASE_SCENARIOS['POS-03']['options'])
    offline_api.session.request.assert_not_called()
    assert not offline_api.used_merge_ids


def test_failed_recheck_invalidates_earlier_readiness(offline_api):
    pair = configure_pre_merge_readiness(offline_api)
    pair['reused_split'] = False
    offline_api.verify_before_merge('php', pair)
    offline_api.eligible.return_value = False
    with pytest.raises(AssertionError, match='no longer merge-eligible'):
        offline_api.verify_before_merge('php', pair)
    with pytest.raises(AssertionError, match='Verify pair readiness'):
        offline_api.merge('php', 1, 2, MERGE_CASE_SCENARIOS['POS-03']['options'])
    offline_api.session.request.assert_not_called()


def test_pos03_accepts_real_scan_data_and_keeps_empty_category_assertions(offline_api):
    configure_selection_probe(offline_api, 2)
    offline_api.rng.choice = Mock(side_effect=[1, 3, 2, 4])
    offline_api.search = Mock(return_value=([sample_search_row()], {}))
    def snapshot(case_id, require_data=False):
        return {name: {str(case_id)} if name == 'scan' else set()
                for name in offline_api.config['merge_verification']['categories']}
    offline_api.snapshot = Mock(side_effect=snapshot)
    pairs = offline_api.prepare_merge_pairs('POS-03')
    for pair in pairs.values():
        assert pair['required_child_categories'] == ['scan']
        assert not pair['child_before']['report']
        offline_api.verify_before_merge('php' if pair is pairs['php'] else 'csharp', pair)
        after = {name: pair['parent_before'][name] | pair['child_before'][name]
                 for name in pair['parent_before']}
        changes = check_parent_artifacts(pair['parent_before'], pair['child_before'], after,
                                         MERGE_CASE_SCENARIOS['POS-03']['options'])
        assert changes['scan'] == 1
        assert changes['report'] == 0
        after['report'] = {'unexpected report'}
        with pytest.raises(AssertionError, match='report: parent artifacts differ'):
            check_parent_artifacts(pair['parent_before'], pair['child_before'], after,
                                   MERGE_CASE_SCENARIOS['POS-03']['options'])
    offline_api.session.request.assert_not_called()


def test_pos03_still_requires_a_distinct_child_scan(offline_api):
    configure_selection_probe(offline_api, 1)
    offline_api.rng.choice = Mock(side_effect=[1, 3])
    offline_api.search = Mock(return_value=([sample_search_row()], {}))
    offline_api.snapshot = Mock(return_value={name: set() for name in
                                             offline_api.config['merge_verification']['categories']})
    with pytest.raises(ConfigurationRequired, match='Child has no scan data'):
        offline_api.prepare_merge_pairs('POS-03')
    offline_api.session.request.assert_not_called()

class ConfigurationRequired(ValueError):
    pass


class MergeDataUnavailable(AssertionError):
    """A random candidate lacks data needed for a meaningful positive test."""


class ReportUnavailable(MergeDataUnavailable):
    """A candidate has no readable PDF and cannot prove report transfer."""


def value(document, path):
    try:
        for part in path.split('.') if path else []:
            document = document[int(part)] if isinstance(document, list) else document[part]
        return document
    except (KeyError, IndexError, TypeError, ValueError):
        raise AssertionError(f'Missing configured response field: {path}') from None


def decode(response):
    if 'text/event-stream' not in response.headers.get('Content-Type', '').lower():
        return response.json()
    events, data = [], []
    for line in [*response.text.splitlines(), '']:
        if line.startswith('data:'):
            data.append(line[5:].lstrip())
        elif not line and data:
            raw = '\n'.join(data)
            if raw != '[DONE]':
                events.append(json.loads(raw))
            data.clear()
    return events


def scalar(value):
    """Normalize numeric JSON IDs against PHP string IDs; preserve text/case."""
    return None if value is None else str(value)


def matches(row, filters):
    return all(scalar(value(row, path)) == scalar(expected) for path, expected in filters.items())


def build_merge_payload(backend, child_ids, config=None, options=None):
    """Build the supplied wire formats without sending a mutation."""
    config = MERGE_CASE_CONFIG if config is None else config
    api = config['apis'][backend]
    rows = []
    for child_id in child_ids:
        selected = config['merge_options'] if options is None else options
        assert selected.keys() == config['merge_options'].keys(), 'Supply all merge options'
        assert all(type(option) is bool for option in selected.values()), 'Merge options must be booleans'
        source = {'case_id': int(child_id), **selected}
        if api['string_payload_values']:
            source = {key: str(item).lower() if isinstance(item, bool) else str(item)
                      for key, item in source.items()}
        rows.append({api['payload_fields'][key]: item for key, item in source.items()})
    assert rows, 'At least one child case is required'
    return {api['payload_root']: rows}


def build_split_payload(backend, study_ids, config, options):
    """Both supplied split APIs use string study IDs and native booleans."""
    api = config['apis'][backend]
    fields = api['split_payload_fields']
    assert study_ids, 'At least one study is required to split'
    rows = []
    for study_id in study_ids:
        assert str(study_id).isdigit() and int(study_id) > 0, 'Split study IDs must be positive integers'
        source = {'study_id': str(study_id)}
        for category in fields.keys() - {'study_id'}:
            assert type(options[category]) is bool, 'Split options must be booleans'
            source[category] = options[category]
        rows.append({fields[key]: item for key, item in source.items()})
    return {api['split_payload_root']: rows}


class MergeCaseAPI:
    def __init__(self, session, config=None, observe=None, token=None, user=None):
        self.config = MERGE_CASE_CONFIG if config is None else config
        self.session = session
        secret = os.getenv(self.config['token_env'], '') if token is None else token
        self.token = secret.removeprefix('Bearer ').strip()
        self.user = user
        if not self.token:
            raise ConfigurationRequired(f"Set {self.config['token_env']} in the existing IC .env")
        self.rng = random.Random(self.config['random_seed'])
        self.observe = observe
        self.pool = None
        self.child_pool = None
        self.used_merge_ids = set()
        self.reserved_merge_ids = set()
        self.rejected_merge_children = set()
        self.rejected_merge_parents = set()
        self.selection_diagnostics = {}
        self.reusable_pairs = {}
        self.split_attempts = set()
        self.merge_sequence = 0
        self.merge_generations = {}
        self.recovered_pairs = {}
        self.verified_split_pairs = set()
        self.ready_merge_pairs = set()

    def request(self, backend, method, path, **kwargs):
        api = self.config['apis'][backend]
        base = os.getenv(api['base_url_env'], '').strip()
        if not base:
            raise RuntimeError(f'Set {api["base_url_env"]} in the environment')
        headers = {'Accept': 'application/json', 'Authorization': f'Bearer {self.token}'}
        headers.update(kwargs.pop('headers', {}))
        if self.user:
            headers['session-user-id'] = str(self.user['user_id'])
            headers['session-user-role'] = self.user['role']
        try:
            response = self.session.request(
                method, base.rstrip('/') + '/' + path.lstrip('/'), **kwargs,
                headers=headers,
                timeout=self.config['timeout_seconds'], allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f'Merge API transport failed ({type(exc).__name__}); inspect case state before retrying a POST') from None
        if self.observe:
            self.observe(backend, response)
        return response

    def get(self, backend, path, params=None):
        response = self.request(backend, 'GET', path, params=params)
        return self.check_response(backend, response, self.config['response'])

    def check_response(self, backend, response, contract):
        assert response.status_code in contract['statuses'], f'{backend}: HTTP {response.status_code}'
        try:
            body = decode(response)
        except ValueError:
            raise AssertionError(f'{backend}: expected JSON or JSON SSE data') from None
        for event in body if isinstance(body, list) else [body]:
            # Some SSE events carry metadata only; all actual envelopes are checked.
            if isinstance(event, dict) and 'response' in event:
                assert value(event, contract['error_path']) == contract['error_value'], f'{backend}: application error'
            elif not isinstance(body, list):
                raise AssertionError(f'{backend}: missing application response envelope')
        return body

    def candidates(self, child=False):
        pool = self.child_pool if child else self.pool
        if pool is None:
            params = dict(self.config['merge_child_worklist_params'] if child else self.config['worklist_params'])
            token_param = self.config['worklist_token_param']
            if token_param:
                params[token_param] = self.token
            path = self.config['merge_child_worklist_path'] if child else self.config['worklist_path']
            body = self.get(self.config['read_backend'], path.format(
                center_id=self.config['center_id']), params)
            rows = []
            for event in body if isinstance(body, list) else [body]:
                if isinstance(event, dict) and self.config['worklist_rows_path'].split('.')[0] in event:
                    batch = value(event, self.config['worklist_rows_path'])
                    assert isinstance(batch, list), 'Worklist rows must be a list'
                    rows.extend(batch)
            id_path = self.config['detail_fields']['id']
            pool = list({scalar(value(row, id_path)): row for row in rows}.values())
            self.rng.shuffle(pool)
            if child:
                self.child_pool = pool
            else:
                self.pool = pool
        assert pool, 'No cases in the configured worklist'
        return pool

    def verify_unassigned_parents(self, parent_ids):
        """Refresh the UAT worklist and verify the exact selected parent IDs."""
        self.pool = None  # A cached pre-merge worklist cannot prove final state.
        fields = self.config['detail_fields']
        listed_ids = {scalar(value(row, fields['id'])) for row in self.candidates()}
        for parent_id in parent_ids:
            assert scalar(parent_id) in listed_ids, f'Parent {parent_id} is missing from the unassigned worklist'
            details = self.detail(parent_id)
            assert all(matches(row, self.config['parent_filters']) for row in details), f'Parent {parent_id} no longer matches the unassigned parent filters'

    def detail(self, case_id):
        body = self.get(self.config['read_backend'], self.config['detail_path'].format(
            case_id=quote(str(case_id), safe='')), self.config['detail_params'])
        rows = value(body, self.config['detail_rows_path'])
        assert isinstance(rows, list) and rows, 'Case detail returned no study rows'
        fields = self.config['detail_fields']
        assert all(scalar(value(row, fields['id'])) == scalar(case_id) for row in rows), 'Detail returned wrong case'
        assert all(scalar(value(row, fields['center'])) == scalar(self.config['center_id'])
                   for row in rows), 'Detail returned wrong imaging center'
        return rows

    def select(self, filters, exclude=(), case_ids=(), case_numbers=(), exclude_numbers=()):
        fields = self.config['detail_fields']
        numbers = {scalar(number) for number in case_numbers}
        excluded = {scalar(number) for number in exclude_numbers}
        ids = list(case_ids) if case_ids else [value(row, fields['id']) for row in self.candidates()
            if (not numbers or scalar(value(row, fields['number'])) in numbers)
            and scalar(value(row, fields['number'])) not in excluded]
        self.rng.shuffle(ids)
        for case_id in ids[:self.config['max_candidates']]:
            if scalar(case_id) in {scalar(item) for item in exclude}:
                continue
            rows = self.detail(case_id)
            if numbers and scalar(value(rows[0], fields['number'])) not in numbers:
                continue
            if scalar(value(rows[0], fields['number'])) in excluded:
                continue
            if all(matches(row, filters) for row in rows):
                return rows
        raise AssertionError('No distinct candidate satisfies the configured detail filters')

    def search(self, backend, child, parent):
        fields = self.config['detail_fields']
        assert value(child, fields['id']) != value(parent, fields['id']), 'Parent and child must differ'
        return self.search_number(backend, value(child, fields['number']), parent)

    def search_number(self, backend, case_number, parent):
        body = self.get(backend, self.search_path(backend, case_number, parent))
        rows = value(body, self.config['search_rows_path'][backend])
        assert isinstance(rows, list), f'{backend}: search rows must be a list'
        mapping = self.config['search_fields'][backend]
        return [{name: value(row, path) for name, path in mapping.items()} for row in rows], body

    def search_path(self, backend, case_number, parent):
        """Share URL construction between successful and negative searches."""
        fields = self.config['detail_fields']
        assert scalar(case_number) != scalar(value(parent, fields['number'])), 'Parent and child case numbers must differ'
        parameters = {'case_numbers': case_number,
                      'primary_case_no': value(parent, fields['number']),
                      'mode': self.config['mode'], 'center_id': self.config['center_id']}
        return self.config['apis'][backend]['case_search_path'].format(
            **{key: quote(str(item), safe='') for key, item in parameters.items()})

    def check_rejection(self, backend, response):
        """Reject authentication, transport and server failures as test results."""
        contract = self.config['negative_response'][backend]
        status = response.status_code
        assert status not in (401, 403) and 200 <= status < 500 and not 300 <= status < 400, f'{backend}: unexpected rejection HTTP {status}'
        assert status in contract['statuses'], f'{backend}: unexpected rejection HTTP {status}'
        try:
            body = decode(response)
        except ValueError:
            raise AssertionError(f'{backend}: rejection must return JSON') from None
        assert isinstance(body, dict), f'{backend}: invalid rejection envelope'
        if status not in contract['error_statuses'] or 'response' in body:
            error = value(body, contract['error_path'])
            assert error in contract['error_values'], f'{backend}: request was not rejected'
        return body

    def check_invalid_case_absent(self, case_id):
        """Never send an allegedly invalid ID until a read confirms absence."""
        contract = self.config['invalid_case_absence']
        response = self.request(self.config['read_backend'], 'GET',
                                self.config['detail_path'].format(case_id=quote(str(case_id), safe='')),
                                params=self.config['detail_params'])
        assert response.status_code in contract['statuses'], 'Cannot confirm invalid case ID is absent'
        if response.status_code == 200:
            body = decode(response)
            assert contract['fields_on_200'], 'Configure invalid-ID absence checks'
            for path, expected in contract['fields_on_200'].items():
                assert value(body, path) == expected, 'Configured invalid case ID is not confirmed absent'

    def case_state(self, case_id):
        """Capture artifacts and stable workflow fields without logging records."""
        details = self.detail(case_id)
        rows = [json.dumps([value(row, field) for field in self.config['unchanged_detail_fields']],
                           sort_keys=True) for row in details]
        return {'details': sorted(rows), 'artifacts': self.snapshot(case_id)}

    def prepare_negative_cases(self):
        """Reserve independent unassigned cases for one rejected request per API."""
        excluded = set(self.used_merge_ids) | self.reserved_merge_ids
        excluded.update(str(case_id) for case_id in self.config['excluded_merge_case_ids'])
        for pairs in self.config['merge_pairs'].values():
            for pair in pairs.values():
                excluded.update(str(case_id) for case_id in pair.values() if case_id is not None)
        reserved_numbers = [number for profile in self.config['eligibility']['profiles'].values()
                            for number in profile.get('case_numbers', [])]
        prepared = {}
        fields = self.config['detail_fields']
        for backend in self.config['apis']:
            ids = []
            for _ in range(2):
                details = self.select(self.config['parent_filters'], exclude=excluded,
                                      exclude_numbers=reserved_numbers)
                case_id = value(details[0], fields['id'])
                ids.append(case_id)
                excluded.add(str(case_id))
                self.reserved_merge_ids.add(str(case_id))
            prepared[backend] = {'parent_case_id': ids[0], 'child_case_id': ids[1],
                                 'before': {case_id: self.case_state(case_id) for case_id in ids}}
        return prepared

    def negative_merge(self, backend, parent_id, payload, guarded_ids):
        """Bypass positive self-merge guards deliberately; never retry a POST."""
        ids = {str(case_id) for case_id in guarded_ids}
        assert not ids.intersection(self.used_merge_ids), 'Negative-test cases were already used'
        self.used_merge_ids.update(ids)
        api = self.config['apis'][backend]
        return self.request(backend, api['merge_method'],
                            api['merge_path'].format(parent_case_id=quote(str(parent_id), safe='')),
                            json=payload)

    def compare(self, results, details, expected_present=True):
        fields = self.config['detail_fields']
        child_id = scalar(value(details[0], fields['id']))
        child_no = scalar(value(details[0], fields['number']))
        indexed = {}
        for backend, rows in results.items():
            assert all(scalar(row['id']) == child_id and scalar(row['number']) == child_no for row in rows), f'{backend}: search returned an unrelated case'
            identity = self.config['search_identity']
            indexed[backend] = {tuple(scalar(row[key]) for key in identity): {
                name: scalar(item) for name, item in row.items()} for row in rows}
            assert len(indexed[backend]) == len(rows), f'{backend}: duplicate search study'
            assert bool(rows) == expected_present, f'{backend}: unexpected child search presence'
            if expected_present:
                expected = {tuple(scalar(value(row, self.config['detail_comparison'][key])) for key in identity): row
                            for row in details}
                assert indexed[backend].keys() == expected.keys(), f'{backend}: missing or extra studies'
                for key, actual in indexed[backend].items():
                    for name, path in self.config['detail_comparison'].items():
                        assert actual[name] == scalar(value(expected[key], path)), f'{backend}: detail mismatch at {name}'
        baseline, *others = indexed.values()
        for other in others:
            assert baseline.keys() == other.keys(), 'PHP/C# search identity mismatch'
            for key, row in baseline.items():
                changed = [name for name, item in row.items() if item != other[key].get(name)]
                assert not changed, 'PHP/C# search differs at: ' + ', '.join(changed)

    def eligibility_profile(self, profile):
        eligibility = self.config['eligibility']
        if eligibility['strategy'] not in ('membership', 'field'):
            raise ConfigurationRequired('Configure MERGE_CASE_CONFIG.eligibility.strategy from the business contract')
        spec = eligibility['profiles'][profile]
        if not spec['case_ids'] and not spec.get('case_numbers') and not spec['detail_filters']:
            raise ConfigurationRequired(f'Configure eligibility.profiles.{profile}: known case_ids, case_numbers or independent detail_filters')
        if eligibility['strategy'] == 'field' and not all(eligibility['field'].values()):
            raise ConfigurationRequired('Configure eligibility.field paths for both backends')
        return spec

    def eligible(self, backend, rows, body):
        eligibility = self.config['eligibility']
        if eligibility['strategy'] == 'membership':
            return bool(rows)
        raw_rows = value(body, self.config['search_rows_path'][backend])
        assert raw_rows, f'{backend}: eligibility field requires a matching case'
        decisions = []
        for row in raw_rows:
            flag = value(row, eligibility['field'][backend])
            # Avoid truthiness bugs such as bool('false') == True.
            if flag in eligibility['true_values']:
                decisions.append(True)
            elif flag in eligibility['false_values']:
                decisions.append(False)
            else:
                raise AssertionError(f'{backend}: undocumented eligibility value')
        assert len(set(decisions)) == 1, f'{backend}: contradictory eligibility across studies'
        return decisions[0]

    def merge_inputs(self, scenario):
        """Check required configuration before reading or modifying cases."""
        verification = self.config['merge_verification']
        for category, probe in verification['categories'].items():
            if not probe['path'] or not probe['fields']:
                raise ConfigurationRequired(f'Configure merge_verification.categories.{category} GET path and artifact fields')

        pairs = self.config['merge_pairs'][scenario]
        if not self.config['random_merge_selection']['enabled']:
            for backend in self.config['apis']:
                pair = pairs[backend]
                if not all(pair.values()):
                    raise ConfigurationRequired(f'Configure fresh disposable merge_pairs.{scenario}.{backend} parent/child IDs')

        configured_ids = []
        for configured_pairs in self.config['merge_pairs'].values():
            for pair in configured_pairs.values():
                for case_id in pair.values():
                    if case_id is not None:
                        assert str(case_id).isdigit() and int(case_id) > 0, 'Merge IDs must be positive integers'
                        configured_ids.append(str(case_id))
        assert len(configured_ids) == len(set(configured_ids)), 'Use distinct IDs across all merge scenarios and backends'
        return pairs

    def prepare_merge_pairs(self, scenario):
        """Pick independent eligible pairs and capture all data before any POST."""
        configured_pairs = self.merge_inputs(scenario)
        required_categories = self.config['required_child_categories'].get(
            scenario, list(self.config['merge_verification']['categories']))
        assert required_categories and set(required_categories) <= self.config['merge_verification']['categories'].keys(), 'Configure valid required child categories'
        require_all_data = set(required_categories) == self.config['merge_verification']['categories'].keys()
        configured_ids = set()
        for pairs in self.config['merge_pairs'].values():
            for pair in pairs.values():
                configured_ids.update(str(case_id) for case_id in pair.values() if case_id is not None)

        # Keep the known search examples available and avoid previously used pairs.
        reserved_numbers = set()
        for profile in self.config['eligibility']['profiles'].values():
            reserved_numbers.update(str(number) for number in profile.get('case_numbers', []))

        prepared = {}
        fields = self.config['detail_fields']
        for backend, configured in configured_pairs.items():
            reused_split = False
            if (scenario, backend) in self.recovered_pairs:
                reused_split = True
                configured = self.recovered_pairs.pop((scenario, backend))
                self.reusable_pairs.pop(backend, None)
                self.reserved_merge_ids.difference_update(str(case_id) for case_id in configured.values())
            if not any(configured.values()) and backend in self.reusable_pairs:
                reused_split = True
                # A verified split may create a NEW child ID. Recheck it through
                # the same detail/search/artifact preflight as an explicit pair.
                configured = self.reusable_pairs.pop(backend)
                self.reserved_merge_ids.difference_update(str(case_id) for case_id in configured.values())
            is_random = not any(configured.values())
            attempts = self.config['random_merge_selection']['max_pair_attempts'] if is_random else 1
            reasons = Counter()
            tried_pairs = set()
            exhausted_parents = set()
            self.selection_diagnostics[backend] = reasons
            for _ in range(attempts):
                if is_random:
                    excluded = configured_ids | self.reserved_merge_ids | self.used_merge_ids
                    excluded.update(str(case_id) for case_id in self.config['excluded_merge_case_ids'])
                    available = []
                    for row in self.candidates():
                        case_id = value(row, fields['id'])
                        case_number = value(row, fields['number'])
                        if (str(case_id) not in excluded | self.rejected_merge_parents
                                and str(case_number) not in reserved_numbers
                                and str(case_id) not in exhausted_parents):
                            available.append(case_id)
                    if not available:
                        reasons['no unused unassigned parent cases remain'] += 1
                        break
                    parent_id = self.rng.choice(available)
                    children = []
                    for row in self.candidates(child=True):
                        case_id = value(row, fields['id'])
                        case_number = value(row, fields['number'])
                        if (str(case_id) not in excluded | self.rejected_merge_children
                                and str(case_id) != str(parent_id)
                                and str(case_number) not in reserved_numbers
                                and (str(parent_id), str(case_id)) not in tried_pairs):
                            children.append(case_id)
                    if not children:
                        exhausted_parents.add(str(parent_id))
                        reasons['no untried child available for selected parent'] += 1
                        continue
                    child_id = self.rng.choice(children)
                else:
                    parent_id = configured['parent_case_id']
                    child_id = configured['child_case_id']
                ids = {str(parent_id), str(child_id)}
                tried_pairs.add((str(parent_id), str(child_id)))
                assert not ids.intersection(self.reserved_merge_ids | self.used_merge_ids), 'Pair already reserved or consumed'

                parent_details = self.detail(parent_id)
                child_details = self.detail(child_id)
                if not all(matches(row, self.config['parent_filters']) for row in parent_details):
                    self.rejected_merge_parents.add(str(parent_id))
                    reasons['parent does not match configured status filters'] += 1
                    continue
                if not all(matches(row, self.config['merge_child_filters']) for row in child_details):
                    self.rejected_merge_children.add(str(child_id))
                    reasons['child does not match configured status filters'] += 1
                    continue
                rows, body = self.search(backend, child_details[0], parent_details[0])
                if not rows:
                    reasons['child excluded by merge search'] += 1
                    continue
                if not self.eligible(backend, rows, body):
                    reasons['child is not eligible'] += 1
                    continue
                self.compare({backend: rows}, child_details)

                try:
                    child_before = self.snapshot(child_id, require_data=require_all_data)
                except MergeDataUnavailable as exc:
                    self.rejected_merge_children.add(str(child_id))
                    reasons[str(exc)] += 1
                    continue
                categories = [name for name in child_before if not name.startswith('_')]
                if not all(child_before[name] for name in required_categories):
                    self.rejected_merge_children.add(str(child_id))
                    for name in required_categories:
                        if not child_before[name]:
                            reasons[f'Child has no {name} data'] += 1
                    continue
                try:
                    parent_before = self.snapshot(parent_id)
                except ReportUnavailable as exc:
                    self.rejected_merge_parents.add(str(parent_id))
                    reasons[f'Parent: {exc}'] += 1
                    continue
                # Full-coverage scenarios also require data in disabled categories
                # to prove exclusion. POS-03 permits empty optional categories.
                if not all(child_before[name] - parent_before[name] for name in required_categories):
                    reasons['child category data already exists in parent'] += 1
                    continue
                existing_report_files = parent_before.get('report', set()) | set(
                    parent_before.get('_attachment_pdf_hashes', {}).values())
                if 'report' in required_categories and not child_before['report'] - existing_report_files:
                    reasons['child report already exists in parent'] += 1
                    continue
                prepared[backend] = {
                    'parent_case_id': parent_id, 'child_case_id': child_id,
                    'parent_before': parent_before, 'child_before': child_before,
                    'reused_split': reused_split,
                    'required_child_categories': list(required_categories),
                    'child_study_uids': [value(row, self.config['split_reuse']['study_uid_field'])
                                         for row in child_details],
                }
                self.reserved_merge_ids.update(ids)
                break
            if backend not in prepared:
                summary = '; '.join(f'{reason}: {count}' for reason, count in reasons.items())
                raise ConfigurationRequired(
                    f'{backend}: cannot prepare {scenario}; {summary}. No merge POST sent. '
                    'Required distinct child categories: ' + ', '.join(required_categories) + '. '
                    'Use a distinct unassigned parent; configure '
                    f'merge_pairs[{scenario!r}] or extend the child worklist selection in config.json.')
        return prepared

    def snapshot(self, case_id, require_data=False, hash_attachment_pdfs=True):
        """Read stable artifact values for each category, using configured GETs."""
        documents = {}
        report_files = {}
        snapshot = {}
        attachment_pdf_hashes = {}
        duplicates = {}
        prior_settings = self.config['merge_verification']['prior_studies']
        prior_rows = []
        if prior_settings['enabled']:
            prior_body = self.get(
                self.config['read_backend'],
                prior_settings['path'].format(case_id=quote(str(case_id), safe='')),
                prior_settings['params'],
            )
            prior_rows = value(prior_body, prior_settings['rows_path'])
            assert isinstance(prior_rows, list), 'Prior study records must be a list'
        probes = self.config['merge_verification']['categories'].items()
        # Check scans and attachments before downloading primary reports.
        priority = {'scan': 0, 'attachment': 1, 'report': 2}
        for category, probe in sorted(probes, key=lambda item: priority.get(item[0], 4)):
            path = probe['path'].format(case_id=quote(str(case_id), safe=''))
            if path not in documents:
                params = self.config['detail_params'] if probe['path'] == self.config['detail_path'] else None
                documents[path] = self.get(self.config['read_backend'], path, params)
            rows = value(documents[path], probe['rows_path'])
            assert isinstance(rows, list), f'{category}: expected a list of records'
            if category == 'scan':
                rows = rows + prior_rows
            artifacts = set()
            counts = Counter()
            seen_report_urls = set()
            for row in rows:
                items = value(row, probe['items_path']) if probe['items_path'] else [row]
                if items is None:
                    items = []
                assert isinstance(items, list), f'{category}: expected an artifact list'
                if probe.get('pdf_content'):
                    urls = []
                    # The UI prefers a queued report over the published link.
                    for field in probe['primary_url_fields']:
                        if row.get(field):
                            urls.append(row[field])
                            break
                    for item in items:
                        for field in probe['fields']:
                            if item.get(field):
                                urls.append(item[field])
                    for url in set(urls):
                        if url not in report_files:
                            report_files[url] = self.report_checksum(url)
                        artifacts.add(report_files[url])
                        if url not in seen_report_urls:
                            counts[report_files[url]] += 1
                            seen_report_urls.add(url)
                    continue
                for item in items:
                    fields = [value(item, field) for field in probe['fields']]
                    assert any(field is not None and field != '' for field in fields), f'{category}: empty artifact identity'
                    identity = json.dumps(fields, sort_keys=True)
                    artifacts.add(identity)
                    counts[identity] += 1
                    # PHP stores a selected report as an attachment. Keep PDF
                    # hashes separately so verification can recognize that file
                    # without treating every ordinary PDF attachment as a report.
                    if category == 'attachment' and hash_attachment_pdfs:
                        url = item.get('url', '')
                        is_pdf = urlsplit(url).path.lower().endswith('.pdf') or str(item.get('name', '')).lower().endswith('.pdf')
                        if is_pdf:
                            try:
                                if url not in report_files:
                                    report_files[url] = self.report_checksum(url)
                                attachment_pdf_hashes[identity] = report_files[url]
                            except ReportUnavailable:
                                pass  # This optional lookup does not identify a report PDF.
            snapshot[category] = artifacts
            if any(count > 1 for count in counts.values()):
                duplicates[category] = {key: count for key, count in counts.items() if count > 1}
            if require_data and not artifacts:
                raise MergeDataUnavailable(f'Child has no {category} data')
        if attachment_pdf_hashes:
            snapshot['_attachment_pdf_hashes'] = attachment_pdf_hashes
        if duplicates:
            snapshot['_duplicates'] = duplicates
        return snapshot

    def report_checksum(self, report_url):
        """Read the PDF through DocPanel's authenticated file-content proxy."""
        backend = self.config['read_backend']
        api = self.config['apis'][backend]
        base = os.getenv(api['base_url_env'], '').strip()
        if not base:
            raise RuntimeError(f'Set {api["base_url_env"]} in the environment')
        url = urljoin(base.rstrip('/') + '/', report_url)
        target = urlsplit(url)
        assert target.scheme == 'https' and target.hostname, 'Report URL must use HTTPS'
        assert not target.username and not target.password, 'Report URL cannot contain login credentials'
        settings = self.config['merge_verification']['report_download']
        organisation_id = self.user.get('organisation_id') if self.user else None
        if organisation_id is None:
            organisation_id = settings['organisation_id']
        response = self.request(
            backend, settings['method'], settings['path'],
            json={settings['url_field']: url},
            headers={'Accept': 'application/pdf', settings['organisation_header']: str(organisation_id)},
        )
        assert response.status_code == 200, f'Report download HTTP {response.status_code}'
        if not response.content.lstrip().startswith(b'%PDF-'):
            raise ReportUnavailable('Report link did not return a PDF')
        return hashlib.sha256(response.content).hexdigest()

    def verify_before_merge(self, backend, pair):
        """Require verified split history for reuse and fresh unchanged data."""
        parent_id, child_id = pair['parent_case_id'], pair['child_case_id']
        key = (backend, str(parent_id), str(child_id))
        self.ready_merge_pairs.discard(key)
        if pair.get('reused_split'):
            assert key in self.verified_split_pairs, 'Reused pair has no verified split; merge blocked'
        assert not {str(parent_id), str(child_id)} & self.used_merge_ids, 'Pair was consumed and has not been restored; merge blocked'
        parent_details = self.detail(parent_id)
        child_details = self.detail(child_id)
        assert all(matches(row, self.config['parent_filters']) for row in parent_details), 'Parent workflow changed before merge'
        assert all(matches(row, self.config['merge_child_filters']) for row in child_details), 'Child workflow changed before merge'
        for case_id, before, label in ((parent_id, pair['parent_before'], 'parent'),
                                       (child_id, pair['child_before'], 'child')):
            required = pair.get('required_child_categories', list(self.config['merge_verification']['categories']))
            require_all = set(required) == self.config['merge_verification']['categories'].keys()
            current = self.snapshot(case_id, require_data=label == 'child' and require_all)
            if label == 'child':
                assert all(current[name] for name in required), 'Child lost required data before merge'
            for category in self.config['merge_verification']['categories']:
                assert current[category] == before[category], f'{label} {category} changed before merge; merge blocked'
            assert current.get('_duplicates', {}) == before.get('_duplicates', {}), f'{label} duplicate records changed before merge'
        rows, body = self.search(backend, child_details[0], parent_details[0])
        self.compare({backend: rows}, child_details)
        assert self.eligible(backend, rows, body), 'Child is no longer merge-eligible'
        self.ready_merge_pairs.add(key)
        return 'verified_split' if pair.get('reused_split') else 'fresh_pair'

    def merge(self, backend, parent_id, child_id, options):
        """Send exactly one POST; a failed/uncertain mutation is never retried."""
        ids = {str(parent_id), str(child_id)}
        assert len(ids) == 2, 'Parent and child must differ'
        assert not ids.intersection(self.used_merge_ids), 'Merge case IDs were already used in this run'
        key = (backend, str(parent_id), str(child_id))
        assert key in self.ready_merge_pairs, 'Verify pair readiness immediately before merging; merge blocked'
        self.ready_merge_pairs.remove(key)
        self.used_merge_ids.update(ids)
        self.verified_split_pairs.discard((backend, str(parent_id), str(child_id)))
        self.merge_sequence += 1
        self.merge_generations[(backend, str(parent_id), str(child_id))] = self.merge_sequence
        api = self.config['apis'][backend]
        path = api['merge_path'].format(parent_case_id=quote(str(parent_id), safe=''))
        payload = build_merge_payload(backend, [child_id], self.config, options=options)
        response = self.request(backend, api['merge_method'], path, json=payload)
        return self.check_response(backend, response, self.config['merge_verification']['response'])

    def recover_existing_pair(self, backend, configured, options):
        """Split a supplied child's studies already found on its supplied parent.

        Historical parent baselines are unavailable. Preserve all current parent
        artifacts except matching source-child artifacts, and require the split
        child to reproduce the complete readable source dataset.
        """
        parent_id, child_id = configured['parent_case_id'], configured['child_case_id']
        for blocked in self.config['split_reuse']['blocked_recoveries']:
            if (blocked['backend'] == backend and str(blocked['parent_case_id']) == str(parent_id)
                    and str(blocked['child_case_id']) == str(child_id)):
                return self.recheck_split_child(backend, configured, blocked['split_child_case_id'])
        child_details = self.detail(child_id)
        settings = self.config['split_reuse']
        child_uids = {scalar(value(row, settings['study_uid_field'])) for row in child_details}
        priors = self.config['merge_verification']['prior_studies']
        assert priors['enabled'], 'Prior-study reads are required for pre-merge split recovery'
        body = self.get(self.config['read_backend'], priors['path'].format(case_id=parent_id), priors['params'])
        prior_uids = {scalar(value(row, settings['study_uid_field'])) for row in value(body, priors['rows_path'])}
        if not child_uids <= prior_uids:
            return {**configured, 'split_needed': False}
        # No split is sent when the source itself lacks required category data.
        child_before = self.snapshot(child_id, require_data=True)
        current_parent = self.snapshot(parent_id)
        categories = self.config['merge_verification']['categories']
        expected_parent = {name: current_parent[name] - child_before[name] for name in categories}
        for category, enabled in options.items():
            if category in expected_parent and not enabled:
                expected_parent[category] = current_parent[category]
        pair = {**configured, 'parent_before': expected_parent, 'child_before': child_before,
                'child_study_uids': list(child_uids)}
        return {**self.split_and_restore(backend, pair, options, recover_existing=True), 'split_needed': True}

    def recheck_split_child(self, backend, configured, restored_child_id):
        """Revalidate an existing split using reads only; never repeat its POST."""
        source_id = configured['child_case_id']
        parent_id = configured['parent_case_id']
        child_details = self.detail(restored_child_id)
        assert all(matches(row, self.config['merge_child_filters']) for row in child_details), 'Previously split child is not in the required workflow'
        try:
            actual = self.snapshot(restored_child_id, require_data=True, hash_attachment_pdfs=False)
        except MergeDataUnavailable as exc:
            raise AssertionError(f'Split child {restored_child_id}: {exc}. No repeat split or merge sent.') from None
        # Restoration compares native report hashes and attachment identities;
        # optional PDF-attachment classification is only needed after a merge.
        expected = self.snapshot(source_id, require_data=True, hash_attachment_pdfs=False)
        for category in self.config['merge_verification']['categories']:
            missing = len(expected[category] - actual[category])
            extra = len(actual[category] - expected[category])
            assert not missing and not extra, f'Previously split child {restored_child_id}: {category} differs from source (missing {missing}, unexpected {extra}); no repeat split sent'
        assert actual.get('_duplicates', {}) == expected.get('_duplicates', {}), 'Previously split child has changed artifact multiplicity'
        parent_details = self.detail(parent_id)
        assert all(matches(row, self.config['parent_filters']) for row in parent_details), 'Recovery parent is not unassigned'
        rows, body = self.search(backend, child_details[0], parent_details[0])
        self.compare({backend: rows}, child_details)
        assert self.eligible(backend, rows, body), 'Previously split child is not merge-eligible'
        self.verified_split_pairs.add((backend, str(parent_id), str(restored_child_id)))
        return {'parent_case_id': parent_id, 'child_case_id': restored_child_id,
                'split_needed': True, 'reused_existing_split': True, 'split_performed': False}

    def recover_before_merge(self, scenario, options):
        """Recover explicit supplied pairs before normal merge preflight."""
        results = {}
        for backend, configured in self.config['merge_pairs'][scenario].items():
            if not all(configured.values()):
                continue
            restored = self.recover_existing_pair(backend, configured, options)
            results[backend] = restored
            if restored['split_needed']:
                self.recovered_pairs[(scenario, backend)] = {
                    key: restored[key] for key in ('parent_case_id', 'child_case_id')}
        return results

    def split_and_restore(self, backend, pair, options, recover_existing=False):
        """Split only the just-merged studies; queue a pair only after read-back."""
        settings = self.config['split_reuse']
        assert not options['delete'], 'Deleted children cannot use automatic split reuse'
        assert options['scan'], 'Automatic split reuse requires a scan merge'
        parent_id = pair['parent_case_id']
        if not recover_existing:
            assert {str(parent_id), str(pair['child_case_id'])} <= self.used_merge_ids, 'Split reuse requires a submitted merge for this pair'
        uid_field = settings['study_uid_field']
        expected_uids = {scalar(uid) for uid in pair['child_study_uids']}
        assert expected_uids and None not in expected_uids, 'Missing original child study identities'
        scan_fields = self.config['merge_verification']['categories']['scan']['fields']
        uid_index = scan_fields.index(uid_field)
        original_parent_uids = {scalar(json.loads(item)[uid_index])
                                for item in pair['parent_before']['scan']}
        assert not expected_uids.intersection(original_parent_uids), 'Cannot split a study originally belonging to the parent'

        # Resolve actual StudyIds after the merge; old child IDs need not survive.
        rows = list(self.detail(parent_id))
        priors = self.config['merge_verification']['prior_studies']
        if priors['enabled']:
            body = self.get(self.config['read_backend'],
                            priors['path'].format(case_id=quote(str(parent_id), safe='')),
                            priors['params'])
            rows.extend(value(body, priors['rows_path']))
        study_ids = {}
        for row in rows:
            uid = scalar(value(row, uid_field))
            if uid in expected_uids:
                study_id = str(value(row, settings['study_id_field']))
                assert uid not in study_ids or study_ids[uid] == study_id, 'Ambiguous merged study ID'
                study_ids[uid] = study_id
        assert study_ids.keys() == expected_uids, 'Cannot locate all transferred studies on the merged parent'
        self.pool = None
        id_field = self.config['detail_fields']['id']
        before_ids = {scalar(value(row, id_field)) for row in self.candidates()}

        generation = self.merge_generations.get((backend, str(parent_id), str(pair['child_case_id'])), 0)
        key = (backend, str(parent_id), tuple(sorted(study_ids.values())), generation)
        assert key not in self.split_attempts, 'Split already attempted; inspect case state before retrying'
        payload = build_split_payload(backend, list(study_ids.values()), self.config, options)
        self.split_attempts.add(key)  # Includes failed/uncertain POSTs; never retry.
        self.used_merge_ids.update([str(parent_id), str(pair['child_case_id'])])
        self.reserved_merge_ids.update([str(parent_id), str(pair['child_case_id'])])
        api = self.config['apis'][backend]
        response = self.request(backend, api['split_method'],
                                api['split_path'].format(case_id=quote(str(parent_id), safe='')),
                                json=payload)
        self.check_response(backend, response, settings['response'])

        deadline = time.monotonic() + settings['wait_seconds']
        while True:
            try:
                self.pool = None
                after_ids = {scalar(value(row, id_field)) for row in self.candidates()}
                candidate_ids = after_ids - before_ids
                candidate_ids.add(str(pair['child_case_id']))
                candidate_ids.discard(str(parent_id))
                blocked = self.used_merge_ids | self.reserved_merge_ids
                candidate_ids = {case_id for case_id in candidate_ids
                                 if case_id not in blocked or case_id == str(pair['child_case_id'])}
                restored = []
                for case_id in sorted(candidate_ids & after_ids):
                    details = self.detail(case_id)
                    if {scalar(value(row, uid_field)) for row in details} == expected_uids:
                        restored.append(case_id)
                # delete=false can leave the original source case readable.
                # Prefer the newly split case; use the original only when the
                # split reactivates it instead of creating a new case ID.
                restored = [case_id for case_id in restored if case_id not in before_ids] or restored
                assert len(restored) == 1, 'Split did not expose one unassigned child containing the original studies'
                child_id = restored[0]
                self.verify_unassigned_parents([parent_id])
                child_details = self.detail(child_id)
                assert all(matches(row, self.config['merge_child_filters']) for row in child_details), 'Split child is not in the required workflow'
                for case_id, expected, label in (
                    (parent_id, pair['parent_before'], 'parent'),
                    (child_id, pair['child_before'], 'child'),
                ):
                    actual = self.snapshot(case_id)
                    for category in self.config['merge_verification']['categories']:
                        if actual[category] != expected[category]:
                            raise AssertionError(f'Split did not restore original {label} {category} data; pair cannot be reused')
                    assert actual.get('_duplicates', {}) == expected.get('_duplicates', {}), f'Split changed {label} artifact multiplicity'
                # Independently prove the restored child's search eligibility.
                rows, body = self.search(backend, child_details[0], self.detail(parent_id)[0])
                self.compare({backend: rows}, child_details)
                assert self.eligible(backend, rows, body), 'Split child is not merge-eligible'
                reusable = {'parent_case_id': parent_id, 'child_case_id': int(child_id)}
                self.reusable_pairs[backend] = reusable
                self.verified_split_pairs.add((backend, str(parent_id), child_id))
                for case_id in (str(parent_id), child_id):
                    self.used_merge_ids.discard(case_id)
                    self.reserved_merge_ids.add(case_id)
                    self.rejected_merge_children.discard(case_id)
                    self.rejected_merge_parents.discard(case_id)
                self.child_pool = None
                return reusable
            except AssertionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(settings['poll_seconds'])

    def check_deleted(self, case_id):
        contract = self.config['merge_verification']['deleted_child']
        path = self.config['detail_path'].format(case_id=quote(str(case_id), safe=''))
        response = self.request(self.config['read_backend'], 'GET', path, params=self.config['detail_params'])
        assert response.status_code in contract['statuses'], 'Child does not match the deletion HTTP contract'
        if response.status_code == 200:
            try:
                body = response.json()
            except ValueError:
                raise AssertionError('Deleted-child read returned non-JSON data') from None
            assert contract['fields_on_200'], 'Configure application-level deletion checks'
            for path, expected in contract['fields_on_200'].items():
                assert value(body, path) == expected, f'Deleted child contract mismatch at {path}'

    def verify_merge(self, parent_id, child_id, parent_before, child_before, options,
                     reject_duplicates=False):
        """Poll reads only until the expected parent and child states are visible."""
        settings = self.config['merge_verification']
        deadline = time.monotonic() + settings['wait_seconds']
        while True:
            try:
                self.detail(parent_id)  # Prove the destination case still has the correct identity.
                parent_after = self.snapshot(parent_id)
                if reject_duplicates:
                    assert not parent_after.get('_duplicates'), 'Parent contains duplicate artifact records'
                    report_hashes = list(parent_after.get('_attachment_pdf_hashes', {}).values())
                    assert len(report_hashes) == len(set(report_hashes)), 'Parent contains duplicate PDF attachments'
                    assert not set(report_hashes).intersection(parent_after.get('report', set())), 'Parent contains duplicate report PDFs across storage locations'
                changes = check_parent_artifacts(parent_before, child_before, parent_after, options)
                if options['delete']:
                    self.check_deleted(child_id)
                else:
                    self.detail(child_id)  # delete=false must leave a readable child.
                    categories = [name for name in child_before if not name.startswith('_')]
                    if not all(options[category] for category in categories):
                        child_after = self.snapshot(child_id)
                        for category in categories:
                            if not options[category]:
                                assert child_after[category] == child_before[category], f'{category}: disabled child data changed'
                return changes
            except AssertionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(settings['poll_seconds'])


def check_parent_artifacts(parent_before, child_before, parent_after, options):
    """Check actual artifact identities, not just HTTP success or item counts."""
    changes = {}
    expected_reports = parent_before.get('report', set())
    if options.get('report'):
        expected_reports = expected_reports | child_before.get('report', set())
    expected_attachments = parent_before.get('attachment', set())
    if options.get('attachment'):
        expected_attachments = expected_attachments | child_before.get('attachment', set())
    copied_report_attachments = set()
    observed_reports = set(parent_after.get('report', set()))
    if options.get('report'):
        for identity, checksum in parent_after.get('_attachment_pdf_hashes', {}).items():
            if checksum in expected_reports:
                observed_reports.add(checksum)
                if identity not in expected_attachments:
                    copied_report_attachments.add(identity)
    for category, original in parent_before.items():
        if category.startswith('_'):
            continue
        expected = original | child_before[category] if options[category] else original
        actual = parent_after[category]
        if category == 'report':
            actual = observed_reports
        elif category == 'attachment':
            actual = actual - copied_report_attachments
        missing = len(expected - actual)
        extra = len(actual - expected)
        assert not missing and not extra, f'{category}: parent artifacts differ from the selected merge options (missing {missing}, unexpected {extra})'
        changes[category] = len(actual - original)
    return changes


def login_second_opinion(config):
    from playwright.sync_api import sync_playwright

    settings = config['authentication']
    username = os.getenv(settings['username_env'])
    password = os.getenv(settings['password_env'])
    login_url = os.getenv(settings['login_url_env'])
    if not all((username, password, login_url)):
        raise RuntimeError('Configure Second Opinion username, password and login URL in the IC environment file')

    step = 'launch browser'
    try:
        with sync_playwright() as driver:
            browser = driver.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_default_timeout(settings['timeout_ms'])
                step = 'open login page'
                page.goto(login_url)
                step = 'submit username'
                page.locator(settings['username_selector']).fill(username)
                page.get_by_role('button', name=settings['continue_button'], exact=True).click()
                step = 'submit password'
                page.locator(settings['password_selector']).fill(password)
                page.get_by_role('button', name=settings['continue_button'], exact=True).click()
                step = 'wait for authenticated session'
                page.wait_for_function(
                    'key => sessionStorage.getItem(key) !== null',
                    arg=settings['session_storage_key'],
                )
                user = page.evaluate('key => JSON.parse(sessionStorage.getItem(key))',
                                     settings['session_storage_key'])
                assert str(user['user_id']) == str(config['center_id']), 'Logged-in account differs from the configured center'
                assert user['email'].casefold() == username.casefold(), 'Logged-in account differs from the configured username'
                token = page.evaluate('key => localStorage.getItem(key)', settings['token_storage_key'])
                assert token, 'Login did not issue an API token'
                return {'token': token, 'user_id': user['user_id'], 'role': user['role'],
                        'organisation_id': user.get('organisation_id')}
            finally:
                browser.close()
    except Exception as exc:
        # Playwright call logs can contain filled credentials. Never surface them.
        raise RuntimeError(f'Second Opinion login failed at {step} ({type(exc).__name__})') from None


# Configured C# merge scenarios.
ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / '.env')
with (ROOT / 'config.json').open(encoding='utf-8') as stream:
    CONFIG = json.load(stream)
SETTINGS = CONFIG['MERGE_CONFIGURED_CONFIG']
CASES = CONFIG['MERGE_TEST_CASES']
USED_IDS = set()


def decode_configured_merge(response, label):
    try:
        if 'text/event-stream' in response.headers.get('Content-Type', '').lower():
            result = []
            for block in response.text.replace('\r\n', '\n').split('\n\n'):
                data = '\n'.join(line[5:].lstrip() for line in block.splitlines() if line.startswith('data:'))
                if data and data != '[DONE]':
                    result.append(json.loads(data))
            return result
        return response.json()
    except (ValueError, TypeError):
        pytest.fail(f'{label}: response is not valid JSON.', pytrace=False)


def body_ok(body, label):
    for event in body if isinstance(body, list) else [body]:
        if isinstance(event, dict) and isinstance(event.get('response'), dict):
            status = event['response']
            assert status.get('error') in (0, False, '0'), f'{label}: API error: {status.get("message", "unknown error")}.'


def find_records(body, field):
    if isinstance(body, list):
        return [v for child in body for v in find_records(child, field)]
    if isinstance(body, dict):
        if field in body:
            return [body]
        return [v for child in body.values() for v in find_records(child, field)]
    return []


def identities(value, names):
    if isinstance(value, list):
        return set().union(*(identities(item, names) for item in value)) if value else set()
    if isinstance(value, dict):
        result = set()
        for key, item in value.items():
            if key.casefold() in names and isinstance(item, (str, int)) and str(item).strip():
                result.add(str(item))
            elif isinstance(item, (dict, list)):
                result.update(identities(item, names))
        return result
    return set()


class MergeClient:
    def __init__(self, node, scenario):
        self.node = node
        self.scenario = scenario
        self.node.api_activity = []
        self.token = os.getenv(SETTINGS['token_env'], '').removeprefix('Bearer ').strip()
        self.base = os.getenv(SETTINGS['base_url_env'], '').strip().rstrip('/')
        assert self.token, f'{scenario}: Set {SETTINGS["token_env"]} in .env.'
        assert self.base, f'{scenario}: Set {SETTINGS["base_url_env"]} in .env.'
        assert urlsplit(self.base).hostname and 'r4r-marketplace-api' not in self.base.lower(), f'{scenario}: C# base URL points to the PHP API or is invalid.'
        self.session = requests.Session()

    def request(self, method, path, *, params=None, payload=None, show=False, inputs=None, operation='C# Merge API', summary_only=False):
        url = self.base + path
        try:
            response = self.session.request(method, url, params=params, json=payload,
                headers={'Authorization': 'Bearer ' + self.token, 'Accept': 'application/json'},
                timeout=SETTINGS['timeout_seconds'], allow_redirects=False)
        except requests.RequestException as exc:
            if show:
                self.node.api_activity.append({'method': method, 'url': url, 'operation': operation,
                    'inputs': inputs or {}, 'response_message': f'Transport failed: {type(exc).__name__}'})
            pytest.fail(f'{self.scenario}: {operation} transport failed ({type(exc).__name__}); inspect case state before retrying.', pytrace=False)
        if show:
            if summary_only:
                text = f'HTTP {response.status_code}; setup response body omitted.'
            else:
                try:
                    text = json.dumps(response.json(), ensure_ascii=False)
                except ValueError:
                    text = response.text
            self.node.api_activity.append({'method': method, 'url': url, 'operation': operation,
                'backend': 'csharp', 'http_status': response.status_code, 'inputs': inputs or {},
                'response_message': text or response.reason, 'response_body': text})
        return response

    def resolve_numbers(self, pairs):
        numbers = [str(pair[k]).strip() for pair in pairs for k in ('parent_case_number', 'child_case_number')]
        if any(not n for n in numbers):
            pytest.skip(f'{self.scenario}: Configure parent_case_number and child_case_number for every pair in MERGE_TEST_CASES.')
        assert len(numbers) == len(set(numbers)), f'{self.scenario}: Parent and child case numbers must be distinct in MERGE_TEST_CASES.{self.scenario}.pairs; no API call was made.'
        params = {'limit': SETTINGS['worklist_limit'], 'offset': 0, 'fetch_sequence': 'true', 'token': self.token}
        response = self.request('GET', SETTINGS['worklist_path'].format(center_id=SETTINGS['center_id']), params=params,
                                show=False, operation='C# Unassigned worklist lookup',
                                inputs={'center_id': SETTINGS['center_id'], 'case_numbers': numbers})
        assert response.status_code == 200, f'{self.scenario}: C# worklist returned HTTP {response.status_code}.'
        body = decode_configured_merge(response, 'C# worklist')
        body_ok(body, 'C# worklist')
        events = body if isinstance(body, list) else [body]
        assert any(isinstance(event, dict) and isinstance(event.get('content'), list) for event in events), f'{self.scenario}: C# worklist response has no content list.'
        rows = find_records(body, 'case_number')
        assert len(rows) < SETTINGS['worklist_limit'], f'{self.scenario}: Worklist may be truncated; cannot safely select cases.'
        missing = [number for number in numbers if not any(str(row.get('case_number', '')).strip() == number for row in rows)]
        if missing:
            pytest.skip(f'{self.scenario}: Case number(s) {", ".join(missing)} not found among {len(rows)} C# Unassigned worklist cases for center {SETTINGS["center_id"]}; configure eligible disposable cases. No merge request was sent.')
        result = {}
        for number in numbers:
            matches = [row for row in rows if str(row.get('case_number', '')).strip() == number]
            ids = {str(row.get('case_id')) for row in matches if row.get('case_id') is not None}
            assert len(ids) == 1 and next(iter(ids)).isdigit(), f'{self.scenario}: Case number {number} has missing or ambiguous case IDs.'
            case_id = next(iter(ids))
            if case_id in USED_IDS:
                pytest.skip(f'{self.scenario}: Case number {number} was already used in a merge during this run; configure a fresh case.')
            data = self.detail(case_id, number, show=False, missing_ok=True)
            if data is None:
                pytest.skip(f'{self.scenario}: Case number {number} (case_id {case_id}) was not found by the C# case detail API.')
            case = data.get('case', {})
            assert str(case.get('case_id')) == case_id and str(case.get('case_number')) == number, f'{self.scenario}: C# detail returned a different case.'
            center_id = str(case.get('img_center_id') or '').strip()
            assert center_id.isdigit(), f'{self.scenario}: Case {number} detail has no valid imaging center ID.'
            if case.get('case_status') != 'unassigned':
                pytest.skip(f'{self.scenario}: Case number {number} is not Unassigned according to C# case detail.')
            result[number] = {'number': number, 'id': case_id, 'center_id': center_id, 'detail': data}
        return result

    def detail(self, case_id, number, *, show, missing_ok=False):
        path = SETTINGS['detail_path'].format(case_id=quote(str(case_id), safe=''))
        response = self.request('GET', path, show=show, summary_only=missing_ok, operation='C# case detail lookup' if missing_ok else 'C# case detail after action', inputs={'case_id': case_id, 'case_number': number})
        if missing_ok and response.status_code == 404:
            return None
        assert response.status_code == 200, f'{self.scenario}: Case {case_id} detail returned HTTP {response.status_code}.'
        body = decode_configured_merge(response, 'C# case detail')
        data = body.get('data') if isinstance(body, dict) else None
        if missing_ok and isinstance(body, dict) and not (isinstance(data, dict) and isinstance(data.get('case'), dict)):
            meta = body.get('response', {})
            if isinstance(meta, dict) and meta.get('error') in (1, True, '1'):
                return None
        assert isinstance(body, dict) and isinstance(body.get('data'), dict) and isinstance(body['data'].get('case'), dict), f'{self.scenario}: C# detail is missing data.case for case {case_id}.'
        return body['data']

    def search(self, parent, child):
        if parent['center_id'] != child['center_id']:
            pytest.skip(f'{self.scenario}: Parent and child belong to different imaging centers; no merge request was sent.')
        path = SETTINGS['search_path'].format(parent_number=quote(parent['number'], safe=''), child_number=quote(child['number'], safe=''), center_id=quote(parent['center_id'], safe=''), mode=SETTINGS['mode'])
        response = self.request('GET', path, show=False, operation='C# merge eligibility search', inputs={'parent_case_number': parent['number'], 'parent_case_id': parent['id'], 'child_case_number': child['number'], 'child_case_id': child['id'], 'center_id': parent['center_id']})
        if self.scenario == 'MERGE_001':
            try:
                response_body = response.json()
            except ValueError:
                response_body = None
            envelope = response_body.get('response') if isinstance(response_body, dict) else None
            message = envelope.get('message') if isinstance(envelope, dict) else None
            self.node.api_activity.append({'operation': 'C# merge eligibility search', 'method': 'GET',
                                           'backend': 'csharp', 'message_only': True,
                                           'response_message': str(message or response.reason or 'No response message')})
        assert response.status_code == 200, f'{self.scenario}: C# merge search returned HTTP {response.status_code}.'
        body = decode_configured_merge(response, 'C# merge search')
        assert isinstance(body, dict) and isinstance(body.get('response'), dict), f'{self.scenario}: C# merge search is missing its application result.'
        body_ok(body, 'C# merge search')
        assert isinstance(body, dict) and isinstance(body.get('Casedetail'), list), f'{self.scenario}: C# merge search is missing Casedetail.'
        if not any(str(row.get('CaseId')) == child['id'] and str(row.get('CaseNumber')) == child['number'] for row in body['Casedetail'] if isinstance(row, dict)):
            pytest.skip(f'{self.scenario}: Child case {child["number"]} is not eligible for parent case {parent["number"]} according to C# merge search.')

    def snapshot(self, case, *, show):
        data = self.detail(case['id'], case['number'], show=show)
        prior_path = SETTINGS['priors_path'].format(case_id=case['id'])
        response = self.request('GET', prior_path, show=show, operation='C# prior studies after action', inputs={'case_id': case['id'], 'case_number': case['number']})
        assert response.status_code == 200, f'{self.scenario}: Prior studies returned HTTP {response.status_code}.'
        priors = decode_configured_merge(response, 'C# prior studies')
        body_ok(priors, 'C# prior studies')
        return {'scan': identities(data.get('study', {}), {'study_instance_id'}) | identities(priors, {'study_instance_id'}),
                'attachment': identities(data.get('documents', {}), {'url', 'file_url', 'fileurl', 'attachment_url'}),
                'report': identities(data.get('reports', {}), {'pdf_link', 'report_link', 'report_publish_queue_link', 'url'}),
                'status': {k: data['case'].get(k) for k in ('case_status', 'status', 'sub_status')}}

    def merge(self, parent, child, options, payload=None):
        data = payload if payload is not None else {'MergeCaseInfo': [{
            'CaseId': str(child['id']),
            'Scan': options['scan'],
            'Attachment': options['attachment'],
            'Collaboration': options['collaboration'],
            'Report': options['report'],
            'Delete': options['delete'],
        }]}
        path = SETTINGS['merge_path'].format(parent_case_id=quote(parent['id'], safe=''))
        return self.request('POST', path, payload=data, show=True, inputs={'parent_case_id': parent['id'], 'parent_case_number': parent['number'], 'child_case_id': child['id'], 'child_case_number': child['number'], 'body': data})


def succeeded(response, label):
    assert response.status_code == 200, f'{label}: C# merge returned HTTP {response.status_code}; expected 200.'
    body = decode_configured_merge(response, label)
    assert isinstance(body, dict) and isinstance(body.get('response'), dict), f'{label}: C# response is missing its application result.'
    body_ok(body, label)


def rejected(response, label):
    assert response.status_code in (200, 400, 404, 422), f'{label}: expected validation rejection; got HTTP {response.status_code}.'
    body = decode_configured_merge(response, label)
    if response.status_code == 200:
        assert isinstance(body, dict) and isinstance(body.get('response'), dict) and body['response'].get('error') not in (None, 0, False, '0', ''), f'{label}: HTTP 200 did not contain a C# application error.'


def options(*, report=True, delete=False):
    return {'scan': True, 'attachment': True, 'report': report, 'collaboration': False, 'delete': delete}


def assert_unchanged(before, after, label):
    for key in ('scan', 'attachment', 'report', 'status'):
        assert before[key] == after[key], f'{label}: {key} changed after the rejected request.'


def require_verifiable(parent_snapshot, child_snapshot, selected, scenario):
    for category in ('scan', 'attachment', 'report'):
        if not child_snapshot[category] - parent_snapshot[category]:
            pytest.skip(f'{scenario}: Child has no distinct {category} identity visible in the C# detail API; no merge was sent.')


def verify_artifacts(before, child, after, selected, scenario):
    for category in ('scan', 'attachment', 'report'):
        expected = before[category] | child[category] if selected[category] else before[category]
        assert after[category] == expected, f'{scenario}: {category} artifacts do not match the selected merge options (missing {len(expected - after[category])}, unexpected {len(after[category] - expected)}).'


@pytest.mark.live
@pytest.mark.parametrize('scenario', sorted(CASES))
def test_configured_merge(scenario, request):
    spec = CASES[scenario]
    request.node.user_properties.extend([('report_case_id', scenario), ('report_description', spec['description']), ('Test Scenario', spec['description']), ('Expected Result', spec['expected'])])
    pairs = spec['pairs']
    expected_pairs = 1
    assert len(pairs) == expected_pairs, f'{scenario}: Configure exactly {expected_pairs} case pair(s).'
    if any(not str(pair.get(key) or '').strip() for pair in pairs for key in ('parent_case_number', 'child_case_number')):
        pytest.skip(f'{scenario}: Set parent_case_number and child_case_number in MERGE_TEST_CASES.{scenario}.pairs in config.json.')
    api = MergeClient(request.node, scenario)
    found = api.resolve_numbers(pairs)
    prepared = []
    for pair in pairs:
        parent = found[str(pair['parent_case_number']).strip()]
        child = found[str(pair['child_case_number']).strip()]
        api.search(parent, child)
        prepared.append((parent, child))
    if scenario == 'MERGE_001':
        return
    snapshots = [(api.snapshot(parent, show=False), api.snapshot(child, show=False)) for parent, child in prepared]
    if scenario in ('MERGE_002', 'MERGE_003'):
        selected = options(report=scenario == 'MERGE_002')
        require_verifiable(*snapshots[0], selected, scenario)
        parent, child = prepared[0]
        USED_IDS.update((parent['id'], child['id']))
        succeeded(api.merge(parent, child, selected), scenario)
        after = api.snapshot(parent, show=True)
        verify_artifacts(*snapshots[0], after, selected, scenario)
        if scenario == 'MERGE_003':
            child_after = api.snapshot(child, show=True)
            assert child_after['report'] == snapshots[0][1]['report'], f'{scenario}: disabled child report data changed.'
            assert child_after['status'] == snapshots[0][1]['status'], f'{scenario}: child case status changed unexpectedly.'
    else:
        parent, child = prepared[0]
        variants = [('invalid parent', {'parent': {**parent, 'id': str(SETTINGS['invalid_case_id'])}}), ('invalid child', {'child': {**child, 'id': str(SETTINGS['invalid_case_id'])}}), ('identical IDs', {'child': parent})] if scenario == 'MERGE_004' else [('missing mergeCaseInfo', {'payload': {}})]
        for label, changes in variants:
            response = api.merge(changes.get('parent', parent), changes.get('child', child), options(), payload=changes.get('payload'))
            after_parent = api.snapshot(parent, show=scenario != 'MERGE_004')
            after_child = api.snapshot(child, show=scenario != 'MERGE_004')
            assert_unchanged(snapshots[0][0], after_parent, f'{scenario} {label} parent')
            assert_unchanged(snapshots[0][1], after_child, f'{scenario} {label} child')
            rejected(response, f'{scenario} {label}')
