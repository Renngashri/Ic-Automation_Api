"""Live Search Radiologist API checks, driven by config.json and environment."""

import json
import os
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import requests
from dotenv import load_dotenv

with (Path(__file__).resolve().parents[1] / "config.json").open(encoding="utf-8") as config_file:
    _CONFIG_FILE = json.load(config_file)
CONFIG = _CONFIG_FILE["CONFIG"]
CONTROLLED_RADIOLOGIST_IDS = _CONFIG_FILE["LIVE_CASE_INPUTS"].get("radiologist", {}).get("ids") or []


load_dotenv(Path(__file__).resolve().parents[1] / ".env")
SEARCH = CONFIG["search_radiologist"]
RAD = CONFIG["radiologist_apis"]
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


@pytest.fixture(scope="module")
def search_session():
    token = os.getenv("UAT_API_TOKEN", "").strip()
    if not token:
        pytest.skip("Set UAT_API_TOKEN in .env or the environment to run this test")
    scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
    with requests.Session() as session:
        session.headers["Authorization"] = f"{scheme} {token}" if scheme else token
        yield session


def value_at_path(value, path):
    for key in path:
        assert isinstance(value, dict) and key in value, (
            f"Response does not contain configured path {path!r} (missing {key!r})"
        )
        value = value[key]
    return value


@pytest.mark.parametrize(
    "case", [pytest.param(case, id=case_id) for case_id, case in SEARCH["test_cases"].items()]
)
def test_search_radiologist(case, search_session, record_property, api_activity):
    """Search an explicitly configured radiologist ID and verify its identity."""
    base_url = os.getenv("ANALYTICS_UAT_BASE_URL", "").strip().rstrip("/")
    assert base_url, "Set ANALYTICS_UAT_BASE_URL in .env or the environment"

    def search(payload, operation):
        url = base_url + SEARCH["path"]
        try:
            response = search_session.request(
                SEARCH["method"], url, json=payload,
                timeout=CONFIG["request_timeout_seconds"],
            )
        except requests.RequestException as exc:
            api_activity({"operation": operation, "method": SEARCH["method"],
                          "url": url, "inputs": payload, "http_status": "",
                          "response_message": str(exc)})
            raise
        try:
            response_json = response.json()
            metadata_path = SEARCH["response_metadata_path"]
            metadata = response_json
            for key in metadata_path:
                if not isinstance(metadata, dict) or key not in metadata:
                    metadata = None
                    break
                metadata = metadata[key]
            response_body = json.dumps({metadata_path[-1]: metadata}, indent=2, ensure_ascii=False)
        except ValueError:
            response_body = response.text
        api_activity({"operation": operation, "method": SEARCH["method"],
                      "url": url, "inputs": payload, "http_status": response.status_code,
                      "response_message": response.reason, "response_body": response_body})
        assert response.status_code == case["expected_status"], (
            f"Search returned HTTP {response.status_code}, expected {case['expected_status']}"
        )
        try:
            body = response.json()
        except ValueError:
            pytest.fail("Search response is not valid JSON")
        metadata = value_at_path(body, SEARCH["response_metadata_path"])
        assert isinstance(metadata, dict), "Response metadata must be an object"
        assert metadata.get(SEARCH["response_error_field"]) == SEARCH["expected_response_error"], (
            "Search returned an application-level error"
        )
        groups = value_at_path(body, SEARCH["list_path"])
        assert isinstance(groups, list), "Radiologist groups must be a list"
        radiologists = []
        for group in groups:
            field = SEARCH["group_items_field"]
            assert isinstance(group, dict) and isinstance(group.get(field), list), (
                f"Each radiologist group must contain a {field} list"
            )
            radiologists.extend(group[field])
        assert all(isinstance(rad, dict) for rad in radiologists), "Radiologists must be objects"
        assert len(radiologists) <= payload[case["page_limit_field"]], "Page limit was exceeded"
        return radiologists

    radiologists = search(case["payload"], "Find radiologists for random selection")
    fields = case["identity_fields"]
    candidates = [rad for rad in radiologists if all(
        rad.get(field) is not None and str(rad[field]).strip() for field in fields
    )]
    assert candidates, "Search returned no radiologists with the configured identity fields"
    if not CONTROLLED_RADIOLOGIST_IDS:
        pytest.skip("Configure controlled_radiologist_ids with explicit radiologist IDs")
    controlled_id = str(CONTROLLED_RADIOLOGIST_IDS[0])
    selected = next((rad for rad in candidates if str(rad.get(case["id_field"])) == controlled_id), None)
    if selected is None:
        pytest.skip(f"Configured radiologist ID {controlled_id} was not returned by search")
    api_activity.append_response_message(
        "Selected radiologist: " + json.dumps({field: selected[field] for field in fields}, ensure_ascii=False)
    )
    id_field = case["id_field"]
    record_property("radiologist_id", str(selected[id_field]))
    payload = {**case["payload"], case["search_id_field"]: str(selected[id_field])}
    results = search(payload, "Search for the selected radiologist")
    assert results, "Searching for the selected radiologist returned no results"
    matches = [rad for rad in results if str(rad.get(id_field)) == str(selected[id_field])]
    assert matches, "Selected radiologist ID was not found in the search results"
    assert len(matches) == len(results), "Search returned a different radiologist ID"
    for result in matches:
        for field in fields:
            assert field in result and str(result[field]).strip() == str(selected[field]).strip(), (
                f"Search result {field} does not match the selected radiologist"
            )
    api_activity.append_response_message("Verified selected radiologist ID and identity fields match.")


