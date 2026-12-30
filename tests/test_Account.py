"""Account API contract tests. See README.md before running against UAT."""
import copy
import json
import os
from pathlib import Path

import pytest
import requests


CONFIG = json.loads((Path(__file__).resolve().parents[1] / "config.json").read_text(encoding="utf-8"))["ACCOUNT_CONFIG"]
ADDRESS_PATH = "/api/v2/settings/user/address/{}"
PASSWORD_PATH = "/api/v2/user/change_password/{}"


def pytest_generate_tests(metafunc):
    if "required_address_field" in metafunc.fixturenames:
        metafunc.parametrize("required_address_field", CONFIG["required_address_fields"])


@pytest.fixture
def token():
    value = os.getenv("Bearer_Token")
    if not value:
        pytest.skip("Set Bearer_Token to a valid bearer token")
    return value.removeprefix("Bearer ").strip()


@pytest.fixture
def passwords():
    old, new = os.getenv("ACCOUNT_OLD_PASSWORD"), os.getenv("ACCOUNT_NEW_PASSWORD")
    if not old or not new:
        pytest.skip("Set ACCOUNT_OLD_PASSWORD and ACCOUNT_NEW_PASSWORD")
    return old, new


@pytest.fixture
def restricted_id():
    value = CONFIG.get("restricted_user_id")
    if not value:
        pytest.skip("Configure restricted_user_id for an account inaccessible to the token")
    return value


def base_url():
    value = os.getenv("ACCOUNT_BASE_URL", "").strip()
    if not value:
        pytest.fail("Set ACCOUNT_BASE_URL in the project .env or the environment")
    return value.rstrip("/")


def call(request, path, payload, token=None, url=None):
    url = url or base_url() + path
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    method = "PUT" if not url_is_login(url) else "POST"
    inputs = ({**redact(payload), CONFIG["login"]["password_field"]: "[REDACTED]"}
              if url_is_login(url) else redact(payload))
    entry = record_request(request, method, url, inputs)
    try:
        response = requests.request(method, url, json=payload, headers=headers,
                                    timeout=CONFIG["timeout_seconds"])
    except requests.RequestException:
        entry["message"] = entry["response_message"] = "Request failed before a response was received"
        raise
    record_response(entry, response, include_body=True)

    return response


def record_request(request, method, url, inputs):
    entry = {"method": method, "url": url.split("?")[0], "inputs": inputs,
             "status": None, "message": "No response received",
             "response_message": "No response received"}
    if not hasattr(request.node, "api_calls"):
        request.node.api_calls = []
    request.node.api_calls.append(entry)
    if not hasattr(request.node, "api_activity"):
        request.node.api_activity = []
    request.node.api_activity.append(entry)
    return entry


def record_response(entry, response, include_body=False):
    entry["status"] = response.status_code
    entry["http_status"] = response.status_code
    entry["message"] = response.reason
    try:
        body = redact(response.json())
    except ValueError:
        body = None
    message = body.get("response", {}) if isinstance(body, dict) else {}
    message = message.get("message") or message.get("sys_msg") if isinstance(message, dict) else None
    if not message and isinstance(body, dict):
        message = body.get("message")
    entry["response_message"] = message or response.reason or "No API message"
    if include_body:
        entry["response_body"] = body if body is not None else "Response was not JSON"


def url_is_login(url):
    return bool(CONFIG["login"]["url"]) and url == CONFIG["login"]["url"]


def redact(value):
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if any(s in k.lower() for s in ("password", "token", "authorization"))
                    else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def address(request, token, payload=None, user_id=None):
    return call(request, ADDRESS_PATH.format(user_id or CONFIG["address_user_id"]),
                copy.deepcopy(CONFIG["address"]) if payload is None else payload, token)


def password(request, token, old, new, user_id=None):
    return call(request, PASSWORD_PATH.format(user_id or CONFIG["password_user_id"]),
                {"old_password": old, "new_password": new}, token)


def assert_status(response, expected):
    assert response.status_code in expected, f"Expected HTTP {', '.join(map(str, expected))}; actual HTTP {response.status_code}"


def assert_json_response(response, expected):
    assert_status(response, (200,))
    try:
        body = response.json()
    except ValueError:
        raise AssertionError("Expected a JSON response; response was not valid JSON") from None
    assert body == expected, "Expected the configured success JSON response; actual response differs"


def assert_validation_error(response):
    assert_status(response, (200,))
    try:
        body = response.json()
    except ValueError:
        raise AssertionError("Expected a JSON validation response; response was not valid JSON") from None
    assert isinstance(body, dict) and isinstance(body.get("response"), dict), "Expected response to contain a JSON object named response"
    error = body["response"].get("error")
    assert type(error) is int and error == 1, f"Expected response.error to be integer 1; actual value: {error!r}"



