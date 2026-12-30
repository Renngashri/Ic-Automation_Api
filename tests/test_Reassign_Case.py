import json
import os
from pathlib import Path
import re
import tempfile
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import requests
from dotenv import load_dotenv

with (Path(__file__).resolve().parents[1] / "config.json").open(encoding="utf-8") as config_file:
    ROOT_CONFIG = json.load(config_file)
CONFIG = ROOT_CONFIG["CONFIG"]


PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")

REASSIGN_CONFIG = CONFIG["reassign_case"]
_LIVE_REASSIGN = json.load(open(str(PROJECT_ROOT / "config.json"), encoding="utf-8"))["LIVE_CASE_INPUTS"].get("reassign") or {}
for _scenario, _input in _LIVE_REASSIGN.items():
    if _scenario in REASSIGN_CONFIG["test_cases"]:
        case_numbers = _input.get("case_numbers", []) if isinstance(_input, dict) else _input
        if not isinstance(case_numbers, (list, tuple)):
            case_numbers = [] if case_numbers in (None, "") else [case_numbers]
        REASSIGN_CONFIG["test_cases"][_scenario]["case_numbers"] = list(case_numbers)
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


def configured_test_case(test_case_id):
    return pytest.param(
        test_case_id,
        REASSIGN_CONFIG["test_cases"][test_case_id],
        id=test_case_id,
    )


def record_reassign_report_details(record_property, test_case_id, test_config):
    """Attach the supplied test case ID and full specification to the report."""
    record_property("Scenario", f"{test_case_id} - {test_config['scenario']}")
    record_property("report_case_id", test_case_id)
    record_property(
        "report_description",
        "Preconditions: {preconditions} Test steps: {steps} Expected result: {expected_result}".format(
            **test_config
        ),
    )
    record_property("expected", test_config.get("expected_result", ""))


@pytest.fixture(scope="module")
def reassign_run_metadata():
    started_at = datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory(prefix="reassign-results-") as directory:
        yield {
            "run_id": uuid4().hex,
            "started_at": started_at.isoformat(),
            "started_at_epoch": started_at.timestamp(),
            "result_directory": directory,
        }


def result_artifact_path(test_case_id, run_metadata):
    return Path(run_metadata["result_directory"]) / f"{test_case_id}_result.json"


