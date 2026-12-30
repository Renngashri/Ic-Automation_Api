import os
import json
import re
from urllib.parse import urlsplit
from pathlib import Path

import pytest
import requests
from dotenv import load_dotenv


with (Path(__file__).resolve().parents[1] / "config.json").open(encoding="utf-8") as config_file:
    _config_file = json.load(config_file)
CONFIG = _config_file["CONFIG"]
_LIVE_RESOLVE_ISSUE = _config_file["LIVE_CASE_INPUTS"].get("resolve_issue", {})
for _scenario, _numbers in _LIVE_RESOLVE_ISSUE.get("case_numbers", {}).items():
    if _scenario in CONFIG["test_cases"]:
        CONFIG["test_cases"][_scenario]["controlled_case_numbers"] = list(_numbers)
from swagger_report import delete_metadata, write_report


PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")

REPORT_RESULTS = []


def pytest_collection_modifyitems(items):
    for item in items:
        if item.path.stem == "test_Delete_case" and not item.get_closest_marker("live"):
            item.add_marker(pytest.mark.omit_from_html_report)

    positions = [index for index, item in enumerate(items)
                 if item.path.stem == "test_Delete_case" and item.get_closest_marker("live")]

    def delete_scenario_number(item):
        params = item.callspec.params
        settings = item.module.DELETE_CASE_CONFIG
        scenario = params.get("scenario")
        if scenario is None:
            scenario = settings["status_scenario" if "variant" in params else "method_scenario"]
        return int(scenario.rsplit("_", 1)[1])

    for index, item in zip(positions, sorted((items[index] for index in positions),
                                             key=delete_scenario_number)):
        items[index] = item

    for file_stem, pattern in (
        ("Reassign_Case", r"REASSIGN_(\d+)"),
        ("Settings_Users", r"ADM_TC_(\d+)"),
    ):
        positions = [
            index for index, item in enumerate(items)
            if item.path.stem == file_stem and re.search(pattern, item.name)
        ]
        ordered = sorted(
            (items[index] for index in positions),
            key=lambda item: int(re.search(pattern, item.name).group(1)),
        )
        for index, item in zip(positions, ordered):
            items[index] = item


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    setattr(item, f"rep_{report.when}", report)

    if report.when != "teardown":
        return
    if item.get_closest_marker("omit_from_html_report"):
        return

    phases = [
        getattr(item, f"rep_{phase}", None)
        for phase in ("setup", "call", "teardown")
    ]
    failed = any(phase is not None and phase.failed for phase in phases)
    if Path(str(item.path)).stem == "test_Delete_case":
        delete_case = re.search(r"DEL_\d{3}", item.name)
        if delete_case:
            case_id = delete_case.group(0)
        elif getattr(item, "callspec", None) and "variant" in item.callspec.params:
            case_id = item.module.DELETE_CASE_CONFIG["status_scenario"]
        elif getattr(item, "callspec", None) and "method" in item.callspec.params:
            case_id = item.module.DELETE_CASE_CONFIG["method_scenario"]
        else:
            case_id = "TEST"
    else:
        test_case = re.search(r"(?:(?:CRI|DNR|DOC|RAC|REASSIGN|MERGE|ADM_TC|DEL|CT)_|RAD-|STP-|SU-|ASSIGN-|ANL-)\d+", item.name)
        if test_case:
            case_id = test_case.group(0)
        else:
            # Keep unnumbered endpoint checks identifiable in the HTML report.
            test_file = Path(str(item.path)).stem.upper()
            function_name, _, parameter_id = item.name.partition("[")
            function_label = re.sub(r"^test_", "", function_name)
            suffix = parameter_id.rstrip("]")
            identifier = re.sub(r"[^A-Za-z0-9]+", "_", "_".join(filter(None, (function_label, suffix))))
            case_id = f"{test_file}_{identifier}".upper()

    failed_report = next(
        (phase for phase in phases if phase is not None and phase.failed),
        None,
    )
    outcome_report = getattr(item, "rep_call", None) or getattr(
        item, "rep_setup", None
    )
    outcome = outcome_report.outcome if outcome_report is not None else "error"
    result_label = (
        "FAIL"
        if failed
        else {"passed": "PASS", "skipped": "SKIP"}.get(outcome, "ERROR")
    )
    properties = dict(getattr(item, "user_properties", []))
    callspec = getattr(item, "callspec", None)
    test_config = callspec.params.get("test_config", {}) if callspec else {}
    section = None
    if Path(str(item.path)).stem == "View_Docs":
        section = test_config.get("worklist_section") or test_config.get(
            "worklist", "Unassigned"
        ).capitalize()
    description = " ".join(
        (properties.get("Scenario") or item.function.__doc__ or "").split()
    )
    if not description:
        function_name, _, parameter_id = item.name.partition("[")
        label = re.sub(r"^test_", "", function_name).replace("_", " ")
        parameter_id = parameter_id.rstrip("]").replace("_", " ")
        description = " ".join(part for part in (label, parameter_id) if part).capitalize()
    if Path(str(item.path)).stem == "test_Delete_case":
        params = item.callspec.params
        delete_case = re.search(r"DEL_\d{3}", item.name)
        if delete_case:
            case_id = delete_case.group(0)
        elif "variant" in params:
            case_id = item.module.DELETE_CASE_CONFIG["status_scenario"]
        elif "method" in params:
            case_id = item.module.DELETE_CASE_CONFIG["method_scenario"]
        description = delete_metadata(item.nodeid)["title"].partition(" · ")[2] or description
        section = "Delete Case"
    if test_config.get("api"):
        properties["Scenario"] = f"{description} ({test_config['api']})"
        description = properties["Scenario"]
    api_activity = [
        activity for activity in getattr(item, "api_activity", [])
        if Path(str(item.path)).stem != "Resolve_Issue"
        or activity.get("operation", "").startswith("Resolve case (")
    ]
    if not api_activity:
        api_activity = []
        for response in getattr(item, "_api_responses", []):
            api_activity.append({
                "operation": f"Case type API ({str(response.get('backend', '')).upper()})",
                "method": response.get("method", "PUT"),
                "url": response.get("url"),
                "http_status": response.get("status"),
                "inputs": response.get("inputs", {}),
                "response_body": response.get("body"),
                "response_message": response.get("summary_message"),
            })
    if Path(str(item.path)).stem == "test_Delete_case":
        reported_calls = []
        for activity in api_activity:
            activity = dict(activity)
            recorded = activity.get("inputs", {})
            context = recorded.get("test_context", {})
            inputs = dict(context.get("path_parameters", {}))
            activity_case_id = recorded.get("Case_id", context.get("Case_id", context.get("case_id")))
            if activity_case_id is not None and "case_id" not in inputs:
                inputs["case_id"] = activity_case_id
            if recorded.get("query_parameters"):
                inputs["query_parameters"] = recorded["query_parameters"]
            inputs["authentication"] = (
                "provided (redacted)" if recorded.get("headers", {}).get("Authorization")
                else "missing"
            )
            activity["inputs"] = inputs
            reported_calls.append(activity)
        api_activity = reported_calls
    if Path(str(item.path)).stem in {"Delete_case", "test_Delete_case"} and api_activity:
        api_activity[-1]["verification"] = (
            "All assertions passed, including response and case-state checks."
            if not failed else
            "Verification failed; see failure details below."
        )
    print(
        f"{case_id} | {description} | {result_label}",
        flush=True,
    )
    REPORT_RESULTS.append(
        {
            "name": item.nodeid,
            "test_file": (
                "Delete_case"
                if Path(str(item.path)).stem == "test_Delete_case"
                else Path(str(item.path)).stem
            ),
            "case_id": case_id,
            "section": section,
            "description": (description if Path(str(item.path)).stem == "test_Delete_case" else
                            (properties.get("Scenario") or item.function.__doc__ or "").strip()),
            "result": (
                "failed"
                if failed
                else outcome
            ),
            "duration": sum(
                phase.duration for phase in phases if phase is not None
            ),
            "api_activity": api_activity,
            "error": (
                str(failed_report.longrepr)
                if failed_report is not None
                else None
            ),
            "scenario": properties.get("Scenario", ""),
        }
    )


