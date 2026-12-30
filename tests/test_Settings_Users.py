"""Admin user lifecycle API checks driven by config.json and environment."""

import copy
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
import requests
from dotenv import load_dotenv

with (Path(__file__).resolve().parents[1] / "config.json").open(encoding="utf-8") as config_file:
    _config_file = json.load(config_file)
CONFIG = _config_file["CONFIG"]
_LIVE_SETTINGS = _config_file["LIVE_CASE_INPUTS"].get("settings", {})
if _LIVE_SETTINGS.get("test_emails"):
    CONFIG["settings_users"]["test_emails"] = _LIVE_SETTINGS["test_emails"]
if _LIVE_SETTINGS.get("search_test_emails"):
    CONFIG["settings_users"]["search_test_emails"] = _LIVE_SETTINGS["search_test_emails"]
if _LIVE_SETTINGS.get("test_cases"):
    CONFIG["settings_users"]["test_cases"] = _LIVE_SETTINGS["test_cases"]


load_dotenv(Path(__file__).resolve().parents[1] / ".env")
SETTINGS = CONFIG["settings_users"]
NEWLY_ADDED_USER_EMAIL = None
pytestmark = pytest.mark.live


@pytest.fixture
def api_activity(request):
    calls = []
    request.node.api_activity = calls

    def add_call(call):
        calls.append(call)

    def append_response_message(message):
        if not calls:
            raise RuntimeError("Cannot add a response message before an API call.")
        current = calls[-1].get("response_message", "")
        calls[-1]["response_message"] = f"{current}\n{message}" if current else message

    def append_inputs(inputs):
        if not calls:
            raise RuntimeError("Cannot add inputs before an API call.")
        calls[-1].setdefault("inputs", {}).update(inputs)

    add_call.append_response_message = append_response_message
    add_call.append_inputs = append_inputs
    add_call.calls = calls
    return add_call


@pytest.fixture(autouse=True)
def keep_primary_api_activity(request, api_activity):
    """Show the test action, hiding setup and verification calls from the report."""
    yield
    read_only_actions = {
        "test_get_ic_user_list": "Get IC user list",
        "test_search_user": "Get user list for search",
    }
    primary_read = read_only_actions.get(request.node.originalname)
    if primary_read:
        api_activity.calls[:] = [
            call for call in api_activity.calls
            if call.get("operation") == primary_read
        ]
    else:
        action_calls = [
            call for call in api_activity.calls
            if str(call.get("method", "")).upper() != "GET"
        ]
        # If setup failed before the main action, retain its last API call so
        # the report shows what the test actually reached.
        api_activity.calls[:] = action_calls or api_activity.calls[-1:]


@pytest.fixture
def settings_user_context():
    if os.getenv("RUN_SETTINGS_USERS") != "1":
        pytest.skip("Set RUN_SETTINGS_USERS=1 to enable live Settings Users API tests")
    token = os.getenv("UAT_API_TOKEN", "").strip()
    analytics_base = os.getenv("ANALYTICS_UAT_BASE_URL", "").strip().rstrip("/")
    web_base = os.getenv("UAT_BASE_URL", "").strip().rstrip("/")
    assert token and analytics_base and web_base, (
        "Set UAT_API_TOKEN, ANALYTICS_UAT_BASE_URL and UAT_BASE_URL in .env or environment"
    )
    scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
    with requests.Session() as session:
        session.headers["Authorization"] = f"{scheme} {token}" if scheme else token
        yield session, analytics_base, web_base


def value_at_path(value, path):
    for key in path:
        assert isinstance(value, dict) and key in value, (
            f"API response is missing configured field path {path!r}"
        )
        value = value[key]
    return value


def url_for(base_url, path, **values):
    return base_url.rstrip("/") + "/" + path.format(**values).lstrip("/")


def render_config(value, values):
    if isinstance(value, dict):
        return {key: render_config(item, values) for key, item in value.items()}
    if isinstance(value, list):
        return [render_config(item, values) for item in value]
    if isinstance(value, str):
        for key, replacement in values.items():
            if value == "{" + key + "}":
                return replacement
        return value.format(**values)
    return value


def try_user_rows(body):
    content = value_at_path(body, SETTINGS["user_list_path"])
    if isinstance(content, list):
        return content
    if isinstance(content, dict):
        for key in SETTINGS["user_list_keys"]:
            rows = content.get(key)
            if isinstance(rows, list):
                return rows
    return None


def user_rows(body):
    rows = try_user_rows(body)
    if rows is not None:
        return rows
    pytest.fail("User list response did not contain a configured list of users")