def assert_address_field_success(response):
    assert_status(response, (200,))
    try:
        body = response.json()
    except ValueError:
        raise AssertionError('Expected a JSON response for address update') from None
    envelope = body.get('response') if isinstance(body, dict) else None
    actual = envelope.get('error') if isinstance(envelope, dict) else None
    expected = CONFIG['address_field_expected_error']
    assert type(actual) is type(expected) and actual == expected, (
        f'Expected response.error={expected!r} for address update; actual value: {actual!r}')


def assert_unauthorized(response):
    assert_status(response, (401,))


@pytest.mark.live
def test_TC_001_valid_address(request, token):
    assert_json_response(address(request, token), CONFIG["address_success_response"])
    # UI verification is outside this API suite; optional API read-back is separate.


@pytest.mark.live
def test_TC_001_address_readback(request, token):
    path = CONFIG.get("address_read_path")
    if not path:
        pytest.skip("Configure address_read_path to verify persisted address through GET")
    url = base_url() + path.format(CONFIG["address_user_id"])
    entry = record_request(request, "GET", url, {})
    try:
        response = requests.get(url, headers={"Authorization": "Bearer " + token},
                                timeout=CONFIG["timeout_seconds"])
    except requests.RequestException:
        entry["message"] = entry["response_message"] = "Request failed before a response was received"
        raise
    record_response(entry, response)
    assert_status(response, (200,))
    result = response.json()
    result = result.get("content", result)
    assert isinstance(result, dict), "Address response content must be an object"
    for key, value in CONFIG["address"].items():
        assert result.get(key) == value, f"Address field {key} did not match"


@pytest.mark.live
@pytest.mark.parametrize("empty", [False, True], ids=["missing", "empty"])
def test_TC_002_required_address(request, token, required_address_field, empty):
    payload = copy.deepcopy(CONFIG["address"])
    if empty:
        payload[required_address_field] = ""
    else:
        del payload[required_address_field]
    response = address(request, token, payload)
    assert_validation_error(response)


@pytest.mark.live
@pytest.mark.parametrize("case,field,config_key", [("TC_003", "postal_code", "postal_code_test_value"),
                                                    ("TC_004", "mobile_number", "mobile_number_test_value")],
                         ids=["TC_003", "TC_004"])
def test_configured_address_fields(request, token, case, field, config_key):
    payload = copy.deepcopy(CONFIG["address"])
    payload[field] = CONFIG[config_key]
    assert_address_field_success(address(request, token, payload))


@pytest.mark.live
def test_TC_005_invalid_address_user(request, token):
    assert_validation_error(address(request, token, user_id=CONFIG["nonexistent_user_id"]))


@pytest.mark.live
@pytest.mark.parametrize("auth", [None, "invalid-token"], ids=["missing", "invalid"])
def test_TC_006_address_auth(request, auth):
    assert_unauthorized(address(request, auth))



@pytest.mark.live
def test_TC_007_incorrect_old_password(request, token, passwords):
    assert_validation_error(password(request, token, CONFIG["incorrect_old_password"], passwords[1]))


@pytest.mark.live
@pytest.mark.parametrize("field", ["old_password", "new_password"])
@pytest.mark.parametrize("empty", [False, True], ids=["missing", "empty"])
def test_TC_008_required_password(request, token, passwords, field, empty):
    payload = {"old_password": passwords[0], "new_password": passwords[1]}
    if empty:
        payload[field] = ""
    else:
        del payload[field]
    assert_validation_error(call(request, PASSWORD_PATH.format(CONFIG["password_user_id"]), payload, token))


@pytest.mark.live
def test_TC_009_invalid_new_password(request, token, passwords):
    assert_validation_error(password(request, token, passwords[0], CONFIG["invalid_new_password"]))


@pytest.mark.live
def test_TC_010_invalid_password_user(request, token, passwords):
    assert_validation_error(password(request, token, *passwords, user_id=CONFIG["nonexistent_user_id"]))


@pytest.mark.live
@pytest.mark.parametrize("auth", [None, "invalid-token"], ids=["missing", "invalid"])
def test_TC_011_password_auth(request, passwords, auth):
    assert_unauthorized(password(request, auth, *passwords))


@pytest.mark.live
def test_TC_012_restricted_password(request, token, passwords, restricted_id):
    assert_validation_error(password(request, token, *passwords, user_id=restricted_id))

# Offline contract checks for this module.
import sys as _contract_sys
from types import SimpleNamespace
from unittest.mock import Mock
import swagger_report
module = _contract_sys.modules[__name__]

@pytest.mark.omit_from_html_report
def test_account_request_and_actual_message_are_captured_and_redacted(monkeypatch):
    monkeypatch.setenv('ACCOUNT_BASE_URL', 'https://example.test')
    response = Mock(status_code=200, reason='OK')
    response.json.return_value = {'response': {'error': 0, 'message': 'Account updated'}, 'token': 'response-secret'}
    monkeypatch.setattr(module.requests, 'request', Mock(return_value=response))
    node = SimpleNamespace(api_calls=[], originalname='test_TC_001_valid_address')
    module.call(SimpleNamespace(node=node), '/api/account/11', {'city': 'Chennai', 'old_password': 'password-secret'}, 'token-secret')
    entry = node.api_activity[0]
    assert entry['method'] == 'PUT' and entry['url'] == 'https://example.test/api/account/11'
    assert entry['inputs']['city'] == 'Chennai' and entry['inputs']['old_password'] == '[REDACTED]'
    assert entry['response_message'] == 'Account updated' and entry['http_status'] == 200
    assert entry['response_body']['token'] == '[REDACTED]'
    assert all(secret not in str(entry) for secret in ('password-secret', 'token-secret', 'response-secret'))