def pytest_report_teststatus(report, config):
    if report.when == "call" and report.outcome in {"passed", "failed"}:
        return report.outcome, "", ""
    return None


def combine_resolve_results(results):
    combined = {}
    priority = {"passed": 0, "skipped": 1, "error": 2, "failed": 3}
    for result in results:
        case_id = result["case_id"]
        if case_id not in combined:
            combined[case_id] = {
                **result,
                "description": re.sub(r" \((?:php|csharp)\)$", "", result["description"]),
                "api_activity": [],
                "error": None,
                "duration": 0,
            }
        group = combined[case_id]
        group["api_activity"].extend(result["api_activity"])
        group["duration"] += result["duration"]
        if priority.get(result["result"], 2) > priority.get(group["result"], 2):
            group["result"] = result["result"]
        if result["error"]:
            detail = f"{result['name']}\n{result['error']}"
            group["error"] = f"{group['error']}\n\n{detail}" if group["error"] else detail
    return list(combined.values())


def pytest_sessionfinish(session, exitstatus):
    if not REPORT_RESULTS:
        return
    results_by_file = {}
    for result in REPORT_RESULTS:
        results_by_file.setdefault(result["test_file"], []).append(result)

    for test_file, results in results_by_file.items():
        if test_file == "Resolve_Issue":
            results = combine_resolve_results(results)
        if test_file == "Reassign_Case":
            results.sort(
                key=lambda result: int(
                    re.search(r"REASSIGN_(\d+)", result["case_id"]).group(1)
                )
            )
        elif test_file == "Settings_Users":
            results.sort(
                key=lambda result: int(
                    re.search(r"ADM_TC_(\d+)", result["case_id"]).group(1)
                )
            )
        elif test_file == "Search_Radiologist":
            parent = next(
                (result for result in results if result["case_id"] == "RAD-002"),
                None,
            )
            endpoint_children = [
                result for result in results
                if "::test_radiologist_endpoints[" in result["name"]
            ]
            if parent is not None and endpoint_children:
                for child in endpoint_children:
                    match = re.search(r"test_radiologist_endpoints\[([^\]]+)\]", child["name"])
                    endpoint_name = match.group(1) if match else "endpoint"
                    endpoint_title = " ".join(
                        word.capitalize() for word in re.split(r"[_-]+", endpoint_name)
                    )
                    child["description"] = f"Validate {endpoint_title} endpoint"
                    parent.setdefault("children", []).append(child)
                    parent["duration"] += child["duration"]
                child_failures = [
                    child for child in endpoint_children
                    if child["result"] in {"failed", "error"}
                ]
                if child_failures:
                    parent["result"] = "failed" if any(
                        child["result"] == "failed" for child in child_failures
                    ) else "error"
                results = [result for result in results if result not in endpoint_children]
            results.sort(
                key=lambda result: int(
                    re.search(r"RAD-(\d+)", result["case_id"]).group(1)
                )
            )
        report_name = "Delete_case" if test_file in {"Delete_case", "test_Delete_case"} else test_file
        report_path = PROJECT_ROOT / "reports" / f"{report_name}.html"
        legacy_path = PROJECT_ROOT / "reports" / "test_Delete_case.html"
        if report_name == "Delete_case" and legacy_path.exists():
            legacy_path.unlink()
        write_report(results, report_path)


@pytest.fixture
def api_activity(request):
    calls = []
    request.node.api_activity = calls

    def add_call(call):
        calls.append(call)

    def append_response_message(message):
        if not calls:
            raise RuntimeError("Cannot add a response message before an API call.")
        current_message = calls[-1].get("response_message", "")
        calls[-1]["response_message"] = (
            f"{current_message}\n{message}" if current_message else message
        )

    def append_inputs(inputs):
        if not calls:
            raise RuntimeError("Cannot add inputs before an API call.")
        calls[-1].setdefault("inputs", {}).update(inputs)

    add_call.append_response_message = append_response_message
    add_call.append_inputs = append_inputs
    add_call.calls = calls
    return add_call


def worklist_url(base_url):
    path = CONFIG["worklist"]["path"].format(
        img_center_id=CONFIG["img_center_id"]
    )
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def response_message(response):
    try:
        body = response.json()
    except ValueError:
        return response.reason or "No response message"

    candidates = [body]
    if isinstance(body, dict):
        candidates.extend(
            value
            for value in body.values()
            if isinstance(value, dict)
        )
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        for field in ("message", "sys_msg", "detail"):
            message = candidate.get(field)
            if message:
                return str(message)
    return "No response message"


