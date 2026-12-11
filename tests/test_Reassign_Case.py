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
    CONFIG = json.load(config_file)["CONFIG"]


PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")

REASSIGN_CONFIG = CONFIG["reassign_case"]
_LIVE_REASSIGN = json.load(open(str(PROJECT_ROOT / "config.json"), encoding="utf-8"))["LIVE_CASE_INPUTS"].get("reassign") or {}
for _scenario, _ids in _LIVE_REASSIGN.items():
    if _scenario in REASSIGN_CONFIG["test_cases"]:
        REASSIGN_CONFIG["test_cases"][_scenario]["dedicated_case_ids"] = list(_ids)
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
    base_url = os.getenv("UAT_BASE_URL")
    api_token = os.getenv("UAT_API_TOKEN")
    assert base_url, "UAT_BASE_URL must be set in the environment."
    assert api_token, "UAT_API_TOKEN must be set in the environment."

    session = requests.Session()
    auth_scheme = os.getenv("UAT_AUTH_SCHEME", "Bearer").strip()
    session.headers["Authorization"] = (
        f"{auth_scheme} {api_token}" if auth_scheme else api_token
    )
    return {
        "session": session,
        "base_url": base_url,
        "analytics_base_url": os.getenv(
            "ANALYTICS_UAT_BASE_URL",
            REASSIGN_CONFIG["analytics_base_url"],
        ),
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


def snapshot_case_states(context, api_activity, cases, worklists=None):
    case_ids = [get_case_id(case) for case in cases]
    fields = REASSIGN_CONFIG["negative_state_fields"]
    state = {str(case_id): {} for case_id in case_ids}
    for worklist in worklists or REASSIGN_CONFIG["state_snapshot_worklists"]:
        records = get_worklist_cases(context, api_activity, worklist)
        for case_id in case_ids:
            record = find_case_by_id(records, case_id)
            state[str(case_id)][worklist] = (
                None
                if record is None
                else {
                    field: normalize_state_value(record.get(field))
                    for field in fields
                }
            )
    return state


def record_worklist_diagnostics(context, api_activity, case_ids, phase):
    for worklist in REASSIGN_CONFIG["diagnostic_worklists"]:
        cases = get_worklist_cases(context, api_activity, worklist)
        api_activity.append_inputs({
            "diagnostic_phase": phase,
            "case_details": {
                str(case_id): case_diagnostics(find_case_by_id(cases, case_id))
                for case_id in case_ids
            },
        })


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


def select_worklist_cases(
    context,
    api_activity,
    case_count,
    worklist="posted",
    status_value=None,
    allowed_case_ids=None,
):
    config = REASSIGN_CONFIG
    if allowed_case_ids is None:
        pytest.skip(
            f"Configure dedicated_case_ids for explicit {worklist} cases; "
            "random case selection is disabled."
        )
    cases = get_worklist_cases(context, api_activity, worklist)
    if status_value is None:
        status_value = config["case_status_value"]

    candidates = [
        case
        for case in cases
        if isinstance(case, dict)
        and case.get(config["case_status_field"]) == status_value
        and get_case_id(case) is not None
        and (
            allowed_case_ids is None
            or str(get_case_id(case)) in {str(case_id) for case_id in allowed_case_ids}
        )
    ]
    unique_candidates = {}
    for candidate in candidates:
        unique_candidates.setdefault(str(get_case_id(candidate)), candidate)
    candidates = list(unique_candidates.values())
    assert len(candidates) >= case_count, (
        f"Found {len(candidates)} unique {worklist} case(s) with valid IDs; "
        f"{case_count} required."
    )
    if allowed_case_ids is not None:
        required_ids = {str(case_id) for case_id in allowed_case_ids}
        available_ids = {str(get_case_id(case)) for case in candidates}
        assert required_ids <= available_ids, (
            "Configured dedicated reassignment case IDs are not all present in "
            f"the {worklist} worklist with {config['case_status_field']}="
            f"{status_value!r}: {sorted(required_ids - available_ids)}."
        )
        return [
            next(case for case in candidates if str(get_case_id(case)) == case_id)
            for case_id in sorted(required_ids)[:case_count]
        ]
    pytest.skip(
        f"No explicit case IDs were configured for {case_count} {worklist} cases."
    )


def get_worklist_cases(context, api_activity, worklist, timeout_seconds=None):
    config = REASSIGN_CONFIG
    if worklist == config["verification"]["worklist"]:
        return get_verification_worklist_cases(
            context,
            api_activity,
            timeout_seconds=timeout_seconds,
        )

    path = config["non_posted_worklist_path"].format(
        worklist=worklist,
        worklist_img_center_id=config["worklist_img_center_id"],
    )
    url = api_url(context["base_url"], path)
    response = context["session"].request(
        config["worklist_method"],
        url,
        timeout=(
            min(CONFIG["request_timeout_seconds"], timeout_seconds)
            if timeout_seconds is not None
            else CONFIG["request_timeout_seconds"]
        ),
    )
    assert response.ok, (
        f"{worklist} worklist returned HTTP {response.status_code}."
    )
    body = response.json()
    cases = (
        body.get(config["response_list_field"])
        if isinstance(body, dict)
        else None
    )
    assert isinstance(cases, list), (
        f"{worklist} worklist response must contain a list in "
        f"{config['response_list_field']!r}."
    )
    return cases


def get_verification_worklist_cases(
    context, api_activity, timeout_seconds=None
):
    config = REASSIGN_CONFIG
    url = config["verification_worklist_url"]
    response = context["session"].request(
        config["verification_worklist_method"],
        url,
        timeout=(
            min(CONFIG["request_timeout_seconds"], timeout_seconds)
            if timeout_seconds is not None
            else CONFIG["request_timeout_seconds"]
        ),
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
            },
            "response_message": (
                nested_response.get(
                    config["response_message_field"], response.reason
                )
                if isinstance(nested_response, dict)
                else response.reason
            ),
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


def select_posted_cases(context, api_activity, case_count, allowed_case_ids=None):
    return select_worklist_cases(
        context,
        api_activity,
        case_count,
        worklist="posted",
        allowed_case_ids=allowed_case_ids,
    )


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
    dedicated_case_ids = test_config.get("dedicated_case_ids", [])
    use_dedicated_ids = len(set(map(str, dedicated_case_ids))) >= requested_count
    if not use_dedicated_ids and not config.get(
        "random_case_selection_when_unconfigured", False
    ):
        pytest.skip(
            f"Configure {requested_count} dedicated_case_ids for {test_case_id}, "
            "or enable random_case_selection_when_unconfigured in config.py."
        )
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
        record_property(
            "Scenario", f"{test_case_id} - {test_config['scenario']}"
        )
    cases = select_posted_cases(
        reassign_context,
        api_activity,
        requested_count,
        allowed_case_ids=dedicated_case_ids if use_dedicated_ids else None,
    )
    case_ids = [get_case_id(case) for case in cases]
    assignment_inputs = {
        "selected_case_ids": case_ids,
        "target_radiologist_id": config["payload"]["radiologist_list"],
        "before_reassignment": {
            str(get_case_id(case)): case_diagnostics(case) for case in cases
        },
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
    response = reassign_context["session"].request(
        config["method"],
        url,
        json=payload,
        timeout=CONFIG["request_timeout_seconds"],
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
                **assignment_inputs,
                "case_ids": case_ids,
                "img_center_id": config["assign_img_center_id"],
            },
            "response_message": (
                nested_response.get("message", response.reason)
                if isinstance(nested_response, dict)
                else response.reason
            ),
        }
    )

    if test_config.get("record_worklist_diagnostics"):
        record_worklist_diagnostics(
            reassign_context, api_activity, case_ids, "immediately after reassignment"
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
    record_property(
        "Scenario", f"{test_case_id} - {test_config['scenario']}"
    )
    selected_cases = []
    request_headers = None

    if scenario == "non_posted_case":
        selected_cases = select_worklist_cases(
            reassign_context,
            api_activity,
            test_config["case_count"],
            worklist=config["non_posted_worklist"],
            status_value=config["non_posted_status_value"],
        )
    elif scenario not in {"missing_cases"}:
        selected_cases = select_posted_cases(
            reassign_context, api_activity, test_config["case_count"]
        )

    case_payloads = [
        build_case_payload(case, config) for case in selected_cases
    ]
    before_states = (
        snapshot_case_states(reassign_context, api_activity, selected_cases)
        if selected_cases
        else {}
    )
    omitted_read_count = test_config.get(
        "omit_initial_worklist_reads_from_report", 0
    )
    if omitted_read_count:
        initial_calls = api_activity.calls[:omitted_read_count]
        assert len(initial_calls) == omitted_read_count and all(
            call.get("operation")
            == "Retrieve reassignment verification worklist"
            for call in initial_calls
        ), (
            f"{test_case_id} expected {omitted_read_count} initial verification "
            "worklist reads to omit from its report."
        )
        for call in initial_calls:
            call["omit_from_report"] = True

    payload = {
        **config["payload"],
        "cases": case_payloads,
        "img_center_id": config["assign_img_center_id"],
    }

    if scenario == "invalid_radiologist":
        payload["radiologist_list"] = test_config["radiologist_list"]
    elif scenario == "invalid_case_id":
        payload["cases"][0]["case_id"] = test_config.get(
            "invalid_case_id", config["invalid_case_id"]
        )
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
    response = reassign_context["session"].request(
        config["method"],
        url,
        json=payload,
        headers=request_headers,
        timeout=CONFIG["request_timeout_seconds"],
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
            reassign_context, api_activity, selected_cases
        )
        api_activity.append_inputs({
            "negative_state_before": before_states,
            "negative_state_after": after_states,
        })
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
    record_property("Scenario", f"{test_case_id} - {test_config['scenario']}")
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
    assert_fresh_result_artifact(saved, reassign_run_metadata, source_test_case)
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
    api_activity.append_response_message(
        "All reassigned cases have the expected status and radiologist "
        "in the configured worklist."
    )