@pytest.mark.parametrize(
    "case_id,case",
    [pytest.param(name, case, id=name) for name, case in SEARCH["validation_tests"].items()],
)
def test_search_radiologist_validation(case_id, case, search_session, api_activity, record_property):
    """Check the configured search validation scenario."""
    record_property("Scenario", case["scenario"])
    base_url = os.getenv("ANALYTICS_UAT_BASE_URL", "").strip().rstrip("/")
    assert base_url, "Set ANALYTICS_UAT_BASE_URL in .env or the environment"
    auth_header = search_session.headers.pop("Authorization", None) if case.get("auth") == "none" else None
    try:
        response, body = reported_request(
            search_session, api_activity, SEARCH["method"], SEARCH["path"], case["payload"],
            f"Search validation {case_id}",
        )
    finally:
        if auth_header is not None:
            search_session.headers["Authorization"] = auth_header
    if case.get("expected_statuses") is not None:
        assert response.status_code in case["expected_statuses"], (
            f"{case_id}: unexpected unauthenticated HTTP status {response.status_code}"
        )
        return
    assert response.status_code == case["expected_status"], (
        f"{case_id}: HTTP {response.status_code}, expected {case['expected_status']}"
    )
    assert body is not None, f"{case_id}: response must be valid JSON"
    assert value_at_path(body, SEARCH["response_metadata_path"])[SEARCH["response_error_field"]] == case["expected_error"], (
        f"{case_id}: application-level error did not match configuration"
    )
    groups = value_at_path(body, SEARCH["list_path"])
    assert isinstance(groups, list), f"{case_id}: result groups must be a list"
    results = []
    for group in groups:
        assert isinstance(group, dict) and isinstance(group.get(SEARCH["group_items_field"]), list), (
            f"{case_id}: malformed result group"
        )
        results.extend(group[SEARCH["group_items_field"]])
    if "expected_result_count" in case:
        assert len(results) == case["expected_result_count"], (
            f"{case_id}: expected {case['expected_result_count']} result(s), got {len(results)}"
        )
    if "maximum_results" in case:
        assert len(results) <= case["maximum_results"], (
            f"{case_id}: page limit exceeded ({len(results)} > {case['maximum_results']})"
        )