def assert_request_rejected(response, expected_codes, description):
    if response.status_code == 200:
        try:
            body = response.json()
        except ValueError:
            pytest.fail(f"Expected a JSON business error for {description}.")
        business_response = body.get("response", body) if isinstance(body, dict) else {}
        assert isinstance(business_response, dict) and business_response.get("error") == 1, (
            f"Expected error: 1 for {description}."
        )
    else:
        assert response.status_code in expected_codes, (
            f"Expected {description} to be rejected, got {response.status_code}."
        )


def missing_response_fields(expected, actual, path="response"):
    missing = []
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return [f"{path} (expected object)"]
        for key, value in expected.items():
            child = f"{path}.{key}"
            if key not in actual:
                missing.append(child)
            else:
                missing.extend(missing_response_fields(value, actual[key], child))
    elif isinstance(expected, list):
        if not isinstance(actual, list):
            return [f"{path} (expected array)"]
        if expected and not actual:
            return [f"{path} (expected at least one element)"]
        for index, value in enumerate(expected):
            if index >= len(actual):
                missing.append(f"{path}[{index}]")
            else:
                missing.extend(missing_response_fields(value, actual[index], f"{path}[{index}]"))
    return missing


def record_api_activity(
    api_activity, operation, method, url, response, inputs, include_body=False,
    response_context=None,
):
    print(f"  {operation}: {method} {urlsplit(url).path}", flush=True)
    if api_activity is not None:
        call = {
                "operation": operation,
                "method": method,
                "url": f"{urlsplit(url).netloc}{urlsplit(url).path}",
                "http_status": response.status_code,
                "inputs": inputs,
                "response_message": response_message(response),
            }
        if response_context:
            call["response_message"] += f"\n{response_context}"
        if include_body:
            call["response_duration_seconds"] = response.elapsed.total_seconds()
            call["response_size_bytes"] = len(response.content)
            try:
                body = response.json()
                call["response_body"] = json.dumps(body, indent=2, ensure_ascii=False)
                call["response_empty"] = body is None or body == "" or body == [] or body == {}
                business = body.get("response", body) if isinstance(body, dict) else {}
                call["response_error"] = business.get("error") if isinstance(business, dict) else None
            except ValueError:
                call["response_body"] = response.text
                call["response_empty"] = not response.content
                call["response_error"] = None
        api_activity(call)


def get_worklist(session, base_url, api_activity=None, params=None,
                 operation="Check case status after resolve request"):
    url = worklist_url(base_url)
    params = params or {"img_center_id": CONFIG["img_center_id"]}
    response = session.get(
        url,
        params=params,
        timeout=CONFIG["request_timeout_seconds"],
    )
    record_api_activity(
        api_activity, operation, "GET", url, response, params,
        response_context=(
            "Purpose: select a case from the completed worklist."
            if operation == "Get completed worklist to select a case"
            else "Purpose: check the case status after the resolve request."
        ),
    )
    response.raise_for_status()
    return response.json()["content"]


def find_case(records, case_id):
    return next(
        (record for record in records if str(record["case_id"]) == case_id),
        None,
    )


def resolve_case(session, base_url, case_id, api_name, api_activity=None):
    api = CONFIG["resolve_apis"][api_name]
    url = api.get("url") or f"{base_url.rstrip('/')}/{api['path'].lstrip('/')}"
    payload = {**CONFIG["resolve_payload"], "case_id": case_id}
    return send_resolve_request(
        session, url, payload, api_name, api_activity
    )


def send_resolve_request(
    session, url, payload, api_name, api_activity=None, raise_for_status=True
):
    api = CONFIG["resolve_apis"][api_name]
    response = session.request(
        api["method"],
        url,
        json=payload,
        timeout=CONFIG["request_timeout_seconds"],
    )
    record_api_activity(
        api_activity,
        f"Resolve case ({api_name})",
        api["method"],
        url,
        response,
        payload,
        include_body=True,
    )
    if raise_for_status:
        response.raise_for_status()
    return response


def get_case_context():
    base_url = os.getenv("UAT_BASE_URL")
    api_token = os.getenv("UAT_API_TOKEN")
    assert base_url, "UAT_BASE_URL must be set in the environment."
    assert api_token, "UAT_API_TOKEN must be set in the environment."

    session = requests.Session()
    auth_scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
    session.headers["Authorization"] = f"{auth_scheme} {api_token}" if auth_scheme else api_token

    return {"session": session, "base_url": base_url}


@pytest.fixture(scope="session")
def selected_case_ids():
    return set()


def select_api_case_contexts(test_case_id, selected_case_ids, api_activity):
    contexts = {}
    test_config = CONFIG["test_cases"][test_case_id]
    api_names = test_config["resolve_apis"]
    configured_case_numbers = test_config.get("controlled_case_numbers", [])
    safety = CONFIG["resolve_success_safety"]
    if (
        safety.get("require_opt_in", True)
        and os.getenv(safety["opt_in_env_var"], "") != safety["opt_in_value"]
    ):
        pytest.skip(
            f"Set {safety['opt_in_env_var']}={safety['opt_in_value']} to enable "
            "state-changing resolve tests."
        )
    allow_worklist_selection = test_config.get(
        "allow_worklist_case_selection",
        safety["select_from_worklist_when_ids_empty"],
    )
    if configured_case_numbers and len(set(map(str, configured_case_numbers))) < len(api_names):
        pytest.fail(
            f"{test_case_id} needs one distinct configured case_number per API. "
            "Provide one completed-worklist case number per API."
        )
    if not configured_case_numbers and not allow_worklist_selection:
        pytest.skip(
            f"Configure LIVE_CASE_INPUTS.resolve_issue.case_numbers.{test_case_id}."
        )
    if not configured_case_numbers:
        pytest.skip(
            f"Configure LIVE_CASE_INPUTS.resolve_issue.case_numbers.{test_case_id} "
            "with one completed-worklist case number per API."
        )
    for api_name in api_names:
        contexts[api_name] = select_case(
            selected_case_ids,
            CONFIG["worklist"]["initial_status_field"],
            CONFIG["worklist"]["initial_status_value"],
            api_activity,
            allowed_case_numbers=configured_case_numbers,
        )
        if api_name == "csharp":
            contexts[api_name] = resolve_case_id_via_csharp_get(
                contexts[api_name], api_activity
            )
    return contexts