def selected_user_fields(body, operation, focus_email=None):
    if operation in {
        "Check user does not exist", "Search user", "Verify user after edit",
        "Verify user deleted", "Get IC user list",
    }:
        rows = try_user_rows(body) or []
        if focus_email:
            user = matching_user(rows, focus_email)
            rows = [user] if user is not None else []
        return {
            "response": value_at_path(body, SETTINGS["response_metadata_path"]),
            "users": [
                {field: row.get(field) for field in SETTINGS["search_fields"]}
                for row in rows if isinstance(row, dict)
            ],
        }
    metadata = body.get("response") if isinstance(body, dict) else None
    result = {"response": metadata}
    if isinstance(body, dict) and body.get("message") is not None:
        result["message"] = body["message"]
    return result


def api_response_reason(value):
    """Extract the API's human-readable error or success reason for assertions/reports."""
    preferred_keys = (
        "error_description", "error_message", "detail", "sys_msg",
        "message", "errors",
    )
    if isinstance(value, dict):
        for key in preferred_keys:
            candidate = value.get(key)
            if candidate in (None, "", 0, False):
                continue
            if isinstance(candidate, (str, int, float)):
                return str(candidate).strip()
            if key == "errors":
                return json.dumps(candidate, ensure_ascii=False, sort_keys=True)
            nested = api_response_reason(candidate)
            if nested:
                return nested
        for candidate in value.values():
            nested = api_response_reason(candidate)
            if nested:
                return nested
    elif isinstance(value, list):
        reasons = [api_response_reason(item) for item in value]
        return "; ".join(reason for reason in reasons if reason)
    return ""


def call_api(session, base_url, api_name, operation, api_activity, *, payload=None,
             user_id=None, expected_statuses=None, check_response=True,
             focus_email=None):
    method = SETTINGS["methods"][api_name]
    path_values = {"admin_id": SETTINGS["admin_id"]}
    if user_id is not None:
        path_values["user_id"] = user_id
    url = url_for(base_url, SETTINGS["paths"][api_name], **path_values)
    try:
        response = session.request(
            method, url, json=payload,
            timeout=CONFIG["request_timeout_seconds"],
        )
    except requests.RequestException as exc:
        api_activity({
            "operation": operation, "method": method, "url": url,
            "inputs": payload or None, "http_status": "",
            "response_message": str(exc),
        })
        raise
    try:
        body = response.json()
    except ValueError:
        body = None
        summary = response.text
        api_reason = response.text.strip()
    else:
        api_reason = api_response_reason(body)
        try:
            report_body = (
                body
                if operation == "Add user with registered email"
                else selected_user_fields(body, operation, focus_email)
            )
        except AssertionError:
            # Keep a useful report row even when the body lacks fields the test
            # expected. Avoid dumping unrelated user records into the report.
            report_body = {"api_reason": api_reason or "Expected response fields were missing"}
        if api_reason and isinstance(report_body, dict):
            report_body.setdefault("api_reason", api_reason)
        summary = json.dumps(report_body, indent=2, ensure_ascii=False)
    api_activity({
        "operation": operation, "method": method, "url": url,
        "inputs": payload or None, "http_status": response.status_code,
        "response_message": api_reason or response.reason, "response_body": summary,
        "response_fields_only": operation != "Add user with registered email",
    })
    if check_response:
        statuses = expected_statuses or SETTINGS["expected_statuses"]
        assert response.status_code in statuses, (
            f"{operation} returned HTTP {response.status_code}; expected {statuses}. "
            f"API reason: {api_reason or response.reason or 'No message returned'}"
        )
        assert body is not None, (
            f"{operation} did not return valid JSON. API response: "
            f"{api_reason or response.text[:1000] or 'empty response'}"
        )
        try:
            error = value_at_path(body, SETTINGS["response_error_path"])
        except AssertionError as exc:
            pytest.fail(
                f"{operation} response validation failed: "
                f"{api_reason or str(exc)}",
                pytrace=False,
            )
        assert error == SETTINGS["expected_response_error"], (
            f"{operation} returned application error {error!r}. "
            f"API reason: {api_reason or 'No message returned'}"
        )
    return response, body




def append_activity_inputs(api_activity, inputs):
    """Add report inputs to the latest API call, even when it had no body."""
    call = api_activity.calls[-1]
    if not isinstance(call.get("inputs"), dict):
        call["inputs"] = {}
    call["inputs"].update(inputs)


def matching_user(rows, email):
    email_field = SETTINGS["email_field"]
    return next((row for row in rows
                 if isinstance(row, dict)
                 and str(row.get(email_field, "")).casefold() == email.casefold()), None)