@pytest.mark.omit_from_html_report
def test_consolidated_report_uses_account_api_calls_fallback():
    calls = [{'method': 'PUT', 'url': 'https://example.test/account/11', 'status': 200,
              'inputs': {'city': 'Chennai'}, 'response_message': 'Account updated'}]
    item = SimpleNamespace(path=Path('/tmp/test_Account.py'), nodeid='tests/test_Account.py::test_account',
        name='test_account', function=SimpleNamespace(__doc__='Account update'),
        callspec=SimpleNamespace(params={}, id=''), user_properties=[], api_calls=calls,
        config=SimpleNamespace(_all_test_results=[]), get_closest_marker=lambda name: None)
    for when in ('setup', 'call', 'teardown'):
        swagger_report._collect_all_test_result(item, SimpleNamespace(when=when, outcome='passed', duration=0.1, longreprtext=''))
    row = item.config._all_test_results[0]['api_activity'][0]
    assert row['url'].endswith('/account/11') and row['http_status'] == 200
    assert row['inputs']['city'] == 'Chennai' and row['response_message'] == 'Account updated'
    html = swagger_report.render_report(item.config._all_test_results)
    assert '/account/11' in html and 'Chennai' in html and 'Account updated' in html


@pytest.mark.omit_from_html_report
def test_account_suite_and_report_use_root_configuration():
    config = json.loads((Path(__file__).resolve().parents[1] / 'config.json').read_text(encoding='utf-8'))
    assert CONFIG == config['ACCOUNT_CONFIG']
    assert swagger_report.account_test_metadata('test_TC_001_valid_address', config['ACCOUNT_CONFIG']['required_address_fields']) == ('TC-001', 'Update address with valid details')


@pytest.mark.omit_from_html_report
def test_account_report_ids_are_stable_and_descriptions_correct():
    assert swagger_report.account_test_metadata('test_configured_address_fields[TC_003]') == ('TC-015', 'Update address with the configured postal code')
    assert swagger_report.account_test_metadata('test_configured_address_fields[TC_004]') == ('TC-016', 'Update address with the configured mobile number')
    assert swagger_report.account_test_metadata('test_TC_001_valid_address') == ('TC-001', 'Update address with valid details')


@pytest.mark.omit_from_html_report
def test_account_report_uses_explicit_number_not_subset_position():
    item = {'section': 'Account', 'title': 'Update address with the configured postal code', 'case_id': 'TC-015',
            'name': 'Update address with the configured postal code', 'result': 'failed', 'duration': 0,
            'properties': {'report_case_id': 'TC-015'}, 'api_activity': []}
    html = swagger_report.render_report([item])
    assert '<span class="testcase">TC-015</span>' in html
    assert 'Update address with the configured postal code' in html
    assert '<span class="testcase">TC-001</span>' not in html


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize('field,key', [('postal_code', 'postal_code_test_value'),
                                      ('mobile_number', 'mobile_number_test_value')])
def test_configured_address_values_accept_error_zero(monkeypatch, field, key):
    response = Mock(status_code=200)
    response.json.return_value = {'response': {'error': 0}}
    send = Mock(return_value=response)
    monkeypatch.setattr(module, 'address', send)
    module.test_configured_address_fields(SimpleNamespace(), 'token', 'case', field, key)
    assert send.call_args.args[2][field] == module.CONFIG[key]


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize('status,error', [(200, 1), (200, '0'), (400, 0), (500, 0)])
def test_address_values_do_not_pass_wrong_response(status, error):
    response = Mock(status_code=status)
    response.json.return_value = {'response': {'error': error}}
    with pytest.raises(AssertionError):
        module.assert_address_field_success(response)



@pytest.mark.omit_from_html_report
def test_consolidated_report_registers_account_metadata_and_excludes_offline_checks():
    live = SimpleNamespace(path=Path('/tmp/test_Account.py'), name='test_configured_address_fields[TC_003]',
                           user_properties=[], get_closest_marker=lambda name: None)
    offline = SimpleNamespace(path=Path('/tmp/test_Account.py'), name='test_account_report_ids_are_stable_and_descriptions_correct',
                              user_properties=[], get_closest_marker=lambda name: True)
    config = SimpleNamespace(getoption=lambda option: True)
    swagger_report.pytest_collection_modifyitems(config, [live, offline])
    assert dict(live.user_properties)['report_case_id'] == 'TC-015'
    assert dict(live.user_properties)['report_description'] == 'Update address with the configured postal code'
    assert 'response.error=0' in dict(live.user_properties)['Expected Result']
    assert offline.user_properties == []
