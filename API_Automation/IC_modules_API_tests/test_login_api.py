"""Login and authentication API tests."""

import pytest

from ic_modules_api_support import (
    GATEWAY_BASE_URL,
    LOGIN_API_CONFIG,
    LOGIN_BASE_URL,
    api_context,
    assert_expected_response,
    auth0_configuration_diagnostic,
    checked_api_call,
    get_setting,
    password_login_payload,
    pytest,
    quote,
    social_registration_email,
    verify_response,
)

pytestmark = pytest.mark.usefixtures("capture_swagger_http")


def test_PTC_001_list_roles(api_context, record_property):
    response = checked_api_call(api_context.get,
        f"{LOGIN_BASE_URL}/login/list_roles",
        params={"email": LOGIN_API_CONFIG["role_lookup_email"]},
    )
    verify_response(response, record_property)

def test_PTC_002_auth0_token(api_context, record_property):
    payload = {
        "code": get_setting("AUTH0_CODE", ""),
        "code_verifier": get_setting("AUTH0_CODE_VERIFIER", ""),
    }
    if any(not isinstance(value, str) or not value.strip() for value in payload.values()):
        pytest.skip("Provide a fresh AUTH0_CODE and matching AUTH0_CODE_VERIFIER in .env")

    response = checked_api_call(api_context.post,
        f"{LOGIN_BASE_URL}/get_auth0_tocken_from_authorization_code",
        data=payload,
    )
    body = verify_response(
        response, record_property,
        failure_hint=(
            "PTC_002 needs a fresh unused AUTH0_CODE and its matching "
            "AUTH0_CODE_VERIFIER; captured codes "
            "cannot be reused after exchange"
        ),
    )
    # Configure a dotted path if the API wraps its token, e.g. content.access_token.
    token = body
    for part in get_setting("LOGIN_TOKEN_PATH", LOGIN_API_CONFIG["token_path"]).split("."):
        token = token.get(part) if isinstance(token, dict) else None
    assert isinstance(token, str) and token.strip(), "Expected a non-empty access token"

def test_PTC_003_auth0_login(api_context, record_property):
    diagnostic = auth0_configuration_diagnostic()
    record_property("auth_configuration", diagnostic)
    response = checked_api_call(api_context.post,
        f"{LOGIN_BASE_URL}/auth0_login",
        data={"email": LOGIN_API_CONFIG["auth0_email"], "role": LOGIN_API_CONFIG["auth0_role"]},
    )
    verify_response(response, record_property, failure_hint=diagnostic)

def test_PTC_004_password_login(api_context, record_property):
    response = checked_api_call(api_context.post,
        f"{LOGIN_BASE_URL}/login",
        data=password_login_payload(),
    )
    verify_response(
        response, record_property,
        failure_hint=(
            "Check IC_EMAIL / IC_PASSWORD and LOGIN_ROLE. HTTP 200 alone does "
            "not mean login succeeded"
        ),
    )

def test_PTC_005_get_notify_options(api_context, record_property):
    response = checked_api_call(api_context.post,
        f"{LOGIN_BASE_URL}/login/get_notify_options",
        data={"email": LOGIN_API_CONFIG["verification_email"], "role": LOGIN_API_CONFIG["verification_role"]},
    )
    verify_response(response, record_property)

def test_PTC_006_check_account_verify(api_context, record_property):
    response = checked_api_call(api_context.get,
        f"{LOGIN_BASE_URL}/login/check_account_verify/{quote(LOGIN_API_CONFIG['verification_email'], safe='')}/{LOGIN_API_CONFIG['verification_role']}",
    )
    verify_response(response, record_property)

def test_PTC_007_social_register(api_context, record_property):
    email = social_registration_email()
    record_property("registration_email", email)
    print(f"Registration email: {email}")
    response = checked_api_call(api_context.post,
        f"{GATEWAY_BASE_URL}/php/api/v2/consumer/social_register",
        data={
            "email_id": email,
            "registration_source": LOGIN_API_CONFIG["registration_source"],
        },
    )
    verify_response(
        response, record_property,
        failure_hint=(
            "Gateway authentication: set LOGIN_PTC_007_AUTH_TOKEN or "
            "LOGIN_PTC_007_STORAGE_STATE from the successful Postman/browser request; "
            "LOGIN_GATEWAY_AUTH_TOKEN is the shared gateway fallback. "
            "A fresh plus-address email is generated for every request. "
            "If the API says Consumer mail already exists, check whether the "
            "server treats plus aliases as the same mailbox"
        ),
    )

def test_PTC_008_logout(api_context, record_property):
    response = checked_api_call(api_context.post,
        f"{GATEWAY_BASE_URL}/api/auth/logout", max_redirects=0,
    )
    record_property("actual_status_code", response.status)
    record_property("expected_status", "200/204/302/303")
    assert response.status in (200, 204, 302, 303), (
        f"Expected logout success, received HTTP {response.status}. "
        "Check LOGIN_PTC_008_AUTH_TOKEN or LOGIN_PTC_008_STORAGE_STATE; "
        f"server Allow={response.headers.get('allow', '[not provided]')}"
    )
    if response.status in (302, 303):
        assert response.headers.get("location"), "Expected logout redirect Location header"
    elif response.status == 200:
        if "json" in response.headers.get("content-type", "").lower():
            verify_response(response, record_property)
        else:
            marker = get_setting("LOGIN_PTC_008_RESPONSE_CONTAINS", "")
            assert marker, "Set LOGIN_PTC_008_RESPONSE_CONTAINS to a confirmed logout success marker"
            assert marker in response.text(), "Expected logout success marker in response"

def test_PTC_009_gateway_auth0_login(api_context, record_property):
    response = checked_api_call(api_context.post,
        f"{GATEWAY_BASE_URL}/php/api/v3/auth0_login",
        data={"email": LOGIN_API_CONFIG["consumer_email"], "role": LOGIN_API_CONFIG["consumer_role"]},
    )
    body = verify_response(
        response, record_property,
        failure_hint=(
            "Gateway authentication: set LOGIN_PTC_009_AUTH_TOKEN or "
            "LOGIN_PTC_009_STORAGE_STATE for the patient account; "
            "LOGIN_GATEWAY_AUTH_TOKEN is the shared gateway fallback"
        ),
    )
    content = body.get("content") if isinstance(body, dict) else None
    assert isinstance(content, dict), "Expected login content object"
    assert_expected_response(content.get("email_id"), LOGIN_API_CONFIG["consumer_email"], label=lambda: ("Unexpected login account"))
    assert_expected_response(content.get("role"), "consumer", label=lambda: ("Expected consumer login role"))
    assert_expected_response(content.get("status"), 1, label=lambda: ("Expected active consumer account"))
    assert isinstance(content.get("consumer_guid"), str) and content["consumer_guid"].strip(), (
        "Expected non-empty consumer GUID"
    )