def user_id_from(row):
    for field in SETTINGS["user_id_fields"]:
        if row.get(field) not in (None, ""):
            return row[field]
    pytest.fail(f"User list entry did not include an ID from {SETTINGS['user_id_fields']!r}")


def find_user_id(value):
    if isinstance(value, dict):
        for field in SETTINGS["user_id_fields"]:
            if value.get(field) not in (None, ""):
                return value[field]
        for nested in value.values():
            found = find_user_id(nested)
            if found is not None:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = find_user_id(nested)
            if found is not None:
                return found
    return None


def assert_user_present(rows, email):
    user = matching_user(rows, email)
    assert user is not None, f"User with email {email!r} was not found in the admin list"
    return user


def configured_test_email():
    """Create a unique test address from the configured email address."""
    email_env = SETTINGS["test_email_env"]
    email = os.getenv(email_env, "").strip()
    if not email:
        candidates = SETTINGS["test_emails"]
        assert candidates, "Configure test_emails or set SETTINGS_USERS_TEST_EMAIL"
        email = candidates[0]
    local_part, separator, domain = email.partition("@")
    assert separator and local_part and domain, (
        f"Configure a valid email address in {email_env} or settings_users.test_emails"
    )
    return f"{local_part}+api-{uuid4().hex[:10]}@{domain}"


@pytest.mark.parametrize(
    "test_case",
    [pytest.param(case, id=f"{case_id} - {case['scenario']}")
     for case_id, case in SETTINGS.get("add_user_test_cases", {}).items()],
)
def test_add_user(test_case, settings_user_context, record_property, api_activity):
    """Create a configured admin user and verify it appears in the IC user list."""
    global NEWLY_ADDED_USER_EMAIL
    record_property("Scenario", test_case["scenario"])
    session, analytics_base, web_base = settings_user_context
    user_data = copy.deepcopy(test_case["user"])
    email_env = SETTINGS.get("test_email_env")
    user_data[SETTINGS["email_field"]] = configured_test_email()
    email = user_data[SETTINGS["email_field"]]
    NEWLY_ADDED_USER_EMAIL = email
    record_property("user_email", email)

    _, before_body = call_api(
        session, analytics_base, "list_user", "Check user does not exist",
        api_activity, focus_email=email,
    )
    assert matching_user(user_rows(before_body), email) is None, (
        f"Configured test email {email!r} already exists. Set {email_env} to a unique "
        "address or change the test user email in config.py; no existing user was changed."
    )

    add_payload = render_config(
        SETTINGS["add_payload"],
        {"user": user_data, "web_host": web_base + SETTINGS["host_path"]},
    )
    call_api(
        session, analytics_base, "add_user", "Add user", api_activity,
        payload=add_payload, expected_statuses=SETTINGS["add_expected_statuses"],
    )

    _, after_body = call_api(
        session, analytics_base, "list_user", "Verify added user in user list",
        api_activity, focus_email=email,
    )
    added_user = assert_user_present(user_rows(after_body), email)
    record_property("user_id", str(user_id_from(added_user)))
    expected_values = {
        "first_name": user_data.get("first_name"),
        "email": email,
        "mobile_number": user_data.get("mobile_number"),
    }
    for field in test_case["verify_fields"]:
        if field == "role":
            roles = added_user.get("role") or []
            actual_role_codes = {
                str(item.get("role")) if isinstance(item, dict) else str(item)
                for item in roles
            } if isinstance(roles, list) else {str(roles)}
            expected_role_codes = {str(code) for code in test_case["expected_role_codes"]}
            assert expected_role_codes.issubset(actual_role_codes), (
                f"Created user role mismatch: expected role code(s) "
                f"{sorted(expected_role_codes)!r}, got {sorted(actual_role_codes)!r}"
            )
            continue
        actual_value = added_user.get(field)
        expected_value = expected_values[field]
        assert actual_value == expected_value, (
            f"Created user field {field!r} mismatch: expected {expected_value!r}, "
            f"got {actual_value!r}"
        )