@pytest.mark.parametrize(
    "case", [pytest.param(case, id=case_id) for case_id, case in RAD["worklist_tests"].items()]
)
def test_my_radiologists_worklist(case, search_session, api_activity, record_property):
    """Verify the My Radiologists worklist response and radiologist details."""
    record_property("Scenario", case.get("scenario", "Verify My Radiologists worklist"))
    base_url = os.getenv("ANALYTICS_UAT_BASE_URL", "").strip().rstrip("/")
    assert base_url, "Set ANALYTICS_UAT_BASE_URL in .env or the environment"
    url = base_url + RAD[case["path_key"]]
    payload = RAD[case["payload_key"]]
    try:
        response = search_session.request(
            case["method"], url, json=payload, timeout=CONFIG["request_timeout_seconds"]
        )
    except requests.RequestException as exc:
        api_activity({"operation": "Get My Radiologists worklist", "method": case["method"],
                      "url": url, "inputs": payload, "http_status": "",
                      "response_message": str(exc)})
        raise
    try:
        body = response.json()
        metadata_field = case["error_path"][0]
        response_body = json.dumps({metadata_field: body.get(metadata_field) if isinstance(body, dict) else None},
                                   indent=2, ensure_ascii=False)
    except ValueError:
        body = None
        response_body = response.text
    api_activity({"operation": "Get My Radiologists worklist", "method": case["method"],
                  "url": url, "inputs": payload, "http_status": response.status_code,
                  "response_message": response.reason, "response_body": response_body})
    assert response.status_code == case["expected_status"], (
        f"Worklist returned HTTP {response.status_code}, expected {case['expected_status']}"
    )
    assert body is not None, "Worklist response must be valid, non-null JSON"
    assert value_at_path(body, case["error_path"]) == case["expected_error"], (
        "Worklist returned an application-level error"
    )
    entries = value_at_path(body, RAD[case["response_path_key"]])
    assert isinstance(entries, list), "Worklist radiologist list must be a non-null list"
    for index, entry in enumerate(entries):
        assert isinstance(entry, dict), f"Worklist radiologist {index} must be an object"
        missing = set(case["required_fields"]) - entry.keys()
        assert not missing, f"Worklist radiologist {index} is missing fields: {sorted(missing)}"
        for field in case["non_empty_fields"]:
            assert entry.get(field) is not None and str(entry[field]).strip(), (
                f"Worklist radiologist {index}: {field} must not be empty"
            )
        for field, expected in case["expected_values"].items():
            assert field in entry and entry[field] == expected, (
                f"Worklist radiologist {index}: {field} does not match the expected value"
            )
    api_activity.append_response_message(f"Validated {len(entries)} worklist radiologist(s).")


def metrics_payload(metric_type):
    now = datetime.now(ZoneInfo(RAD["timezone"]))
    start = now.date() - timedelta(days=RAD["lookback_days"])
    start_time = datetime.combine(start, time.min, tzinfo=now.tzinfo)
    end_time = datetime.combine(now.date() + timedelta(days=1), time.min, tzinfo=now.tzinfo) - timedelta(milliseconds=1)
    def utc(value):
        return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    def local(value):
        return value.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    return {
        **RAD["metrics_payload"], "type": metric_type, "clientid": str(RAD["client_id"]),
        "startdtm": utc(start_time), "enddtm": utc(end_time), "curDate": utc(now),
        "localCurDate": local(datetime.combine(now.date(), time.min)),
        "localstartdate": local(start_time), "localenddate": local(end_time),
    }


def call_api(session, method, path, base_env="ANALYTICS_UAT_BASE_URL", *,
             api_activity=None, operation="API request", **kwargs):
    base = os.getenv(base_env, "").strip().rstrip("/")
    assert base, f"Set {base_env} in .env or the environment"
    url = base + path
    inputs = {key: kwargs[key] for key in ("json", "params", "data") if key in kwargs}
    try:
        response = session.request(method, url, timeout=CONFIG["request_timeout_seconds"], **kwargs)
    except requests.RequestException as exc:
        if api_activity is not None:
            api_activity({"operation": operation, "method": method, "url": url,
                          "inputs": inputs, "http_status": "",
                          "response_message": str(exc)})
        raise
    try:
        body = response.json()
        response_body = json.dumps(body, indent=2, ensure_ascii=False)
    except ValueError:
        body = None
        response_body = response.text
    if api_activity is not None:
        api_activity({"operation": operation, "method": method, "url": url,
                      "inputs": inputs, "http_status": response.status_code,
                      "response_message": response.reason, "response_body": response_body})
    assert response.status_code == RAD["expected_status"], f"{path} returned HTTP {response.status_code}"
    if body is None:
        pytest.fail(f"{path} did not return valid JSON")
    assert body is not None, f"{path} returned null"
    if isinstance(body, dict) and isinstance(body.get("response"), dict) and "error" in body["response"]:
        assert body["response"]["error"] == 0, f"{path} returned an application error"
    return body