@pytest.fixture
def case_context(request, selected_case_ids, api_activity):
    test_case_id = request.node.callspec.params.get("test_case_id")
    configured = CONFIG["test_cases"].get(test_case_id, {})
    case_numbers = configured.get("controlled_case_numbers", [])
    if not case_numbers:
        pytest.skip(
            f"Configure LIVE_CASE_INPUTS.resolve_issue.case_numbers.{test_case_id} "
            "with completed-worklist case numbers."
        )
    context = select_case(
        selected_case_ids,
        CONFIG["worklist"]["initial_status_field"],
        CONFIG["worklist"]["initial_status_value"],
        api_activity,
        allowed_case_numbers=case_numbers,
    )
    api_name = request.node.callspec.params.get("test_config", {}).get("api")
    if api_name == "csharp":
        context = resolve_case_id_via_csharp_get(context, api_activity)
    return context


@pytest.fixture
def cri006_case_context(request, api_activity):
    case_numbers = CONFIG["test_cases"]["CRI_006"].get(
        "controlled_case_numbers", []
    )
    if not case_numbers:
        pytest.skip(
            "Configure LIVE_CASE_INPUTS.resolve_issue.case_numbers.CRI_006 "
            "with a completed-worklist case number."
        )
    context = select_case(
        set(),
        CONFIG["worklist"]["initial_status_field"],
        CONFIG["worklist"]["initial_status_value"],
        api_activity,
        allowed_case_numbers=case_numbers,
    )
    api_name = request.node.callspec.params.get("test_config", {}).get("api")
    if api_name == "csharp":
        context = resolve_case_id_via_csharp_get(context, api_activity)
    return context


@pytest.fixture
def already_resolved_case_context(request, selected_case_ids, api_activity):
    test_config = CONFIG["test_cases"]["CRI_008"]
    case_numbers = test_config.get("controlled_case_numbers", [])
    if not case_numbers:
        pytest.skip(
            "Configure LIVE_CASE_INPUTS.resolve_issue.case_numbers.CRI_008 "
            "with acknowledged completed-worklist case numbers."
        )
    context = select_case(
        selected_case_ids,
        test_config["initial_status_field"],
        test_config["initial_status_value"],
        api_activity,
        allowed_case_numbers=case_numbers,
    )
    api_name = request.node.callspec.params.get("test_config", {}).get("api")
    if api_name == "csharp":
        context = resolve_case_id_via_csharp_get(context, api_activity)
    return context


def select_case(selected_case_ids, status_field, status_value, api_activity,
                finding_types=None, allowed_case_numbers=None):
    context = get_case_context()
    session = context["session"]
    base_url = context["base_url"]
    candidates = [
        record
        for record in get_worklist(
            session, base_url, api_activity,
            operation="Get completed worklist to select a case",
        )
        if record.get(status_field) == status_value
        and str(record[CONFIG["worklist"]["case_id_field"]]) not in selected_case_ids
        and (
            allowed_case_numbers is None
            or str(record.get(CONFIG["worklist"]["case_number_field"]))
            in {str(value) for value in allowed_case_numbers}
        )
        and (finding_types is None or record.get("critical_finding_type") in finding_types)
    ]
    if not candidates:
        configured = ", ".join(map(str, allowed_case_numbers or []))
        pytest.skip(
            f"No unused Completed case matched configured case number(s) "
            f"[{configured}] with {status_field}={status_value!r}."
        )
    selected_case = candidates[0]
    case_id = str(selected_case[CONFIG["worklist"]["case_id_field"]])
    if selected_case_ids is not None:
        selected_case_ids.add(case_id)
    print(
        f"Selected a unique Completed case with "
        f"{status_field}={status_value}.",
        flush=True,
    )
    return {
        **context,
        "case_id": case_id,
        "initial_record": selected_case,
    }


def value_at_path(value, path):
    for key in path:
        value = value[key] if isinstance(value, dict) else value[int(key)]
    return value


def resolve_case_id_via_csharp_get(context, api_activity=None):
    """Use the case detail GET to confirm the ID mapped from its case number.

    This route is /case/{case_id}; the completed worklist provides the initial
    case-number-to-ID mapping, and the GET response supplies the ID used by
    both PHP and C# resolve requests.
    """
    detail_config = CONFIG["case_detail_api"]
    record = context["initial_record"]
    case_number = str(record[CONFIG["worklist"]["case_number_field"]])
    case_id = str(record[CONFIG["worklist"]["case_id_field"]])
    url = detail_config["url"].format(case_id=case_id)
    response = context["session"].get(
        url, timeout=CONFIG["request_timeout_seconds"]
    )
    record_api_activity(
        api_activity,
        "Get C# case details and resolve case ID",
        "GET",
        url,
        response,
        {"case_number": case_number, "case_id_lookup": case_id},
        include_body=True,
        response_context="Purpose: validate the case ID resolved from its configured case number.",
    )
    assert response.ok, (
        f"C# case detail GET failed for case number {case_number}: "
        f"HTTP {response.status_code} — {response_message(response)}"
    )
    try:
        body = response.json()
        details = value_at_path(body, detail_config["data_path"])
        resolved_id = str(value_at_path(details, detail_config["case_id_path"]))
        returned_number = str(value_at_path(details, detail_config["case_number_path"]))
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        pytest.fail(
            f"C# case detail response could not map case number {case_number} "
            f"to case_id ({type(exc).__name__})."
        )
    assert returned_number == case_number, (
        f"C# case detail lookup mismatch: requested case number {case_number}, "
        f"API returned {returned_number}."
    )
    assert resolved_id == case_id, (
        f"C# case detail lookup mismatch for case number {case_number}: "
        f"completed worklist returned case_id {case_id}, detail GET returned "
        f"{resolved_id}."
    )
    return {**context, "case_id": resolved_id}


def assert_case_status(context, case_config, api_activity=None):
    record = find_case(
        get_worklist(
            context["session"],
            context["base_url"],
            api_activity,
        ),
        context["case_id"],
    )
    assert record is not None, (
        f"Case {context['case_id']} is missing from Completed worklist."
    )
    field = case_config["unchanged_status_field"]
    expected = case_config["unchanged_status_value"]
    assert record.get(field) == expected, (
        f"Case {context['case_id']} changed unexpectedly: "
        f"{field}={record.get(field)!r}."
    )