@pytest.mark.parametrize(
    "test_case",
    [pytest.param(case, id=f"{case_id} - {case['scenario']}")
     for case_id, case in SETTINGS.get("duplicate_user_test_cases", {}).items()],
)
def test_add_user_with_registered_email(
    test_case, settings_user_context, record_property, api_activity
):
    """Verify a duplicate email does not create an additional admin user."""
    record_property("Scenario", test_case["scenario"])
    session, analytics_base, web_base = settings_user_context

    _, before_body = call_api(
        session, analytics_base, "list_user", "Find registered email",
        api_activity,
    )
    before_rows = user_rows(before_body)
    email_field = SETTINGS["email_field"]
    preferred_emails = [
        NEWLY_ADDED_USER_EMAIL or "",
        os.getenv(SETTINGS.get("test_email_env", ""), "").strip(),
        *SETTINGS.get(test_case["email_candidates_source"], []),
    ]
    preferred_emails = [email for email in preferred_emails if email]
    existing_emails = [
        str(row[email_field]).strip()
        for row in before_rows
        if isinstance(row, dict) and row.get(email_field)
    ]
    existing_email_lookup = {email.casefold(): email for email in existing_emails}
    registered_emails = list(dict.fromkeys(
        existing_email_lookup[email.casefold()]
        for email in preferred_emails
        if email.casefold() in existing_email_lookup
    ))
    if not registered_emails:
        registered_emails = list(dict.fromkeys(existing_emails))
    assert registered_emails, (
        "No user email was found in the admin list; the duplicate-registration "
        "request was not sent."
    )
    email = registered_emails[0]
    record_property("duplicate_email", email)
    before_count = sum(
        1 for row in before_rows
        if isinstance(row, dict)
        and str(row.get(SETTINGS["email_field"], "")).casefold() == email.casefold()
    )

    user_data = copy.deepcopy(test_case["user"])
    user_data[SETTINGS["email_field"]] = email
    add_payload = render_config(
        SETTINGS["add_payload"],
        {"user": user_data, "web_host": web_base + SETTINGS["host_path"]},
    )
    add_response, add_body = call_api(
        session, analytics_base, "add_user", "Add user with registered email",
        api_activity, payload=add_payload,
        expected_statuses=test_case["expected_statuses"],
        check_response=False,
    )
    assert add_body is not None, "Duplicate-email request did not return valid JSON"
    metadata = value_at_path(add_body, SETTINGS["response_metadata_path"])
    assert isinstance(metadata, dict), "Duplicate-email request returned invalid response metadata"
    record_property("duplicate_add_http_status", str(add_response.status_code))

    _, after_body = call_api(
        session, analytics_base, "list_user", "Verify no duplicate user was created",
        api_activity, focus_email=email,
    )
    after_count = sum(
        1 for row in user_rows(after_body)
        if isinstance(row, dict)
        and str(row.get(SETTINGS["email_field"], "")).casefold() == email.casefold()
    )
    assert after_count == before_count, (
        f"Duplicate registration changed the matching user count from "
        f"{before_count} to {after_count} for {email!r}"
    )


@pytest.mark.parametrize(
    "test_case",
    [pytest.param(case, id=f"{case_id} - {case['scenario']}")
     for case_id, case in SETTINGS.get("invalid_user_test_cases", {}).items()],
)
def test_add_user_with_invalid_details(
    test_case, settings_user_context, record_property, api_activity
):
    """Reject invalid user details and verify no marked user was created."""
    record_property("Scenario", test_case["scenario"])
    session, analytics_base, web_base = settings_user_context
    marker = f"{test_case['first_name_prefix']}_{uuid4().hex[:10]}"
    invalid_email = test_case["invalid_email"]

    _, before_body = call_api(
        session, analytics_base, "list_user", "Check invalid test user is absent",
        api_activity,
    )
    before_rows = user_rows(before_body)
    assert not any(
        isinstance(row, dict)
        and (row.get("first_name") == marker or
             str(row.get(SETTINGS["email_field"], "")).casefold() == invalid_email.casefold())
        for row in before_rows
    ), "The invalid test marker unexpectedly already exists in the admin list"

    user_data = copy.deepcopy(test_case["user"])
    user_data["first_name"] = marker
    user_data[SETTINGS["email_field"]] = invalid_email
    payload = render_config(
        SETTINGS["add_payload"],
        {"user": user_data, "web_host": web_base + SETTINGS["host_path"]},
    )
    response, body = call_api(
        session, analytics_base, "add_user", "Add user with invalid details",
        api_activity, payload=payload,
        expected_statuses=test_case["expected_statuses"], check_response=False,
    )
    assert body is not None, "Invalid-details request did not return valid JSON"
    metadata = value_at_path(body, SETTINGS["response_metadata_path"])
    assert isinstance(metadata, dict), "Invalid-details request returned invalid response metadata"
    record_property("invalid_add_http_status", str(response.status_code))

    _, after_body = call_api(
        session, analytics_base, "list_user", "Verify invalid user was not created",
        api_activity,
    )
    after_rows = user_rows(after_body)
    created_rows = [
        row for row in after_rows if isinstance(row, dict)
        and (row.get("first_name") == marker or
             str(row.get(SETTINGS["email_field"], "")).casefold() == invalid_email.casefold())
    ]
    for created_user in created_rows:
        cleanup_payload = render_config(
            SETTINGS["delete_payload"], {"user_id": user_id_from(created_user)}
        )
        call_api(
            session, analytics_base, "delete_user", "Clean up invalid test user",
            api_activity, payload=cleanup_payload,
        )
    assert not created_rows, "The API created a user from invalid user details"