@pytest.mark.parametrize("case_key,case", [pytest.param(name, case, id=name) for name, case in RAD["cases"].items()])
def test_radiologist_endpoints(case_key, case, search_session, api_activity):
    path = case["path"].format(radiologist_id=RAD["radiologist_id"], country=RAD["country"])
    payload_type = case.get("payload")
    kwargs = {}
    if payload_type == "worklist":
        kwargs["json"] = RAD["worklist_payload"]
    elif payload_type == "profile":
        kwargs["json"] = {"id": RAD["radiologist_id"], "user_id": RAD["radiologist_id"]}
    elif payload_type == "empty":
        kwargs["json"] = {}
    elif payload_type == "metrics":
        kwargs["json"] = metrics_payload(case["metric_type"])
    elif payload_type == "filter_params":
        kwargs["json"] = RAD["filter_params"]
    if case.get("params"):
        kwargs["params"] = RAD[case["params"]]
    body = call_api(
        search_session, case["method"], path,
        case.get("base_env", "ANALYTICS_UAT_BASE_URL"),
        api_activity=api_activity, operation=f"Validate {case_key} endpoint", **kwargs,
    )
    value = value_at_path(body, case.get("response_path", []))
    assert value is not None, f"{path} returned null at the configured response path"
    if case.get("response_type") == "list":
        assert isinstance(value, list), f"{path} must return a list"
    if case.get("item_field"):
        for item in value:
            assert isinstance(item, dict) and case["item_field"] in item, f"{path} list item is missing {case['item_field']}"


def worklist_entries(session):
    body = call_api(session, "POST", RAD["worklist_path"], json=RAD["worklist_payload"])
    entries = value_at_path(body, RAD["worklist_list_path"])
    assert isinstance(entries, list), "Worklist radiologist_list must be a list"
    for entry in entries:
        assert isinstance(entry, dict) and RAD["worklist_id_field"] in entry, "Worklist entry lacks configured ID field"
    return entries


def worklist_ids(session):
    return [str(entry[RAD["worklist_id_field"]]) for entry in worklist_entries(session)]


def reported_request(session, api_activity, method, path, payload=None, operation="API request",
                     base_env="ANALYTICS_UAT_BASE_URL", params=None):
    base = os.getenv(base_env, "").strip().rstrip("/")
    assert base, f"Set {base_env} in .env or the environment"
    url = base + path
    kwargs = {"json": payload} if payload is not None else {}
    if params is not None:
        kwargs["params"] = params
    inputs = {"query": params} if params is not None else (payload if payload is not None else {})
    try:
        response = session.request(method, url, timeout=CONFIG["request_timeout_seconds"], **kwargs)
    except requests.RequestException as exc:
        api_activity({"operation": operation, "method": method, "url": url,
                      "inputs": inputs, "http_status": "", "response_message": str(exc)})
        raise
    try:
        body = response.json()
        metadata_field = SEARCH["response_metadata_path"][0]
        metadata = body.get(metadata_field) if isinstance(body, dict) else None
        response_body = json.dumps({metadata_field: metadata}, indent=2, ensure_ascii=False)
    except ValueError:
        body = None
        response_body = response.text
    api_activity({"operation": operation, "method": method, "url": url,
                  "inputs": inputs, "http_status": response.status_code,
                  "response_message": response.reason, "response_body": response_body})
    return response, body


def validate_response(response, body, case):
    assert response.status_code == case["expected_status"], (
        f"API returned HTTP {response.status_code}, expected {case['expected_status']}"
    )
    assert body is not None, "API response must be valid, non-null JSON"
    assert value_at_path(body, case["error_path"]) == case["expected_error"], (
        "API returned an application-level error"
    )