def configured_payload(case_id, resolve_note=None):
    payload = {**CONFIG["resolve_payload"], "case_id": case_id}
    if resolve_note is not None:
        payload["resolve_note"] = resolve_note
    return payload


def case_test_parameters(case_id):
    test_config = CONFIG["test_cases"][case_id]
    api_names = test_config.get("apis", CONFIG["resolve_api_names"])
    return [
        pytest.param(case_id, {**test_config, "api": api_name},
                     id=f"{case_id}-{api_name}")
        for api_name in api_names
    ]


def test_CRI_001_resolve_critical_finding(
    selected_case_ids, api_activity, record_property
):
    """Resolve a published critical finding through PHP and C# APIs."""
    print("\nCRI_001: Resolve through PHP and C#; verify acknowledged status.", flush=True)
    record_property("Scenario", CONFIG["test_cases"]["CRI_001"]["scenario"])
    api_contexts = select_api_case_contexts(
        "CRI_001", selected_case_ids, api_activity
    )

    for api_name in CONFIG["test_cases"]["CRI_001"]["resolve_apis"]:
        context = api_contexts[api_name]
        response = resolve_case(
            context["session"],
            context["base_url"],
            context["case_id"],
            api_name,
            api_activity,
        )
        assert response.ok, f"{api_name} resolve request failed."

        record = find_case(
            get_worklist(context["session"], context["base_url"], api_activity),
            context["case_id"],
        )
        assert record is not None, (
            f"{api_name} case {context['case_id']} is missing from Completed."
        )
        assert (
            record.get(CONFIG["worklist"]["resolved_status_field"])
            == CONFIG["worklist"]["resolved_status_value"]
        ), f"{api_name} case did not reach acknowledged status."
        print(
            f"  Verified {api_name} case is acknowledged.",
            flush=True,
        )


@pytest.mark.parametrize(
    "api_name", CONFIG["test_cases"]["CRI_002"].get(
        "apis", CONFIG["resolve_api_names"]
    ),
)
def test_CRI_002_resolved_status_changes(selected_case_ids, api_activity, record_property, api_name):
    """Verify an Emergent or Urgent Finding becomes a critical finding."""
    print(f"\nCRI_002: Resolve with {api_name}; verify critical finding.", flush=True)
    test_config = CONFIG["test_cases"]["CRI_002"]
    record_property("Scenario", test_config["scenario"].format(api=api_name))
    controlled_case_numbers = test_config.get("controlled_case_numbers", [])
    safety = CONFIG["resolve_success_safety"]
    if (
        safety.get("require_opt_in", True)
        and os.getenv(safety["opt_in_env_var"], "") != safety["opt_in_value"]
    ):
        pytest.skip(
            f"Set {safety['opt_in_env_var']}={safety['opt_in_value']} to enable "
            "state-changing resolve tests."
        )
    if controlled_case_numbers and len(set(map(str, controlled_case_numbers))) < len(test_config["apis"]):
        pytest.fail(
            "CRI_002 needs one distinct configured case_number per API."
        )
    if not controlled_case_numbers:
        pytest.skip(
            "Configure LIVE_CASE_INPUTS.resolve_issue.case_numbers.CRI_002 "
            "with one completed-worklist case number per API."
        )
    case_context = select_case(
        selected_case_ids,
        CONFIG["worklist"]["initial_status_field"],
        CONFIG["worklist"]["initial_status_value"],
        api_activity,
        finding_types=CONFIG["worklist"]["actionable_critical_finding_types"],
        allowed_case_numbers=controlled_case_numbers,
    )
    if api_name == "csharp":
        case_context = resolve_case_id_via_csharp_get(case_context, api_activity)
    case_id = case_context["case_id"]
    session = case_context["session"]
    base_url = case_context["base_url"]
    status = CONFIG["worklist"]

    assert (
        case_context["initial_record"].get(status["initial_status_field"])
        == status["initial_status_value"]
    )
    print(
        f"  Initial status: {status['initial_status_field']}="
        f"{status['initial_status_value']}.",
        flush=True,
    )
    resolve_case(
        session,
        base_url,
        case_id,
        api_name,
        api_activity,
    )
    record = find_case(get_worklist(session, base_url, api_activity), case_id)
    assert record is not None, f"Case {case_id} is missing from Completed worklist."
    # The worklist check is the most recent activity; add the result to the
    # resolve call, which is the row shown in the report.
    resolve_call = next(call for call in reversed(api_activity.calls)
                        if call["operation"].startswith("Resolve case ("))
    resolve_call["response_message"] += (
        f"\n\n{case_context['initial_record']['critical_finding_type']} case "
        + ("changed into CRITICAL FINDING successfully!"
           if record.get("critical_finding") == 1
           else "was not marked as CRITICAL FINDING.")
    )
    assert record.get("critical_finding") == 1, "Case is not marked as a critical finding."
    assert (
        record.get(status["resolved_status_field"])
        == status["resolved_status_value"]
    )
    print(
        f"  Final status: {status['resolved_status_field']}="
        f"{record[status['resolved_status_field']]}.",
        flush=True,
    )


