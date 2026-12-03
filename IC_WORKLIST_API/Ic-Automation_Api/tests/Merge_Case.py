"""Live merge API checks; POSTs require RUN_MERGE_CASE=1."""
import os
import random
from pathlib import Path
from urllib.parse import quote

import pytest
import requests
from dotenv import load_dotenv

from config import CONFIG

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
CFG = CONFIG["merge_case"]


def field(case, names):
    return next((case[name] for name in names if case.get(name) not in (None, "")), None)


def case_id(case):
    return field(case, CFG["case_id_fields"])


def response_cases(body):
    """Find a case list in the configured response envelopes."""
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for key in CFG["list_fields"] + ["response"]:
            if key in body:
                result = response_cases(body[key])
                if result is not None:
                    return result
    return None


def assert_success(response):
    assert response.status_code == CFG["expected_http_status"], f"HTTP {response.status_code}"
    try:
        body = response.json()
    except ValueError:
        pytest.fail("API response was not JSON")
    if isinstance(body, dict):
        for envelope in (body, body.get("response")):
            if isinstance(envelope, dict) and "error" in envelope:
                assert envelope["error"] in (0, False, None, "0"), "API reported an error"
    return body


def url(base, path, **values):
    encoded = {key: quote(str(value), safe="") for key, value in values.items()}
    return base.rstrip("/") + path.format(**encoded)


@pytest.fixture(scope="module")
def context():
    base = os.getenv("UAT_BASE_URL")
    token = os.getenv("UAT_API_TOKEN")
    if not base or not token:
        pytest.skip("Set UAT_BASE_URL and UAT_API_TOKEN for live merge API tests")
    with requests.Session() as session:
        scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
        session.headers["Authorization"] = f"{scheme} {token}" if scheme else token
        yield {"session": session, "php": base,
               "csharp": os.getenv("ANALYTICS_UAT_BASE_URL", CFG["analytics_base_url"]),
               "used": set()}


def request(context, method, endpoint, **kwargs):
    return context["session"].request(method, endpoint, timeout=CONFIG["request_timeout_seconds"], **kwargs)


def worklist(context):
    endpoint = url(context["php"], CFG["worklist_path"], img_center_id=CFG["worklist_img_center_id"])
    cases = response_cases(assert_success(request(context, "GET", endpoint)))
    assert isinstance(cases, list), "Worklist response does not contain a configured case list"
    return [case for case in cases if isinstance(case, dict) and case_id(case) is not None
            and case.get(CFG["status_field"]) == CFG["status_value"]]


def lookup(context, api, case):
    mrn = field(case, CFG["mrn_fields"])
    number = field(case, CFG["case_number_fields"])
    values = {"mrn": mrn, "case_numbers": number, "primary_case_no": number,
              "img_center_id": CFG["lookup_img_center_id"]}
    if api == "php":
        values.update(primary_case_no=CFG["php_primary_case_no"], mode=CFG["php_mode"])
        path, base = CFG["php_lookup_path"], context["php"]
    elif api == "csharp_mrn":
        values["mode"] = CFG["csharp_mrn_mode"]
        path, base = CFG["csharp_mrn_lookup_path"], context["csharp"]
    else:
        values["mode"] = CFG["csharp_case_mode"]
        path, base = CFG["csharp_case_lookup_path"], context["csharp"]
    return assert_success(request(context, "GET", url(base, path, **values)))


def pick_case(context, api):
    candidates = [c for c in worklist(context) if str(case_id(c)) not in context["used"]
                  and field(c, CFG["case_number_fields"] if api == "csharp_case" else CFG["mrn_fields"]) is not None]
    if not candidates:
        pytest.skip(f"No unused unassigned worklist case with the fields required for {api}")
    chosen = random.choice(candidates)
    context["used"].add(str(case_id(chosen)))
    return chosen


def indexed_cases(body):
    cases = response_cases(body)
    assert isinstance(cases, list), "Lookup response does not contain a configured case list"
    indexed = {}
    for case in cases:
        assert isinstance(case, dict) and case_id(case) is not None, "Lookup returned a case without an ID"
        identifier = str(case_id(case))
        assert identifier not in indexed, "Lookup returned a duplicate case ID"
        indexed[identifier] = case
    return indexed


def business_result(body):
    assert isinstance(body, dict), "Merge response must be an object"
    envelope = body.get("response", body)
    assert isinstance(envelope, dict), "Merge response must contain a response object"
    error_key, message_key = CFG["error_field"], CFG["message_field"]
    assert error_key in envelope and message_key in envelope, "Merge response lacks configured status or message"
    assert envelope[error_key] in (0, False, "0"), "Merge API reported an error"
    assert envelope[message_key], "Merge response message is empty"
    return envelope[error_key], envelope[message_key]


def nonempty_data(case):
    return {name: case[name] for name in CFG["merged_data_fields"]
            if case.get(name) not in (None, "", [], {})}