@pytest.mark.parametrize("case", [pytest.param(case, id=name) for name, case in RAD["watchlist_tests"].items()])
def test_add_and_remove_watchlist(case, search_session, api_activity):
    """Add a radiologist to the watchlist and verify removal."""
    assert str(RAD["worklist_payload"]["user_id"]) == str(RAD["watchlist_ic_id"]), (
        "Worklist user_id and watchlist ic_id must match"
    )
    def current_ids(operation):
        response, body = reported_request(search_session, api_activity, RAD["cases"]["my_radiologists"]["method"], RAD["worklist_path"],
                                          RAD["worklist_payload"], operation)
        validate_response(response, body, case)
        entries = value_at_path(body, RAD["worklist_list_path"])
        assert isinstance(entries, list), "Worklist must be a list"
        assert all(isinstance(entry, dict) and RAD["worklist_id_field"] in entry for entry in entries), (
            "Worklist entry lacks radiologist ID"
        )
        return [str(entry[RAD["worklist_id_field"]]) for entry in entries]

    existing_ids = set(current_ids("Check the watchlist before adding"))
    search_case = SEARCH["test_cases"][case["selection_search_case"]]
    response, body = reported_request(search_session, api_activity, SEARCH["method"], SEARCH["path"],
                                      search_case["payload"], "Find radiologists for random selection")
    validate_response(response, body, case)
    groups = value_at_path(body, SEARCH["list_path"])
    assert isinstance(groups, list), "Search radiologist groups must be a list"
    candidates = []
    for group in groups:
        assert isinstance(group, dict) and isinstance(group.get(SEARCH["group_items_field"]), list), (
            "Search radiologist group must contain a list"
        )
        for radiologist in group[SEARCH["group_items_field"]]:
            if (isinstance(radiologist, dict)
                    and all(radiologist.get(field) is not None and str(radiologist[field]).strip()
                            for field in case["selection_identity_fields"])
                    and all(radiologist.get(field) == value
                            for field, value in case["selection_expected_values"].items())
                    and str(radiologist[case["selection_id_field"]]) not in existing_ids):
                candidates.append(radiologist)
    assert candidates, "Search returned no eligible radiologists absent from the watchlist"
    if not CONTROLLED_RADIOLOGIST_IDS:
        pytest.skip("Configure controlled_radiologist_ids with explicit radiologist IDs")
    available = {str(rad[case["selection_id_field"]]) for rad in candidates}
    controlled_id = next((str(rad_id) for rad_id in CONTROLLED_RADIOLOGIST_IDS if str(rad_id) in available), None)
    if controlled_id is None:
        pytest.skip("No configured controlled_radiologist_id is available for the watchlist test")
    selected = next(rad for rad in candidates if str(rad[case["selection_id_field"]]) == controlled_id)
    selected_id = selected[case["selection_id_field"]]
    rad_id = str(selected_id)
    api_activity.append_response_message(
        "Randomly selected radiologist: " + json.dumps(
            {field: selected[field] for field in case["selection_identity_fields"]}, ensure_ascii=False
        )
    )
    payload = {case["radiologist_ids_field"]: [selected_id],
               case["ic_id_field"]: RAD["watchlist_ic_id"]}
    try:
        response, body = reported_request(search_session, api_activity, case["method"],
                                          RAD["watchlist_paths"]["add"], payload, "Add radiologist to watchlist")
        validate_response(response, body, case)
        assert rad_id in current_ids("Verify radiologist was added"), "Added radiologist is absent from worklist"
    finally:
        response, body = reported_request(search_session, api_activity, case["method"],
                                          RAD["watchlist_paths"]["remove"], payload, "Remove radiologist from watchlist")
        validate_response(response, body, case)
    assert rad_id not in current_ids("Verify radiologist was removed"), "Removed radiologist remains in worklist"


@pytest.mark.parametrize("case", [pytest.param(case, id=name) for name, case in RAD["details_tests"].items()])
def test_radiologist_profile_and_passport(case, search_session, api_activity):
    """Verify the radiologist profile and passport responses."""
    rad_id = RAD["radiologist_id"]
    profile_path = RAD["cases"][case["profile_path_key"]]["path"]
    payload = {field: rad_id for field in case["profile_payload_fields"]}
    response, body = reported_request(search_session, api_activity, case["profile_method"],
                                      profile_path, payload, "Get radiologist profile")
    validate_response(response, body, case)
    profiles = value_at_path(body, case["content_path"])
    assert isinstance(profiles, list) and len(profiles) == 1, "Profile must contain one radiologist"
    profile = profiles[0]
    assert isinstance(profile, dict), "Radiologist profile must be an object"
    assert set(case["profile_required_fields"]) <= profile.keys(), "Profile is missing required fields"
    assert str(profile[case["profile_id_field"]]) == str(rad_id), "Profile returned a different radiologist ID"
    for field in case["profile_non_empty_fields"]:
        assert profile.get(field) is not None and str(profile[field]).strip(), f"Profile {field} must not be empty"
    passport_path = case["passport_path"].format(radiologist_id=rad_id)
    response, body = reported_request(search_session, api_activity, case["passport_method"],
                                      passport_path, operation="Get radiologist passport")
    validate_response(response, body, case)
    sections = value_at_path(body, case["content_path"])
    assert isinstance(sections, list) and sections, "Passport content must be a non-empty list"
    assert isinstance(sections[0], dict) and isinstance(sections[0].get(case["passport_header_field"]), list), (
        "Passport must contain the configured training dropdown"
    )
    assert len(sections) > 1, "Passport must contain category sections"
    for section in sections[1:]:
        assert isinstance(section, dict) and set(case["passport_section_fields"]) <= section.keys(), (
            "Passport section is missing required fields"
        )
        assert all(section[field] is not None for field in case["passport_section_fields"]), (
            "Passport section has null required fields"
        )
    api_activity.append_response_message("Validated passport sections and profile radiologist ID.")