def test_CRI_003_php_and_csharp_results_match(
    selected_case_ids, api_activity, record_property
):
    """Compare PHP and C# responses and the final case status."""
    print("\nCRI_003: Compare PHP/C# responses and verify final status.", flush=True)
    record_property("Scenario", CONFIG["test_cases"]["CRI_003"]["scenario"])
    limits = CONFIG["test_cases"]["CRI_003"]
    api_contexts = select_api_case_contexts(
        "CRI_003", selected_case_ids, api_activity
    )

    responses = {}
    for api_name in CONFIG["test_cases"]["CRI_003"]["resolve_apis"]:
        context = api_contexts[api_name]
        responses[api_name] = resolve_case(
            context["session"],
            context["base_url"],
            context["case_id"],
            api_name,
            api_activity,
        )

    php_response = responses["php"]
    csharp_response = responses["csharp"]
    checks = []
    def check(label, passed, detail):
        checks.append((label, passed, detail))

    check("Response code", php_response.status_code == csharp_response.status_code,
          f"PHP {php_response.status_code}; C# {csharp_response.status_code}")
    bodies = {}
    for name, response in responses.items():
        try:
            bodies[name] = response.json()
        except ValueError:
            bodies[name] = None
        body = bodies[name]
        check(f"{name} body", body is not None and body != {} and body != [] and body != "",
              "Valid, non-empty JSON" if body is not None and body != {} and body != [] and body != "" else "Invalid, null, or empty JSON")
        business = body.get("response", body) if isinstance(body, dict) else {}
        error = business.get("error") if isinstance(business, dict) else None
        check(f"{name} business error", error == 0,
              f"error: {error!r} (expected 0)")
    for field in limits["business_parity_fields"]:
        values = {}
        for name, body in bodies.items():
            business = body.get("response", body) if isinstance(body, dict) else {}
            values[name] = business.get(field) if isinstance(business, dict) else None
        check(f"Business {field} parity", values["php"] == values["csharp"],
              f"PHP: {values['php']!r}; C#: {values['csharp']!r}")
    request_calls = {
        name: next(call for call in reversed(api_activity.calls)
                   if call["operation"] == f"Resolve case ({name})")
        for name in responses
    }
    ignored_fields = set(limits["request_parity_ignore_fields"])
    normalized_inputs = {
        name: {key: value for key, value in call.get("inputs", {}).items()
               if key not in ignored_fields}
        for name, call in request_calls.items()
    }
    check("Equivalent request inputs",
          normalized_inputs["php"] == normalized_inputs["csharp"],
          "PHP and C# payloads match after excluding configured case-specific fields")
    missing = missing_response_fields(bodies["php"], bodies["csharp"]) if bodies["php"] is not None and bodies["csharp"] is not None else ["response is not valid JSON"]
    check("Response pattern", not missing,
          "C# contains the PHP response fields and elements" if not missing else ", ".join(missing))
    check("Response message", response_message(php_response) == response_message(csharp_response),
          f"PHP: {response_message(php_response)}; C#: {response_message(csharp_response)}")
    unconfigured = []
    for name, response in responses.items():
        duration = response.elapsed.total_seconds() * 1000
        reference = limits.get("max_response_time_ms")
        unconfigured.append(
            f"INFO — {name} response duration: {duration:.0f} ms"
            + (f"; reference {reference} ms" if reference is not None else "")
        )
        for label, actual, key, unit in (
            ("response size", len(response.content), "max_response_size_bytes", "bytes"),
        ):
            limit = limits.get(key)
            if limit is None:
                unconfigured.append(f"NOT CONFIGURED — {name} {label}: {actual:.0f} {unit}")
            else:
                check(f"{name} {label}", actual <= limit,
                      f"{actual:.0f} {unit}; maximum {limit} {unit}")
    persisted_records = {}
    for api_name, context in api_contexts.items():
        record = find_case(
            get_worklist(context["session"], context["base_url"], api_activity),
            context["case_id"],
        )
        assert record is not None, (
            f"{api_name} case {context['case_id']} is missing from Completed."
        )
        assert (
            record.get(CONFIG["worklist"]["resolved_status_field"])
            == CONFIG["worklist"]["resolved_status_value"]
        ), f"{api_name} case did not reach acknowledged status."
        persisted_records[api_name] = record
        print(
            f"  Verified {api_name} case is acknowledged.",
            flush=True,
        )
    for field in limits["persisted_parity_fields"]:
        php_value = persisted_records["php"].get(field)
        csharp_value = persisted_records["csharp"].get(field)
        check(f"Persisted {field} parity", php_value == csharp_value,
              f"PHP: {php_value!r}; C#: {csharp_value!r}")
    summary = "\n".join(f"{'PASS' if passed else 'FAIL'} — {label}: {detail}" for label, passed, detail in checks)
    if unconfigured:
        summary += "\n" + "\n".join(unconfigured)
    check_results = {label: (passed, detail) for label, passed, detail in checks}

    def check_status(label):
        return "PASS" if check_results[label][0] else "FAIL"

    def response_error(name):
        body = bodies[name]
        business = body.get("response", body) if isinstance(body, dict) else {}
        return business.get("error") if isinstance(business, dict) else None

    def response_business_message(name):
        body = bodies[name]
        business = body.get("response", body) if isinstance(body, dict) else {}
        return business.get("message", "") if isinstance(business, dict) else ""

    response_pattern = (
        "Reference response",
        "Contains all PHP response fields and elements" if not missing else ", ".join(missing),
    )
    parity = normalized_inputs["php"] == normalized_inputs["csharp"]
    reference_ms = limits.get("max_response_time_ms")
    durations_ms = {
        name: response.elapsed.total_seconds() * 1000 for name, response in responses.items()
    }
    comparison_rows = [
        {"label": "HTTP Response Code", "php": str(php_response.status_code),
         "csharp": str(csharp_response.status_code), "status": check_status("Response code")},
        {"label": "Response Body", "php": "Valid, non-empty JSON" if check_results["php body"][0] else "Invalid, null, or empty JSON",
         "csharp": "Valid, non-empty JSON" if check_results["csharp body"][0] else "Invalid, null, or empty JSON",
         "status": "PASS" if check_results["php body"][0] and check_results["csharp body"][0] else "FAIL"},
        {"label": "Business Error Code", "php": str(response_error("php")),
         "csharp": str(response_error("csharp")),
         "status": "PASS" if check_results["php business error"][0] and check_results["csharp business error"][0] else "FAIL"},
        {"label": "Business Error Parity", "php": str(response_error("php")),
         "csharp": str(response_error("csharp")), "status": check_status("Business error parity")},
        {"label": "Business Message", "php": str(response_business_message("php")),
         "csharp": str(response_business_message("csharp")), "status": check_status("Business message parity")},
        {"label": "Equivalent Request Inputs", "php": "Matching" if parity else "Different",
         "csharp": "Matching" if parity else "Different", "status": check_status("Equivalent request inputs")},
        {"label": "Response Pattern", "php": response_pattern[0],
         "csharp": response_pattern[1], "status": check_status("Response pattern")},
        {"label": "Response Message", "php": response_message(php_response),
         "csharp": response_message(csharp_response), "status": check_status("Response message")},
        {"label": "Response Size", "php": f"{len(php_response.content):,} bytes",
         "csharp": f"{len(csharp_response.content):,} bytes",
         "status": "PASS" if check_results["php response size"][0] and check_results["csharp response size"][0] else "FAIL"},
        {"label": "Maximum Response Size", "php": f"{limits['max_response_size_bytes']:,} bytes",
         "csharp": f"{limits['max_response_size_bytes']:,} bytes", "status": "—"},
    ]
    for field in limits["persisted_parity_fields"]:
        comparison_rows.append({
            "label": f"Persisted {field}",
            "php": str(persisted_records["php"].get(field)),
            "csharp": str(persisted_records["csharp"].get(field)),
            "status": check_status(f"Persisted {field} parity"),
        })
    comparison_rows.extend([
        {"label": "Response Duration", "php": f"{durations_ms['php']:,.0f} ms",
         "csharp": f"{durations_ms['csharp']:,.0f} ms", "status": "INFO"},
        {"label": "Performance Reference", "php": f"{reference_ms:,} ms" if reference_ms is not None else "—",
         "csharp": f"{reference_ms:,} ms" if reference_ms is not None else "—", "status": "—"},
    ])
    for name, label in (("php", "PHP Performance"), ("csharp", "C# Performance")):
        if reference_ms is None:
            performance, status = "Reference not configured", "—"
        else:
            delta = abs(durations_ms[name] - reference_ms)
            performance = f"{delta:,.0f} ms {'below' if durations_ms[name] <= reference_ms else 'above'} reference"
            status = "PASS" if durations_ms[name] <= reference_ms else "SLOW"
        comparison_rows.append({
            "label": label,
            "php": performance if name == "php" else "—",
            "csharp": performance if name == "csharp" else "—",
            "status": status,
        })
    resolve_calls = [call for call in api_activity.calls
                     if call["operation"].startswith("Resolve case (")]
    if resolve_calls:
        resolve_calls[0]["comparison_checks"] = summary
        resolve_calls[0]["comparison_table"] = {
            "functional_passed": all(passed for passed, _, _ in checks),
            "rows": comparison_rows,
        }
    assert all(passed for _, passed, _ in checks), "\n".join(
        f"{label}: {detail}" for label, passed, detail in checks if not passed
    )
    print("  PHP and C# business responses and persisted fields match.", flush=True)