@pytest.mark.parametrize(
    "test_case",
    [pytest.param(case, id=f"{case_id} - {case['scenario']}")
     for case_id, case in SETTINGS.get("user_list_test_cases", {}).items()],
)
def test_get_ic_user_list(test_case, settings_user_context, record_property, api_activity):
    """Validate the IC user-list response and representative user fields."""
    record_property("Scenario", test_case["scenario"])
    session, analytics_base, _ = settings_user_context
    _, body = call_api(
        session, analytics_base, "list_user", "Get IC user list", api_activity,
    )
    rows = user_rows(body)
    assert len(rows) >= test_case["minimum_users"], (
        f"Expected at least {test_case['minimum_users']} users in the IC list; got {len(rows)}"
    )
    assert all(isinstance(row, dict) for row in rows), "User list contains a non-object entry"
    for field in test_case["required_fields"]:
        assert any(row.get(field) not in (None, "", []) for row in rows), (
            f"No user-list entry contained a non-empty {field!r} value"
        )


@pytest.mark.parametrize(
    "test_case_id,test_case",
    [pytest.param(case_id, case, id=f"{case_id} - {case['scenario']}")
     for case_id, case in SETTINGS.get("search_user_test_cases", {}).items()],
)
def test_search_user(test_case_id, test_case, settings_user_context, record_property, api_activity):
    """Search the returned IC list using configured criteria and validate matches."""
    record_property("Scenario", test_case["scenario"])
    session, analytics_base, _ = settings_user_context
    _, body = call_api(
        session, analytics_base, "list_user", "Get user list for search", api_activity,
    )
    rows = user_rows(body)
    search_field = test_case["search_field"]

    if test_case_id == "ADM_TC_05":
        candidates = SETTINGS[test_case["search_values_source"]]
        existing_values = [
            value for value in candidates
            if any(
                isinstance(row, dict)
                and str(row.get(search_field, "")).casefold() == value.casefold()
                for row in rows
            )
        ]
        if not existing_values:
            pytest.skip(
                f"No configured {search_field} search candidate was found in the IC user list; "
                "the search comparison was skipped."
            )
        search_value = existing_values[0]
        matches = [
            row for row in rows if isinstance(row, dict)
            and str(row.get(search_field, "")).casefold() == search_value.casefold()
        ]
        assert len(matches) == 1, (
            f"Expected one user for {search_field}={search_value!r}; found {len(matches)}"
        )
        user = matches[0]
        for field in test_case["compare_fields"]:
            assert field in user, f"Matched user is missing configured field {field!r}"
            assert user.get(field) == next(
                row.get(field) for row in rows
                if isinstance(row, dict)
                and str(row.get(search_field, "")).casefold() == search_value.casefold()
            ), f"Search result field {field!r} did not match the registered user"
        summary = selected_user_fields(body, "Search user", search_value)
    else:
        search_value = (
            f"{test_case['query_prefix']}_{uuid4().hex}@{test_case['query_domain']}"
        )
        matches = [
            row for row in rows if isinstance(row, dict)
            and str(row.get(search_field, "")).casefold() == search_value.casefold()
        ]
        assert not matches, "A user unexpectedly matched the configured non-existing search value"
        summary = selected_user_fields(body, "Search user", search_value)

    append_activity_inputs(api_activity, {"search_field": search_field, "search_value": search_value})
    api_activity.calls[-1]["response_body"] = json.dumps(
        summary, indent=2, ensure_ascii=False,
    )
    record_property("search_field", search_field)
    record_property("search_value", search_value)
    record_property("search_result_count", str(len(matches)))