def contains_data(parent_value, child_value):
    if isinstance(child_value, list) and isinstance(parent_value, list):
        return all(item in parent_value for item in child_value)
    if isinstance(child_value, dict) and isinstance(parent_value, dict):
        return all(key in parent_value and contains_data(parent_value[key], value)
                   for key, value in child_value.items())
    if isinstance(child_value, str) and isinstance(parent_value, str):
        return child_value in parent_value
    return parent_value == child_value


@pytest.mark.parametrize("test_case_id", [key for key in CFG["test_cases"] if "lookup_apis" in CFG["test_cases"][key]])
def test_merge_search_comparison(context, test_case_id):
    config = CFG["test_cases"][test_case_id]
    assert len(config["lookup_apis"]) == 2, "Configure two search APIs for comparison"
    available = [case for case in worklist(context)
                 if str(case_id(case)) not in context["used"]
                 and field(case, CFG["mrn_fields"]) is not None]
    random.shuffle(available)
    worklist_ids = {str(case_id(case)) for case in available}
    pair = None
    for parent in available:
        php, csharp = [indexed_cases(lookup(context, api, parent))
                       for api in config["lookup_apis"]]
        assert set(php) == set(csharp), "PHP and C# returned different eligible case IDs"
        children = (set(php) & worklist_ids) - {str(case_id(parent))}
        if children:
            child_id = random.choice(sorted(children))
            pair = parent, child_id
            break
    assert pair is not None, "No distinct eligible parent and child found on the unassigned worklist"
    context["used"].update((str(case_id(parent)), child_id))
    for identifier in php:
        for name in CFG["comparison_fields"]:
            assert name in php[identifier] and name in csharp[identifier], f"Missing comparison field {name}"
            assert php[identifier][name] == csharp[identifier][name], f"Search APIs differ for {name}"
            if name == CFG["status_field"]:
                assert php[identifier][name] == CFG["status_value"], "Lookup returned a non-unassigned case"


@pytest.mark.parametrize("test_case_id", [key for key in CFG["test_cases"] if "apis" in CFG["test_cases"][key]])
def test_merge_comparison(context, test_case_id):
    if os.getenv(CFG["opt_in_env_var"]) != "1":
        pytest.skip(f"Set {CFG['opt_in_env_var']}=1 to enable case merges")
    results = []
    pairs = []
    for api in CFG["test_cases"][test_case_id]["apis"]:
        available = [c for c in worklist(context) if str(case_id(c)) not in context["used"]]
        random.shuffle(available)
        by_id = {str(case_id(c)): c for c in available}
        pair = None
        lookup_api = "php" if api == "php" else "csharp_mrn"
        for parent in available:
            if field(parent, CFG["mrn_fields"]) is None:
                continue
            matches = indexed_cases(lookup(context, lookup_api, parent))
            candidates = [by_id[identifier] for identifier in matches if identifier in by_id
                          and identifier != str(case_id(parent)) and nonempty_data(by_id[identifier])
                          and any(not contains_data(parent.get(name), value)
                                  for name, value in nonempty_data(by_id[identifier]).items())]
            if candidates:
                pair = parent, random.choice(candidates)
                break
        if pair is None:
            pytest.fail(f"No unused eligible {api} pair with configured observable child data")
        parent, child = pair
        context["used"].update((str(case_id(parent)), str(case_id(child))))
        pairs.append((api, parent, child))
    assert len(pairs) == 2, "Configure both merge APIs"
    for api, parent, child in pairs:
        parent_id, child_id = case_id(parent), case_id(child)
        before_parent, child_data = dict(parent), nonempty_data(child)
        options = CFG["merge_options"]
        if api == "php":
            payload = {"MergeCaseInfo": [{"CaseId": str(child_id), **{
                key.capitalize(): str(value).lower() for key, value in options.items()}}]}
            endpoint = url(context["php"], CFG["php_merge_path"], parent_case_id=parent_id)
        else:
            try:
                numeric_child_id = int(child_id)
            except (ValueError, TypeError):
                pytest.fail("C# merge requires a numeric case ID")
            payload = {"mergeCaseInfo": [{"caseId": numeric_child_id, **options}]}
            endpoint = url(context["csharp"], CFG["csharp_merge_path"], parent_case_id=parent_id)
        response = request(context, "POST", endpoint, json=payload)
        body = assert_success(response)
        results.append((response.status_code, business_result(body)))
        after = next((c for c in worklist(context) if str(case_id(c)) == str(parent_id)), None)
        assert after is not None, "Parent case is missing from the unassigned worklist after merge"
        for name, value in child_data.items():
            assert name in after and contains_data(after[name], value), f"Child data missing from parent field {name}"
            if name in before_parent and before_parent[name] not in (None, "", [], {}):
                assert contains_data(after[name], before_parent[name]), f"Parent data lost from {name}"
    assert len(results) == 2, "Configure both merge APIs"
    assert results[0] == results[1], "PHP and C# merge status or message differs"