@pytest.mark.parametrize(
    "test_case_id,test_config",
    case_test_parameters("CRI_004"),
)
def test_CRI_004_empty_resolve_note_is_rejected(
    case_context, test_case_id, test_config, api_activity, record_property
):
    """Reject an empty resolve note without changing the case."""
    print(f"\n{test_case_id}: Empty resolve note should be rejected.", flush=True)
    record_property("Scenario", test_config["scenario"].format(api=test_config["api"]))
    api = CONFIG["resolve_apis"][test_config["api"]]
    url = api.get("url") or (
        f"{case_context['base_url'].rstrip('/')}/{api['path'].lstrip('/')}"
    )
    response = send_resolve_request(
        case_context["session"],
        url,
        configured_payload(case_context["case_id"], test_config["resolve_note"]),
        test_config["api"],
        api_activity,
        raise_for_status=False,
    )
    assert_case_status(case_context, test_config, api_activity)
    assert_request_rejected(response, test_config["expected_response_codes"], "empty resolve_note")
    print("  Empty note rejected; case status is unchanged.", flush=True)


@pytest.mark.parametrize(
    "test_case_id,test_config",
    case_test_parameters("CRI_005"),
)
def test_CRI_005_invalid_case_id_is_rejected(
    case_context, test_case_id, test_config, api_activity, record_property
):
    """Reject an invalid case ID without changing a real case."""
    print(f"\n{test_case_id}: Invalid case ID should be rejected.", flush=True)
    record_property("Scenario", test_config["scenario"].format(api=test_config["api"]))
    api = CONFIG["resolve_apis"][test_config["api"]]
    url = api.get("url") or (
        f"{case_context['base_url'].rstrip('/')}/{api['path'].lstrip('/')}"
    )
    payload = configured_payload(str(test_config["invalid_case_id"]))
    response = send_resolve_request(
        case_context["session"],
        url,
        payload,
        test_config["api"],
        api_activity,
        raise_for_status=False,
    )
    assert_case_status(case_context, test_config, api_activity)
    assert_request_rejected(response, test_config["expected_response_codes"], "invalid case ID")
    print("  Invalid ID rejected; selected case status is unchanged.", flush=True)


@pytest.mark.parametrize(
    "test_case_id,test_config",
    case_test_parameters("CRI_006"),
)
def test_CRI_006_missing_required_fields_are_rejected(
    cri006_case_context, test_case_id, test_config, api_activity, record_property
):
    """Reject resolve requests missing required fields."""
    print(f"\n{test_case_id}: Missing required fields should be rejected.", flush=True)
    record_property("Scenario", test_config["scenario"].format(api=test_config["api"]))
    case_context = cri006_case_context
    api = CONFIG["resolve_apis"][test_config["api"]]
    url = api.get("url") or (
        f"{case_context['base_url'].rstrip('/')}/{api['path'].lstrip('/')}"
    )

    for missing_field in test_config["missing_fields"]:
        payload = configured_payload(case_context["case_id"])
        payload.pop(missing_field)
        response = send_resolve_request(
            case_context["session"],
            url,
            payload,
            test_config["api"],
            api_activity,
            raise_for_status=False,
        )
        assert_case_status(case_context, test_config, api_activity)
        expected_codes = test_config["expected_response_codes"][missing_field]
        assert_request_rejected(response, expected_codes, f"request without {missing_field}")
        print(f"  Request without {missing_field} was rejected.", flush=True)

    print("  Selected case status is unchanged.", flush=True)