@pytest.mark.parametrize(
    "test_case_id,test_case",
    [pytest.param(case_id, case, id=f"{case_id} - {case['scenario']}")
     for case_id, case in SETTINGS.get("edit_user_test_cases", {}).items()],
)
def test_edit_user(test_case_id, test_case, settings_user_context, record_property, api_activity):
    """Verify valid and invalid-ID user edit behavior."""
    record_property("Scenario", test_case["scenario"])
    session, analytics_base, _ = settings_user_context

    if test_case_id == "ADM_TC_07":
        target_id = test_case["user_id"]
        _, before_body = call_api(
            session, analytics_base, "list_user", "Find user before edit",
            api_activity,
        )
        append_activity_inputs(api_activity, {"user_id": target_id})
        before_rows = user_rows(before_body)
        target = next(
            (row for row in before_rows if isinstance(row, dict)
             and str(user_id_from(row)) == str(target_id)),
            None,
        )
        if target is None:
            pytest.skip(
                f"Configured user ID {target_id} was not found in the IC user list; "
                "the edit request was not sent."
            )

        payload = copy.deepcopy(test_case["payload"])
        payload[SETTINGS["email_field"]] = target.get(SETTINGS["email_field"], "")
        call_api(
            session, analytics_base, "edit_user", "Edit existing user", api_activity,
            payload=payload, user_id=target_id,
            expected_statuses=test_case["expected_statuses"],
        )
        _, after_body = call_api(
            session, analytics_base, "list_user", "Verify user after edit",
            api_activity, focus_email=target.get(SETTINGS["email_field"]),
        )
        after_rows = user_rows(after_body)
        updated = next(
            (row for row in after_rows if isinstance(row, dict)
             and str(row.get("user_id", row.get("id", ""))) == str(target_id)),
            None,
        )
        assert updated is not None, f"Edited user ID {target_id} was not found after update"
        for field in test_case["expected_fields"]:
            assert updated.get(field) == payload.get(field), (
                f"Edited field {field!r} does not match the configured value"
            )
        actual_roles = updated.get("role") or []
        actual_role_codes = {
            str(item.get("role")) if isinstance(item, dict) else str(item)
            for item in actual_roles
        } if isinstance(actual_roles, list) else {str(actual_roles)}
        assert set(test_case["expected_role_codes"]).issubset(actual_role_codes), (
            "The user-list role values do not include the configured role"
        )
        for field in test_case["preserve_fields"]:
            assert updated.get(field) == target.get(field), (
                f"Unmodified user field {field!r} changed during the edit"
            )
        return

    if test_case_id == "ADM_TC_08":
        _, before_body = call_api(
            session, analytics_base, "list_user", "Snapshot users before invalid-ID edit",
            api_activity,
        )
        before_rows = user_rows(before_body)
        marker = uuid4().hex
        payload = copy.deepcopy(test_case["payload"])
        payload["first_name"] = f"{test_case['first_name_prefix']}_{marker[:10]}"
        payload[SETTINGS["email_field"]] = (
            f"{test_case['email_prefix']}_{marker}@{test_case['email_domain']}"
        )
        _, body = call_api(
            session, analytics_base, "edit_user", "Edit using invalid user ID",
            api_activity, payload=payload, user_id=test_case["invalid_user_id"],
            expected_statuses=test_case["expected_statuses"], check_response=False,
        )
        assert body is not None, "Invalid-ID edit did not return valid JSON"
        value_at_path(body, SETTINGS["response_metadata_path"])
        _, after_body = call_api(
            session, analytics_base, "list_user", "Verify users unchanged after invalid-ID edit",
            api_activity,
        )
        after_rows = user_rows(after_body)
        fields = test_case["snapshot_fields"]
        before_snapshot = {
            str(row.get("user_id", row.get("id"))): {field: row.get(field) for field in fields}
            for row in before_rows if isinstance(row, dict)
        }
        after_snapshot = {
            str(row.get("user_id", row.get("id"))): {field: row.get(field) for field in fields}
            for row in after_rows if isinstance(row, dict)
        }
        assert after_snapshot == before_snapshot, (
            "The invalid user ID request changed one or more IC user records"
        )
        return

    pytest.fail(f"Unsupported edit test case: {test_case_id}")