@pytest.mark.parametrize(
    "case", [pytest.param(case, id=name) for name, case in RAD["master_analytics_tests"].items()]
)
def test_master_and_analytics(case, search_session, api_activity, record_property):
    """Verify the configured master data or analytics API responses."""
    record_property("Scenario", case["scenario"])
    failures = []
    for check in case["endpoints"]:
        name = check["case_key"]
        endpoint = RAD["cases"][name]
        method = check.get("method", endpoint["method"])
        path = endpoint["path"].format(country=RAD["country"], radiologist_id=RAD["radiologist_id"])
        payload = None
        if check.get("payload_key"):
            payload = RAD[check["payload_key"]]
        elif method != "GET" and endpoint.get("payload") == "empty":
            payload = {}
        elif method != "GET" and endpoint.get("payload") == "metrics":
            payload = metrics_payload(endpoint["metric_type"])
        if payload is not None and case.get("check_payload"):
            missing_payload_fields = set(case["expected_payload_fields"]) - payload.keys()
            assert not missing_payload_fields, (
                f"{name}: request payload is missing configured contract fields: "
                f"{sorted(missing_payload_fields)}"
            )
        params = RAD[check["params_key"]] if check.get("params_key") else None
        try:
            response, body = reported_request(
                search_session, api_activity, method, path, payload, f"Check {name}",
                base_env=endpoint.get("base_env", "ANALYTICS_UAT_BASE_URL"), params=params,
            )
            if check.get("display_response_values", case.get("display_response_values", False)) and body is not None:
                api_activity.calls[-1]["response_body"] = json.dumps(body, indent=2, ensure_ascii=False)
            check_response_error = check.get("check_response_error", case["check_response_error"])
            if check_response_error and case.get("response_required_fields"):
                metadata = value_at_path(body, case["error_path"][:-1])
                assert isinstance(metadata, dict), "Response metadata must be an object"
                missing = set(case["response_required_fields"]) - metadata.keys()
                assert not missing, f"Response metadata is missing fields: {sorted(missing)}"
                api_activity.append_response_message(
                    "Verified response fields: " + ", ".join(case["response_required_fields"])
                )
            assert response.status_code == case["expected_status"], (
                f"HTTP {response.status_code}, expected {case['expected_status']}"
            )
            assert body is not None, "Response must be valid, non-null JSON"
            if check_response_error:
                assert value_at_path(body, case["error_path"]) == case["expected_error"], (
                    "Response reported an application-level error"
                )
            if check.get("response_type") == "object":
                assert isinstance(body, dict), "Expected a JSON object"
                for field in check["required_response_keys"]:
                    assert field in body and body[field] is not None, f"Response key {field} is missing or null"
                    assert body[field], f"Response key {field} is empty"
                api_activity.append_response_message("Validated configured response keys and values.")
                continue
            value = value_at_path(body, check.get("response_path", endpoint.get("response_path", [])))
            assert isinstance(value, list), "Expected a list in the configured response path"
            if check.get("require_results", False):
                assert value, "Expected the configured master data list to be non-empty"
            for index, item in enumerate(value):
                assert isinstance(item, dict), f"Item {index} must be an object"
                for field in check.get("required_fields", []):
                    assert field in item, f"Item {index}: {field} is missing"
                    if case["required_fields_non_null"]:
                        assert item[field] is not None, f"Item {index}: {field} is null"
            api_activity.append_response_message(f"Validated {len(value)} response item(s).")
        except (AssertionError, requests.RequestException) as exc:
            failures.append(f"{name}: {exc}")
            if api_activity.calls and api_activity.calls[-1].get("operation") == f"Check {name}":
                api_activity.append_response_message(f"Validation failed: {exc}")
    assert not failures, "API validation failures: " + "; ".join(failures)