@pytest.mark.parametrize(
    "test_case_id,test_config",
    case_test_parameters("CRI_007"),
)
def test_CRI_007_missing_authentication_is_rejected(
    case_context, test_case_id, test_config, api_activity, record_property
):
    """Reject an unauthenticated resolve request without changing the case."""
    print(f"\n{test_case_id}: Missing authentication should be rejected.", flush=True)
    record_property("Scenario", test_config["scenario"].format(api=test_config["api"]))
    api = CONFIG["resolve_apis"][test_config["api"]]
    url = api.get("url") or (
        f"{case_context['base_url'].rstrip('/')}/{api['path'].lstrip('/')}"
    )
    unauthenticated_session = requests.Session()
    response = send_resolve_request(
        unauthenticated_session,
        url,
        configured_payload(case_context["case_id"]),
        test_config["api"],
        api_activity,
        raise_for_status=False,
    )
    assert_case_status(case_context, test_config, api_activity)
    assert response.status_code in test_config["expected_response_codes"], (
        "Expected an unauthorized response when no authentication token is sent, "
        f"got {response.status_code}."
    )
    print("  Unauthorized request rejected; case status is unchanged.", flush=True)


@pytest.mark.parametrize(
    "test_case_id,test_config",
    case_test_parameters("CRI_008"),
)
def test_CRI_008_repeated_resolution_is_rejected(
    already_resolved_case_context,
    test_case_id,
    test_config,
    api_activity,
    record_property,
):
    """Verify repeat resolution is rejected for an acknowledged case."""
    print(
        f"\n{test_case_id}: Repeat resolution should be rejected.",
        flush=True,
    )
    record_property("Scenario", test_config["scenario"].format(api=test_config["api"]))

    case_context = already_resolved_case_context
    api = CONFIG["resolve_apis"][test_config["api"]]
    url = api.get("url") or (
        f"{case_context['base_url'].rstrip('/')}/{api['path'].lstrip('/')}"
    )
    response = send_resolve_request(
        case_context["session"],
        url,
        configured_payload(case_context["case_id"]),
        test_config["api"],
        api_activity,
        raise_for_status=False,
    )
    assert response.status_code in test_config["expected_http_statuses"], (
        f"Repeated resolution returned HTTP {response.status_code}; expected "
        f"{test_config['expected_http_statuses']}."
    )
    response_body = response.json()
    business_response = response_body.get("response", response_body)
    assert (
        business_response.get(test_config["response_error_field"])
        == test_config["response_error_value"]
    ), "Repeated resolve did not return the configured business error."
    assert (
        business_response.get(test_config["response_message_field"])
        == test_config["response_message_value"]
    ), "Repeated resolve returned an unexpected business message."

    records = get_worklist(
        case_context["session"], case_context["base_url"], api_activity
    )
    matching_records = [
        record for record in records
        if str(record.get("case_id")) == case_context["case_id"]
    ]
    assert len(matching_records) == test_config["expected_worklist_occurrences"], (
        "Repeated resolution changed the number of matching worklist records."
    )
    record = matching_records[0]
    assert record is not None, (
        f"Case {case_context['case_id']} is missing from Completed worklist."
    )
    assert (
        record.get(test_config["final_status_field"])
        == test_config["final_status_value"]
    ), "Already acknowledged case changed status after repeated resolution."
    print(
        "  Repeat request rejected; case remains acknowledged.",
        flush=True,
    )


@pytest.mark.parametrize(
    "test_case_id,test_config",
    case_test_parameters("CRI_009"),
)
def test_CRI_009_failed_resolve_keeps_case_unchanged(
    cri006_case_context,
    test_case_id,
    test_config,
    api_activity,
    record_property,
):
    """Verify a failed resolve request leaves the CRI_006 case unchanged."""
    print(
        f"\n{test_case_id}: Failed resolve should leave the case unchanged.",
        flush=True,
    )
    record_property("Scenario", test_config["scenario"].format(api=test_config["api"]))

    case_context = cri006_case_context
    case_id = case_context["case_id"]
    initial_record = case_context["initial_record"]
    status_field = test_config["sub_status_field"]
    assert initial_record.get(status_field) == test_config["initial_sub_status"]
    initial_values = {
        field: initial_record.get(field)
        for field in test_config["unchanged_fields"]
    }

    api = CONFIG["resolve_apis"][test_config["api"]]
    url = api.get("url") or (
        f"{case_context['base_url'].rstrip('/')}/{api['path'].lstrip('/')}"
    )
    payload = configured_payload(case_id)
    payload.pop(test_config["failed_request_missing_field"])
    response = send_resolve_request(
        case_context["session"],
        url,
        payload,
        test_config["api"],
        api_activity,
        raise_for_status=False,
    )

    final_record = find_case(
        get_worklist(case_context["session"], case_context["base_url"], api_activity),
        case_id,
    )
    assert final_record is not None, (
        f"Case {case_id} is missing from Completed worklist."
    )
    final_values = {
        field: final_record.get(field)
        for field in test_config["unchanged_fields"]
    }
    assert final_values == initial_values, (
        f"Case {case_id} changed after the failed request: "
        f"initial={initial_values}, final={final_values}."
    )
    assert final_record.get(status_field) == test_config["initial_sub_status"], (
        f"Case {case_id} no longer has {status_field}="
        f"{test_config['initial_sub_status']!r} in the Completed worklist."
    )
    resolve_call = next(call for call in reversed(api_activity.calls)
                        if call["operation"].startswith("Resolve case ("))
    resolve_call["response_message"] += "\n" + test_config[
        "unchanged_response_message"
    ].format(case_id=case_id)
    assert_request_rejected(response, test_config["expected_response_codes"], "invalid resolve request")
    print(
        "  Failed request did not change the case status or sub_status.",
        flush=True,
    )


@pytest.mark.parametrize(
    "test_case_id,test_config",
    case_test_parameters("CRI_010") + case_test_parameters("CRI_011"),
)
def test_CRI_010_011_invalid_fields_are_rejected(
    case_context, test_case_id, test_config, api_activity, record_property,
):
    """Reject invalid imaging-center and resolve-note values independently."""
    field = test_config["invalid_field"]
    record_property("Scenario", test_config["scenario"].format(api=test_config["api"]))
    api = CONFIG["resolve_apis"][test_config["api"]]
    url = api.get("url") or (
        f"{case_context['base_url'].rstrip('/')}/{api['path'].lstrip('/') }"
    )
    payload = configured_payload(case_context["case_id"])
    payload[field] = test_config["invalid_value"]
    response = send_resolve_request(
        case_context["session"], url, payload, test_config["api"],
        api_activity, raise_for_status=False,
    )
    assert_case_status(case_context, test_config, api_activity)
    assert_request_rejected(
        response, test_config["expected_response_codes"], f"invalid {field}"
    )