@pytest.mark.parametrize(
    "test_case_id,test_case",
    [pytest.param(case_id, case, id=f"{case_id} - {case['scenario']}")
     for case_id, case in SETTINGS.get("change_password_test_cases", {}).items()],
)
def test_change_password(test_case_id, test_case, settings_user_context, record_property, api_activity):
    """Verify password-change initiation for valid and invalid user IDs."""
    record_property("Scenario", test_case["scenario"])
    session, analytics_base, web_base = settings_user_context

    if test_case_id == "ADM_TC_09":
        target_id = test_case["user_id"]
        _, before_body = call_api(
            session, analytics_base, "list_user", "Find user before change-password request",
            api_activity,
        )
        append_activity_inputs(api_activity, {"user_id": target_id})
        target = next(
            (row for row in user_rows(before_body) if isinstance(row, dict)
             and str(user_id_from(row)) == str(target_id)),
            None,
        )
        if target is None:
            pytest.skip(
                f"Configured user ID {target_id} was not found in the IC user list; "
                "the change-password request was not sent."
            )
        payload = render_config(
            SETTINGS["change_password_payload"],
            {"web_host": web_base + SETTINGS["host_path"], "user_id": target_id},
        )
        _, response_body = call_api(
            session, analytics_base, "change_password", "Initiate change-password process",
            api_activity, payload=payload,
            expected_statuses=test_case["expected_statuses"],
        )
        metadata = value_at_path(response_body, SETTINGS["response_metadata_path"])
        assert metadata.get("error") == SETTINGS["expected_response_error"], (
            "Change-password API did not report successful initiation"
        )
        record_property("user_id", str(target_id))
        return

    _, before_body = call_api(
        session, analytics_base, "list_user", "Snapshot users before invalid change-password request",
        api_activity,
    )
    before_rows = user_rows(before_body)
    payload = render_config(
        SETTINGS["change_password_payload"],
        {
            "web_host": web_base + SETTINGS["host_path"],
            "user_id": test_case["invalid_user_id"],
        },
    )
    response, response_body = call_api(
        session, analytics_base, "change_password", "Change password with invalid user ID",
        api_activity, payload=payload,
        expected_statuses=test_case["expected_statuses"], check_response=False,
    )
    assert response_body is not None, "Invalid-user request did not return valid JSON"
    if response.status_code == 200:
        metadata = value_at_path(response_body, SETTINGS["response_metadata_path"])
        assert metadata.get("error") != SETTINGS["expected_response_error"], (
            "API reported success for the invalid user ID"
        )

    _, after_body = call_api(
        session, analytics_base, "list_user", "Verify users unchanged after invalid change-password request",
        api_activity,
    )
    after_rows = user_rows(after_body)
    fields = test_case["snapshot_fields"]
    before_snapshot = {
        str(row.get("user_id", row.get("id"))): {field: row.get(field) for field in fields}
        for row in before_rows if isinstance(row, dict)
    }
    after_snapshot = {
        str(row.get("user_id", row.get("id"))): {field: row.get(field) for field in fields}
        for row in after_rows if isinstance(row, dict)
    }
    assert after_snapshot == before_snapshot, (
        "Invalid change-password request affected an IC user record"
    )


@pytest.mark.parametrize(
    "test_case_id,test_case",
    [pytest.param(case_id, case, id=f"{case_id} - {case['scenario']}")
     for case_id, case in SETTINGS.get("delete_user_test_cases", {}).items()],
)
def test_delete_user(test_case_id, test_case, settings_user_context, record_property, api_activity):
    """Verify configured user deletion and ensure invalid IDs affect no users."""
    record_property("Scenario", test_case["scenario"])
    session, analytics_base, _ = settings_user_context

    _, before_body = call_api(
        session, analytics_base, "list_user", "Get IC user list before delete",
        api_activity,
    )
    before_rows = user_rows(before_body)
    fields = test_case.get("snapshot_fields", [])
    before_snapshot = {
        str(user_id_from(row)): {field: row.get(field) for field in fields}
        for row in before_rows if isinstance(row, dict)
    }

    if test_case_id == "ADM_TC_11":
        candidates = SETTINGS[test_case["user_email_candidates_source"]]
        existing_targets = [
            row for row in before_rows
            if isinstance(row, dict)
            and str(row.get(SETTINGS["email_field"], "")).casefold()
            in {email.casefold() for email in candidates}
        ]
        if not existing_targets:
            pytest.skip(
                "No configured disposable test user was found in the IC user list; "
                "the delete request was not sent."
            )
        target = existing_targets[0]
        target_id = user_id_from(target)
        append_activity_inputs(api_activity, {"user_id": target_id})
        payload = render_config(SETTINGS["delete_payload"], {"user_id": target_id})
        call_api(
            session, analytics_base, "delete_user", "Delete existing user",
            api_activity, payload=payload,
            expected_statuses=test_case["expected_statuses"],
        )
        _, after_body = call_api(
            session, analytics_base, "list_user", "Verify user deleted",
            api_activity,
        )
        after_rows = user_rows(after_body)
        remaining = next(
            (row for row in after_rows if isinstance(row, dict)
             and str(user_id_from(row)) == str(target_id)),
            None,
        )
        if remaining is not None:
            inactive_values = {str(v).casefold() for v in test_case["inactive_status_values"]}
            status = remaining.get(test_case["status_field"])
            assert str(status).casefold() in inactive_values, (
                f"User {target_id} remains active after delete (status={status!r})"
            )
        record_property("user_id", str(target_id))
        return

    invalid_id = test_case["invalid_user_id"]
    payload = render_config(SETTINGS["delete_payload"], {"user_id": invalid_id})
    response, body = call_api(
        session, analytics_base, "delete_user", "Delete using invalid user ID",
        api_activity, payload=payload,
        expected_statuses=test_case["expected_statuses"], check_response=False,
    )
    assert body is not None, "Invalid-ID delete did not return valid JSON"
    metadata = value_at_path(body, SETTINGS["response_metadata_path"])
    assert isinstance(metadata, dict), "Invalid-ID delete returned invalid response metadata"
    if response.status_code == 200:
        assert metadata.get("error") != SETTINGS["expected_response_error"], (
            "API reported success for the invalid user ID"
        )

    _, after_body = call_api(
        session, analytics_base, "list_user", "Verify users unchanged after invalid delete",
        api_activity,
    )
    after_rows = user_rows(after_body)
    after_snapshot = {
        str(user_id_from(row)): {field: row.get(field) for field in fields}
        for row in after_rows if isinstance(row, dict)
    }
    assert after_snapshot == before_snapshot, (
        "Invalid user ID request changed or deleted an unrelated IC user"
    )