def write_result_artifact(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    temporary_path.write_text(
        json.dumps(contents, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    temporary_path.replace(path)


def assert_fresh_result_artifact(saved, run_metadata, source_test_case):
    assert saved.get("run_id") == run_metadata["run_id"], (
        f"The {source_test_case} result artifact is from a different pytest run."
    )
    assert saved.get("started_at") == run_metadata["started_at"], (
        f"The {source_test_case} result artifact has an unexpected run timestamp."
    )
    created_epoch = saved.get("created_at_epoch")
    assert isinstance(created_epoch, (int, float)), (
        f"The {source_test_case} result artifact has no valid creation timestamp."
    )
    assert created_epoch >= run_metadata["started_at_epoch"], (
        f"The {source_test_case} result artifact predates this pytest run."
    )
    assert saved.get("status") == "success", (
        f"{source_test_case} did not complete successfully; its artifact is "
        "incomplete or invalid."
    )


@pytest.fixture(scope="module")
def reassign_read_context():
    api_token = os.getenv("UAT_API_TOKEN")
    assert api_token, "UAT_API_TOKEN must be set in the environment."

    configured_base_url = os.getenv(
        "ANALYTICS_UAT_BASE_URL",
        REASSIGN_CONFIG["analytics_base_url"],
    ).strip()
    parsed_base_url = urlsplit(configured_base_url)
    # All Reassign endpoint paths in config are rooted at the host. If the
    # environment value already contains an API path, joining it directly
    # duplicates segments (for example, /api/api/v2/case/...).
    analytics_base_url = (
        f"{parsed_base_url.scheme}://{parsed_base_url.netloc}"
        if parsed_base_url.scheme and parsed_base_url.netloc
        else configured_base_url.rstrip("/")
    )
    session = requests.Session()
    auth_scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
    session.headers["Authorization"] = (
        f"{auth_scheme} {api_token}" if auth_scheme else api_token
    )
    return {
        "session": session,
        "analytics_base_url": analytics_base_url,
    }


@pytest.fixture(scope="module")
def reassign_context(reassign_read_context):
    return reassign_read_context


def api_url(base_url, path):
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def get_case_id(case_record):
    for field in REASSIGN_CONFIG["case_id_fields"]:
        case_id = case_record.get(field)
        if case_id is not None and str(case_id).strip():
            return case_id
    return None


def get_case_by_number_via_csharp(
    context, api_activity, case_number, expected_status="posted",
    show_in_report=False,
):
    """Resolve a configured case number to its C# case ID and details."""
    lookup = REASSIGN_CONFIG["case_number_lookup"]
    url = api_url(
        context["analytics_base_url"],
        lookup["path"].format(case_number=case_number),
    )
    try:
        response = context["session"].request(
            lookup["method"], url, timeout=CONFIG["request_timeout_seconds"]
        )
    except requests.RequestException as exc:
        pytest.fail(
            f"C# case lookup request failed for configured case number "
            f"{case_number}: {type(exc).__name__}: {exc}"
        )
    try:
        body = response.json()
    except ValueError:
        body = None
    api_activity({
        "operation": "Resolve configured case number to C# case ID",
        "method": lookup["method"],
        "url": f"{urlsplit(url).netloc}{urlsplit(url).path}",
        "http_status": response.status_code,
        "inputs": {"case_number": case_number},
        "response_message": response.reason,
        "response_body": response.text,
        "omit_from_report": not show_in_report,
    })
    case_lookup_activity_index = (
        len(api_activity.calls) - 1
        if getattr(api_activity, "calls", None)
        else None
    )
    # The case service currently reports an unknown case number as HTTP 500
    # with an application error envelope (rather than HTTP 404). Treat that
    # specific response as unavailable test data, not as an API regression.
    app_response = body.get("response", {}) if isinstance(body, dict) else {}
    app_message = " ".join(
        str(app_response.get(key, ""))
        for key in ("message", "sys_msg")
        if isinstance(app_response, dict)
    ).strip()
    case_not_found = (
        response.status_code == 404
        or (
            isinstance(app_response, dict)
            and str(app_response.get("error", "")) == "1"
            and "case not found" in app_message.casefold()
        )
    )
    if case_not_found:
        # In some UAT states the detail endpoint cannot resolve a case that is
        # still present on its status worklist. Resolve it from the matching
        # C# worklist before deciding it is absent.
        if getattr(api_activity, "calls", None):
            api_activity.calls[-1]["omit_from_report"] = False
            api_activity.calls[-1]["response_message"] = (
                f"{response.reason}; {app_message or 'case not found'}; "
                "checking status worklist"
            )
        status_to_worklist = {
            "posted": "posted",
            "completed": "completed",
            "in progress": "inprogress",
            "inprogress": "inprogress",
        }
        fallback_worklists = (
            [status_to_worklist.get(str(expected_status).casefold(), "posted")]
            if expected_status is not None
            else ["posted", "completed", "inprogress"]
        )
        details = None
        fallback_worklist = fallback_worklists[0]
        for fallback_worklist in fallback_worklists:
            worklist_cases = get_verification_worklist_cases(
                context, api_activity, case_numbers=[case_number],
                worklist=fallback_worklist,
            )
            details = next(
                (
                    row for row in worklist_cases
                    if isinstance(row, dict)
                    and str(row.get(lookup["case_number_field"])) == str(case_number)
                ),
                None,
            )
            if details is not None:
                break
        if details is None:
            pytest.skip(
                f"Case number {case_number} was not found by the case detail API "
                f"or in its status worklist (detail API: HTTP {response.status_code}; "
                f"{app_message or response.reason}). No reassignment request was sent."
            )
        if case_lookup_activity_index is not None:
            api_activity.calls[case_lookup_activity_index]["response_message"] = (
                f"{response.reason}; {app_message or 'case not found'}; "
                f"case resolved from {fallback_worklist} worklist"
            )
    else:
        assert response.status_code == lookup["expected_http_status"], (
            f"C# case lookup for case number {case_number} returned HTTP "
            f"{response.status_code}; expected {lookup['expected_http_status']}. "
            f"Response: {response.text[:1000]}"
        )
        assert isinstance(body, dict), (
            f"C# case lookup for case number {case_number} did not return a JSON object."
        )
        try:
            details = value_at_path(body, lookup["case_record_path"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            pytest.skip(
                f"C# case lookup returned no case record for configured case number "
                f"{case_number}: {type(exc).__name__}."
            )
    if not isinstance(details, dict):
        pytest.skip(
            f"C# case lookup returned no case record for configured case number "
            f"{case_number}; the case is unavailable."
        )
    case_id = get_case_id(details)
    if case_id is None:
        pytest.skip(
            f"C# case lookup returned no case ID for configured case number "
            f"{case_number}; the case is unavailable for this test."
        )
    returned_number = details.get(lookup["case_number_field"])
    assert str(returned_number) == str(case_number), (
        f"C# case lookup mismatch: requested case number {case_number}, "
        f"API returned {returned_number!r}."
    )
    case = {**details, lookup["case_number_field"]: returned_number}
    status_field = REASSIGN_CONFIG["case_status_field"]
    if case.get(status_field) is None:
        pytest.skip(
            f"C# case lookup found case number {case_number} (case_id {case_id}) "
            f"but did not return {status_field}; cannot confirm it is eligible."
        )
    if expected_status == "posted":
        expected_status = REASSIGN_CONFIG["case_status_value"]
    if expected_status is not None and str(case.get(status_field)).casefold() != str(
        expected_status
    ).casefold():
        pytest.skip(
            f"Configured case number {case_number} (case_id {case_id}) is not "
            f"eligible for reassignment: {status_field}="
            f"{case.get(status_field)!r}; expected {expected_status!r}."
        )
    return case


def value_at_path(value, path):
    for key in path:
        value = value[key] if isinstance(value, dict) else value[int(key)]
    return value


def find_case_by_id(records, case_id):
    return next(
        (
            record
            for record in records
            if isinstance(record, dict)
            and str(get_case_id(record)) == str(case_id)
        ),
        None,
    )


def case_diagnostics(case):
    if case is None:
        return {"present": False}
    return {
        "present": True,
        **{field: case.get(field) for field in REASSIGN_CONFIG["diagnostic_fields"]},
    }


def normalize_state_value(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def snapshot_case_states(context, api_activity, cases, show_in_report=False):
    fields = REASSIGN_CONFIG["negative_state_fields"]
    lookup = REASSIGN_CONFIG["case_number_lookup"]
    state = {}
    for source_case in cases:
        case_number = source_case[lookup["case_number_field"]]
        record = get_case_by_number_via_csharp(
            context, api_activity, case_number, expected_status=None,
            show_in_report=show_in_report,
        )
        state[str(get_case_id(record))] = {
            field: normalize_state_value(record.get(field)) for field in fields
        }
    return state


def verify_final_case_details(
    context,
    api_activity,
    source_case,
    test_config,
    assignment_payload,
):
    verification = REASSIGN_CONFIG["verification"]
    final_cases = get_verification_worklist_cases(
        context,
        api_activity,
        case_ids=[get_case_id(source_case)],
        case_numbers=[source_case[REASSIGN_CONFIG["case_number_lookup"]["case_number_field"]]],
    )
    case_id = get_case_id(source_case)
    final_case = find_case_by_id(final_cases, case_id)
    assert final_case is not None, (
        f"Assigned case {case_id} was not found in the "
        f"{verification['worklist']} worklist."
    )

    status_field = verification["case_status_field"]
    expected_status = test_config.get(
        "expected_case_status",
        REASSIGN_CONFIG["case_status_value"],
    )
    assert final_case.get(status_field) == expected_status, (
        f"Case {case_id} has {status_field}={final_case.get(status_field)!r}; "
        f"expected {expected_status!r}."
    )

    radiologist_field = verification["radiologist_list_field"]
    radiologists = final_case.get(radiologist_field)
    if isinstance(radiologists, str):
        try:
            radiologists = json.loads(radiologists)
        except ValueError as exc:
            raise AssertionError(
                f"Case {case_id} has invalid JSON in {radiologist_field!r}."
            ) from exc
    assert isinstance(radiologists, list), (
        f"Case {case_id} must have a list in {radiologist_field!r}."
    )
    radiologist_id_field = verification["radiologist_id_field"]
    expected_radiologist_id = str(assignment_payload["radiologist_list"])
    assigned_radiologists = [
        radiologist
        for radiologist in radiologists
        if isinstance(radiologist, dict)
        and str(radiologist.get(radiologist_id_field))
        == expected_radiologist_id
    ]
    assert assigned_radiologists, (
        f"Case {case_id} is not assigned to radiologist "
        f"{expected_radiologist_id}."
    )

    assignment_fields = {
        **verification["assignment_fields"],
        **test_config.get("assignment_field_overrides", {}),
    }
    for payload_field, case_field in assignment_fields.items():
        expected_value = assignment_payload[payload_field]
        actual_value = final_case.get(case_field)
        assert str(actual_value) == str(expected_value), (
            f"Case {case_id} has {case_field}={actual_value!r}; "
            f"expected {expected_value!r}."
        )

    for field in verification["unchanged_fields"]:
        assert final_case.get(field) == source_case.get(field), (
            f"Case {case_id} changed {field} from "
            f"{source_case.get(field)!r} to {final_case.get(field)!r}."
        )


def get_verification_worklist_cases(
    context, api_activity, timeout_seconds=None, case_ids=None, case_numbers=None,
    worklist="unassigned",
):
    config = REASSIGN_CONFIG
    url = config.get("verification_worklist_urls", {}).get(
        worklist, config["verification_worklist_url"]
    )
    try:
        response = context["session"].request(
            config["verification_worklist_method"],
            url,
            timeout=(
                min(CONFIG["request_timeout_seconds"], timeout_seconds)
                if timeout_seconds is not None
                else CONFIG["request_timeout_seconds"]
            ),
        )
    except requests.RequestException as exc:
        pytest.fail(
            "C# reassignment verification GET request failed: "
            f"{type(exc).__name__}: {exc}"
        )
    try:
        body = response.json()
    except ValueError:
        body = None
    nested_response = (
        body.get(config["response_object_field"])
        if isinstance(body, dict)
        else None
    )
    api_activity(
        {
            "operation": "Retrieve reassignment verification worklist",
            "method": config["verification_worklist_method"],
            "url": f"{urlsplit(url).netloc}{urlsplit(url).path}",
            "http_status": response.status_code,
            "inputs": {
                "imaging_center_id": config["worklist_img_center_id"],
                "worklist": worklist,
                "case_ids": case_ids or [],
                "case_numbers": case_numbers or [],
            },
            "response_message": (
                nested_response.get(
                    config["response_message_field"], response.reason
                )
                if isinstance(nested_response, dict)
                else response.reason
            ),
            "response_body": response.text,
            # Worklist reads are setup/verification detail; keep the result
            # evidence focused on the assignment request in the HTML report.
            "omit_from_report": True,
        }
    )
    assert response.ok, (
        f"Reassignment verification worklist returned HTTP "
        f"{response.status_code}."
    )
    cases = (
        body.get(config["verification_worklist_response_list_field"])
        if isinstance(body, dict)
        else None
    )
    assert isinstance(cases, list), (
        "Reassignment verification worklist response must contain a list in "
        f"{config['verification_worklist_response_list_field']!r}."
    )
    return cases


def worklist_assignment_errors(records, case_ids, test_config, saved):
    errors = []
    for case_id in case_ids:
        case = find_case_by_id(records, case_id)
        if case is None:
            errors.append(f"Case {case_id} is absent from {test_config['worklist']}.")
            continue
        status = case.get(test_config["case_status_field"])
        if status != test_config["expected_case_status"]:
            errors.append(f"Case {case_id} has unexpected status {status!r}.")
        radiologists = case.get(test_config["radiologist_list_field"])
        if isinstance(radiologists, str):
            try:
                radiologists = json.loads(radiologists)
            except ValueError:
                radiologists = None
        if not isinstance(radiologists, list) or not any(
            isinstance(radiologist, dict)
            and str(radiologist.get(test_config["radiologist_id_field"]))
            == str(saved["radiologist_id"])
            for radiologist in radiologists
        ):
            errors.append(
                f"Case {case_id} does not list expected radiologist "
                f"{saved['radiologist_id']!r}."
            )
        for field, expected_value in saved.get("assignment_details", {}).items():
            actual_value = case.get(field)
            if str(actual_value) != str(expected_value):
                errors.append(
                    f"Case {case_id} has {field}={actual_value!r}; "
                    f"expected {expected_value!r}."
                )
    return errors


def select_posted_cases(
    context, api_activity, case_count, case_numbers=None, expected_status="posted",
    test_case_id="this test case",
):
    if not case_numbers:
        pytest.skip(
            f"Configure LIVE_CASE_INPUTS.reassign.{test_case_id}.case_numbers "
            f"with {case_count} case number(s); this scenario requires explicit "
            "case input."
        )
    if len(case_numbers) < case_count:
        pytest.skip(
            f"This test requires {case_count} case number(s), but only "
            f"{len(case_numbers)} are configured."
        )
    if len({str(number) for number in case_numbers[:case_count]}) != case_count:
        pytest.fail(
            f"LIVE_CASE_INPUTS.reassign.{test_case_id}.case_numbers must contain "
            "distinct case numbers for each requested case."
        )
    if any(isinstance(number, bool) or not str(number).isdigit() for number in case_numbers):
        pytest.fail(
            f"LIVE_CASE_INPUTS.reassign.{test_case_id}.case_numbers must contain "
            "only numeric case numbers."
        )
    return [
        get_case_by_number_via_csharp(
            context, api_activity, case_number, expected_status=expected_status
        )
        for case_number in case_numbers[:case_count]
    ]


def build_case_payload(case, config):
    case_payload = {
        "case_id": get_case_id(case),
        "case_status": case[config["case_status_field"]],
        "assign_overflow_type": config["payload"]["assign_overflow_type"],
    }
    missing_fields = []
    for payload_field, source_field in config["case_payload_fields"].items():
        if source_field not in case or case[source_field] is None:
            missing_fields.append(source_field)
        else:
            case_payload[payload_field] = case[source_field]
    assert not missing_fields, (
        "Selected posted case is missing required assignment fields: "
        f"{', '.join(missing_fields)}."
    )
    return case_payload


@pytest.mark.parametrize(
    "test_case_id,test_config",
    [
        configured_test_case(test_case_id)
        for test_case_id in REASSIGN_CONFIG["test_cases"]
        if REASSIGN_CONFIG["test_cases"][test_case_id]["scenario_type"]
        == "success"
    ],
)
def test_reassign_dedicated_posted_case(
    test_case_id,
    test_config,
    reassign_context,
    reassign_run_metadata,
    api_activity,
    record_property,
):
    """Re-assign dedicated Posted test cases and validate the assignment response."""
    config = REASSIGN_CONFIG
    requested_count = test_config["case_count"]
    case_numbers = test_config.get("case_numbers", [])
    if test_config.get("save_reassignment_result"):
        result_path = result_artifact_path(
            test_case_id, reassign_run_metadata
        )
        write_result_artifact(result_path, {
            "test_case_id": test_case_id,
            **reassign_run_metadata,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "created_at_epoch": datetime.now(timezone.utc).timestamp(),
            "status": "incomplete",
        })
    if test_config.get("scenario"):
        record_reassign_report_details(record_property, test_case_id, test_config)
    cases = select_posted_cases(
        reassign_context,
        api_activity,
        requested_count,
        case_numbers=case_numbers,
        test_case_id=test_case_id,
    )
    case_ids = [get_case_id(case) for case in cases]
    assignment_inputs = {
        "target_radiologist_id": config["payload"]["radiologist_list"],
    }
    case_payloads = [
        build_case_payload(case, config) for case in cases
    ]

    payload = {
        **config["payload"],
        "cases": case_payloads,
        "img_center_id": config["assign_img_center_id"],
    }
    required_request_fields = config["api_contract"]["success_request_fields"]
    assert set(required_request_fields) <= set(payload), (
        "Reassignment payload does not satisfy configured API contract fields: "
        f"{sorted(set(required_request_fields) - set(payload))}."
    )
    assign_path = config["assign_path"].format(
        assign_img_center_id=config["assign_img_center_id"]
    )
    url = api_url(reassign_context["analytics_base_url"], assign_path)
    try:
        response = reassign_context["session"].request(
            config["method"],
            url,
            json=payload,
            timeout=CONFIG["request_timeout_seconds"],
        )
    except requests.RequestException as exc:
        pytest.fail(
            f"C# reassignment POST request failed for {test_case_id}: "
            f"{type(exc).__name__}: {exc}"
        )
    try:
        body = response.json()
    except ValueError:
        body = None
    nested_response = (
        body.get(config["response_object_field"])
        if isinstance(body, dict)
        else None
    )
    api_activity(
        {
            "operation": "Re-assign posted case",
            "method": config["method"],
            "url": f"{urlsplit(url).netloc}{urlsplit(url).path}",
            "http_status": response.status_code,
            "inputs": {
                "case_numbers": [
                    case.get(REASSIGN_CONFIG["case_number_lookup"]["case_number_field"])
                    for case in cases
                ],
                **assignment_inputs,
                "case_ids": case_ids,
                "img_center_id": config["assign_img_center_id"],
            },
            "response_message": (
                nested_response.get("message", response.reason)
                if isinstance(nested_response, dict)
                else response.reason
            ),
            "response_body": response.text,
        }
    )

    expected_status = test_config.get(
        "expected_http_status", config["expected_http_status"]
    )
    assert response.status_code == expected_status, (
        f"Re-assignment returned HTTP {response.status_code}; "
        f"expected {expected_status}."
    )
    assert isinstance(body, dict), "Re-assignment response must be JSON."
    assert set(config["api_contract"]["success_response_fields"]) <= set(body), (
        "Re-assignment response is missing configured contract fields: "
        f"{sorted(set(config['api_contract']['success_response_fields']) - set(body))}."
    )
    assert isinstance(nested_response, dict), (
        "Re-assignment response must contain a "
        f"{config['response_object_field']!r} object."
    )
    assert set(config["api_contract"]["business_response_fields"]) <= set(nested_response), (
        "Re-assignment business response is missing configured contract fields: "
        f"{sorted(set(config['api_contract']['business_response_fields']) - set(nested_response))}."
    )
    expected_error = test_config.get(
        "expected_response_error", config["expected_response_error"]
    )
    error_field = config["response_error_field"]
    assert nested_response.get(error_field) == expected_error, (
        f"Re-assignment response {error_field} was "
        f"{nested_response.get(error_field)!r}; "
        f"expected {expected_error!r}: "
        f"{nested_response.get(config['response_message_field'], 'No response message')}"
    )
    expected_count = test_config.get(
        "expected_returned_case_count",
        config["expected_returned_case_count"],
    )
    assert len(case_payloads) == requested_count, (
        f"Request contained {len(case_payloads)} case(s); "
        f"expected {requested_count}."
    )
    assert len({str(case_id) for case_id in case_ids}) == requested_count, (
        "Request contains duplicate case IDs."
    )
    expected_message = test_config["expected_success_message"].format(
        case_count=expected_count
    )
    message_field = config["response_message_field"]
    assert nested_response.get(message_field) == expected_message, (
        "Re-assignment response message did not confirm the expected result: "
        f"{nested_response.get(message_field)!r}; expected "
        f"{expected_message!r}."
    )

    content_field = config["response_content_field"]
    returned_cases = body.get(content_field)
    assert isinstance(returned_cases, list), (
        f"Re-assignment response must contain a list in {content_field!r}."
    )
    assert len(returned_cases) == expected_count, (
        f"Re-assignment returned {len(returned_cases)} case(s); "
        f"expected {expected_count}."
    )
    assert all(
        isinstance(returned_case, (int, str)) and str(returned_case).strip()
        for returned_case in returned_cases
    ), "Re-assignment response contains an invalid assigned case identifier."
    assert len({str(case_id) for case_id in returned_cases}) == expected_count, (
        "Re-assignment response contains duplicate assigned case identifiers."
    )
    if test_config.get("verify_final_details"):
        verify_final_case_details(
            reassign_context,
            api_activity,
            cases[0],
            test_config,
            payload,
        )
    if test_config.get("save_reassignment_result"):
        write_result_artifact(result_path, {
            "test_case_id": test_case_id,
            **reassign_run_metadata,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "created_at_epoch": datetime.now(timezone.utc).timestamp(),
            "status": "success",
            "case_ids": case_ids,
            "case_numbers": [
                case.get(REASSIGN_CONFIG["case_number_lookup"]["case_number_field"])
                for case in cases
            ],
            "initial_case_states": {
                str(get_case_id(case)): case_diagnostics(case) for case in cases
            },
            "radiologist_id": payload["radiologist_list"],
            "assignment_details": {
                case_field: payload[payload_field]
                for payload_field, case_field in {
                    **config["verification"]["assignment_fields"],
                    **test_config.get("assignment_field_overrides", {}),
                }.items()
            },
            "http_status": response.status_code,
            "response_error": nested_response.get(error_field),
            "response_message": nested_response.get(message_field),
            "returned_case_ids": returned_cases,
        })


@pytest.mark.parametrize(
    "test_case_id,test_config",
    [
        configured_test_case(test_case_id)
        for test_case_id in REASSIGN_CONFIG["test_cases"]
        if REASSIGN_CONFIG["test_cases"][test_case_id]["scenario_type"]
        not in {"success", "verify_worklist"}
    ],
)
def test_invalid_reassignment_is_rejected(
    test_case_id,
    test_config,
    reassign_context,
    api_activity,
    record_property,
):
    """Reject invalid reassignment inputs without reporting assigned cases."""
    config = REASSIGN_CONFIG
    scenario = test_config["scenario_type"]
    record_reassign_report_details(record_property, test_case_id, test_config)
    selected_cases = []
    request_headers = None

    if scenario == "non_posted_case":
        selected_cases = select_posted_cases(
            reassign_context,
            api_activity,
            test_config["case_count"],
            case_numbers=test_config.get("case_numbers"),
            expected_status=config["non_posted_status_value"],
            test_case_id=test_case_id,
        )
    elif scenario not in {"missing_cases", "invalid_case_id"}:
        selected_cases = select_posted_cases(
            reassign_context,
            api_activity,
            test_config["case_count"],
            case_numbers=test_config.get("case_numbers"),
            test_case_id=test_case_id,
        )

    case_payloads = [
        build_case_payload(case, config) for case in selected_cases
    ]
    before_states = (
        snapshot_case_states(reassign_context, api_activity, selected_cases)
        if selected_cases
        else {}
    )
    payload = {
        **config["payload"],
        "cases": case_payloads,
        "img_center_id": config["assign_img_center_id"],
    }

    if scenario == "invalid_radiologist":
        payload["radiologist_list"] = test_config["radiologist_list"]
    elif scenario == "invalid_case_id":
        invalid_case_id = test_config.get(
            "invalid_case_id", config["invalid_case_id"]
        )
        payload["cases"] = [{"case_id": invalid_case_id}]
    elif scenario == "missing_radiologist":
        payload.pop("radiologist_list")
    elif scenario == "missing_cases":
        cases_value = test_config.get("cases_value")
        if cases_value is None:
            payload.pop("cases")
        else:
            payload["cases"] = cases_value
    elif scenario == "invalid_auth":
        auth_scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
        invalid_token = config["invalid_auth_token"]
        request_headers = {
            "Authorization": (
                f"{auth_scheme} {invalid_token}"
                if auth_scheme
                else invalid_token
            )
        }

    assign_path = config["assign_path"].format(
        assign_img_center_id=config["assign_img_center_id"]
    )
    url = api_url(reassign_context["analytics_base_url"], assign_path)
    try:
        response = reassign_context["session"].request(
            config["method"],
            url,
            json=payload,
            headers=request_headers,
            timeout=CONFIG["request_timeout_seconds"],
        )
    except requests.RequestException as exc:
        pytest.fail(
            f"C# negative reassignment POST request failed for {test_case_id}: "
            f"{type(exc).__name__}: {exc}"
        )
    try:
        body = response.json()
    except ValueError:
        body = None
    nested_response = (
        body.get(config["response_object_field"])
        if isinstance(body, dict)
        else None
    )
    api_activity(
        {
            "operation": f"Negative reassignment ({test_case_id})",
            "method": config["method"],
            "url": f"{urlsplit(url).netloc}{urlsplit(url).path}",
            "http_status": response.status_code,
            "inputs": {
                "scenario": scenario,
                "case_numbers": [
                    case.get(REASSIGN_CONFIG["case_number_lookup"]["case_number_field"])
                    for case in selected_cases
                ],
                "case_ids": [
                    get_case_id(case) for case in selected_cases
                ],
                "img_center_id": config["assign_img_center_id"],
                **(
                    {"radiologist_id": payload["radiologist_list"]}
                    if "radiologist_list" in payload
                    else {}
                ),
                "returned_case_ids": (
                    body.get(config["response_content_field"])
                    if isinstance(body, dict)
                    else None
                ),
            },
            "response_message": (
                nested_response.get(
                    config["response_message_field"], response.reason
                )
                if isinstance(nested_response, dict)
                else response.reason
            ),
            "response_body": response.text,
        }
    )

    expected_statuses = test_config.get(
        "expected_http_statuses",
        config["negative_expected_http_statuses"],
    )
    assert response.status_code in expected_statuses, (
        f"{test_case_id} returned HTTP {response.status_code}; expected one "
        f"of {expected_statuses}."
    )

    if "expected_response_error" in test_config:
        assert isinstance(nested_response, dict), (
            f"{test_case_id} response must contain a business response with the "
            "configured error code."
        )
        actual_error = nested_response.get(config["response_error_field"])
        assert actual_error == test_config["expected_response_error"], (
            f"{test_case_id} returned business error {actual_error!r}; expected "
            f"{test_config['expected_response_error']!r}."
        )
        expected_message = test_config.get("expected_response_message")
        actual_message = nested_response.get(config["response_message_field"])
        if expected_message is not None:
            assert actual_message == expected_message, (
                f"{test_case_id} returned business message {actual_message!r}; "
                f"expected {expected_message!r}."
            )
        else:
            assert isinstance(actual_message, str) and actual_message.strip(), (
                f"{test_case_id} must return a non-empty business error message; "
                "configure expected_response_message in config.py once confirmed "
                "against the assignment API contract."
            )

    if response.status_code < 400:
        assert isinstance(nested_response, dict), (
            "A successful HTTP response to invalid input must include a "
            "validation response object."
        )
        message = str(
            nested_response.get(config["response_message_field"], "")
        ).lower()
        if scenario == "non_posted_case":
            expected_processed_count = test_config.get(
                "expected_processed_count",
                config["non_posted_expected_processed_count"],
            )
            count_match = re.match(r"\s*(\d+)\s+case\(s\)", message)
            assert count_match is not None, (
                f"{test_case_id} response did not report the processed "
                f"case count: {message!r}"
            )
            assert int(count_match.group(1)) == expected_processed_count, (
                f"{test_case_id} processed {count_match.group(1)} case(s); "
                f"expected {expected_processed_count}."
            )
        else:
            assert nested_response.get(config["response_error_field"]) != (
                config["negative_success_error_value"]
            ), (
                f"{test_case_id} was not rejected by the assignment API: "
                f"{nested_response.get(config['response_message_field'])!r}"
            )
            assert config["negative_success_message"] not in message, (
                f"{test_case_id} response indicates a successful assignment."
            )

    if selected_cases:
        after_states = snapshot_case_states(
            reassign_context, api_activity, selected_cases, show_in_report=True
        )
        assert after_states == before_states, (
            f"{test_case_id} changed case status, assigned radiologists, or "
            f"assignment details after a failed request: before={before_states!r}; "
            f"after={after_states!r}."
        )


@pytest.mark.parametrize(
    "test_case_id,test_config",
    [
        configured_test_case(test_case_id)
        for test_case_id in REASSIGN_CONFIG["test_cases"]
        if REASSIGN_CONFIG["test_cases"][test_case_id]["scenario_type"]
        == "verify_worklist"
    ],
)
def test_reassigned_case_in_worklist(
    test_case_id, test_config, reassign_context, reassign_run_metadata,
    api_activity, record_property
):
    """Verify the previously reassigned case and radiologist in its worklist."""
    record_reassign_report_details(record_property, test_case_id, test_config)
    configured_numbers = test_config.get("case_numbers", [])
    if len(configured_numbers) < test_config["case_count"]:
        pytest.skip(
            f"Configure LIVE_CASE_INPUTS.reassign.{test_case_id}.case_numbers "
            f"with {test_config['case_count']} case number(s) for this "
            "worklist verification. Use the same case number(s) configured "
            f"for {test_config['source_test_case']}."
        )
    source_test_case = test_config["source_test_case"]
    source_config = REASSIGN_CONFIG["test_cases"][source_test_case]
    result_path = result_artifact_path(
        source_test_case, reassign_run_metadata
    )
    if not result_path.is_file():
        pytest.skip(
            f"{source_test_case} has not generated an artifact in this pytest run; "
            "run its successful reassignment scenario in the same invocation."
        )
    saved = json.loads(result_path.read_text(encoding="utf-8"))
    if saved.get("status") != "success":
        pytest.skip(
            f"{source_test_case} did not complete because its configured case "
            "was unavailable or ineligible; dependent worklist verification is skipped."
        )
    assert_fresh_result_artifact(saved, reassign_run_metadata, source_test_case)
    if [str(number) for number in configured_numbers[:test_config["case_count"]]] != [
        str(number) for number in saved.get("case_numbers", [])
    ]:
        pytest.fail(
            f"{test_case_id} case_numbers must match the cases used by "
            f"{source_test_case}; configured={configured_numbers!r}, "
            f"source={saved.get('case_numbers', [])!r}."
        )
    assert saved.get("test_case_id") == source_test_case, (
        "The saved reassignment result belongs to a different test case."
    )
    case_ids = saved.get("case_ids")
    assert isinstance(case_ids, list) and len(case_ids) == test_config["case_count"], (
        f"{source_test_case} must contain {test_config['case_count']} case ID(s)."
    )
    assert len({str(case_id) for case_id in case_ids if case_id is not None}) == len(case_ids), (
        "Saved reassignment case IDs must be present and unique."
    )
    assert saved.get("radiologist_id"), "The saved radiologist ID is missing."
    initial_states = saved.get("initial_case_states")
    assert isinstance(initial_states, dict) and all(
        str(case_id) in initial_states for case_id in case_ids
    ), "The result artifact is incomplete: initial case state snapshots are missing."
    assert isinstance(saved.get("assignment_details"), dict), (
        "The result artifact is incomplete: assignment details are missing."
    )
    assert saved.get("http_status") == source_config["expected_http_status"]
    assert saved.get("response_error") == source_config["expected_response_error"]
    assert saved.get("response_message") == source_config["expected_success_message"].format(
        case_count=source_config["expected_returned_case_count"]
    )
    returned_ids = saved.get("returned_case_ids")
    assert isinstance(returned_ids, list) and len(returned_ids) == test_config["case_count"], (
        f"{source_test_case} did not report the expected number of assigned cases."
    )
    polling = REASSIGN_CONFIG["verification_polling"]
    deadline = time.monotonic() + polling["timeout_seconds"]
    attempts = 0
    errors = ["Assignment did not appear before polling timeout expired."]
    destination = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        attempts += 1
        destination = get_verification_worklist_cases(
            reassign_context,
            api_activity,
            timeout_seconds=remaining,
            case_ids=case_ids,
            case_numbers=saved.get("case_numbers", []),
            worklist=test_config.get("worklist", "unassigned"),
        )
        errors = worklist_assignment_errors(
            destination, case_ids, test_config, saved
        )
        if not errors:
            break
        time.sleep(min(
            polling["interval_seconds"],
            max(0, deadline - time.monotonic()),
        ))
    api_activity.append_inputs({
        "source_test_case": source_test_case,
        "run_id": reassign_run_metadata["run_id"],
        "case_ids": case_ids,
        "expected_radiologist_id": saved["radiologist_id"],
        "assignment_http_status": saved["http_status"],
        "assignment_response_message": saved["response_message"],
        "diagnostic_phase": "final bounded-polling result",
        "poll_attempts": attempts,
        "poll_timeout_seconds": polling["timeout_seconds"],
        "case_details": {
            str(case_id): case_diagnostics(find_case_by_id(destination, case_id))
            for case_id in case_ids
        },
    })
    assert not errors, " ".join(errors)
    if test_config.get("worklist") == "unassigned":
        posted = get_verification_worklist_cases(
            reassign_context,
            api_activity,
            case_ids=case_ids,
            case_numbers=saved.get("case_numbers", []),
            worklist="posted",
        )
        still_posted = [
            case_id for case_id in case_ids
            if find_case_by_id(posted, case_id) is not None
        ]
        assert not still_posted, (
            "Reassigned case(s) still appear in the Posted worklist: "
            f"{still_posted!r}."
        )
    api_activity.append_response_message(
        "All reassigned cases have the expected status and radiologist "
        "in the configured worklist."
    )