@pytest.mark.omit_from_html_report
@pytest.mark.parametrize(
    "test_case",
    [pytest.param(case, id=f"{case_id} - {case['scenario']}")
     for case_id, case in SETTINGS["test_cases"].items()],
)
def test_settings_user_lifecycle(test_case, settings_user_context, record_property, api_activity):
    """Add, search, edit, reset password, and delete a configured test user."""
    record_property("Scenario", test_case["scenario"])
    session, analytics_base, web_base = settings_user_context
    user_data = copy.deepcopy(test_case["user"])
    edit_data = copy.deepcopy(test_case["edit_values"])
    email_field = SETTINGS["email_field"]
    email_env = SETTINGS.get("test_email_env")
    user_data[email_field] = configured_test_email()
    email = user_data[email_field]
    record_property("user_email", email)

    _, list_body = call_api(
        session, analytics_base, "list_user", "Check user does not exist",
        api_activity, focus_email=email,
    )
    existing_rows = user_rows(list_body)
    assert matching_user(existing_rows, email) is None, (
        f"Configured test email {email!r} already exists. Set {email_env} to a unique test address "
        "or change the user email in config.py; existing users are not edited or deleted by setup."
    )

    web_host = web_base + SETTINGS["host_path"]
    add_payload = render_config(
        SETTINGS["add_payload"], {"user": user_data, "web_host": web_host}
    )
    user_id = None
    deleted = False
    def delete_created_user(check_response=True):
        delete_payload = render_config(
            SETTINGS["delete_payload"], {"user_id": user_id}
        )
        return call_api(
            session, analytics_base, "delete_user", "Delete user", api_activity,
            payload=delete_payload, check_response=check_response,
        )

    try:
        _, add_body = call_api(
            session, analytics_base, "add_user", "Add user", api_activity,
            payload=add_payload, expected_statuses=SETTINGS["add_expected_statuses"],
        )
        user_id = find_user_id(add_body)

        _, listed_body = call_api(
            session, analytics_base, "list_user", "Search user", api_activity,
            focus_email=email,
        )
        added_user = assert_user_present(user_rows(listed_body), email)
        user_id = user_id_from(added_user)
        record_property("user_id", str(user_id))

        edit_payload = render_config(
            edit_data, {"user_email": email, "user_id": user_id}
        )
        edit_payload[email_field] = email
        _, _ = call_api(
            session, analytics_base, "edit_user", "Edit user", api_activity,
            payload=edit_payload, user_id=user_id,
        )

        _, edited_body = call_api(
            session, analytics_base, "list_user", "Verify user after edit",
            api_activity, focus_email=email,
        )
        edited_user = assert_user_present(user_rows(edited_body), email)
        for field in SETTINGS["verify_edit_fields"]:
            expected_value = edit_payload.get(field, user_data.get(field))
            assert edited_user.get(field) == expected_value, (
                f"Edited user field {field!r} did not match the configured value"
            )

        password_payload = render_config(
            SETTINGS["change_password_payload"],
            {"host": web_host, "user_id": user_id},
        )
        call_api(
            session, analytics_base, "change_password", "Change password",
            api_activity, payload=password_payload,
        )

        delete_created_user()
        deleted = True
        _, final_body = call_api(
            session, analytics_base, "list_user", "Verify user deleted",
            api_activity, focus_email=email,
        )
        assert matching_user(user_rows(final_body), email) is None, (
            "Deleted user still appears in the admin user list"
        )
    except BaseException:
        if user_id is not None and not deleted:
            try:
                delete_created_user(check_response=False)
            except Exception as cleanup_error:
                record_property("cleanup_error", str(cleanup_error))
        raise
