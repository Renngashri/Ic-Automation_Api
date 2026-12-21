"""Split Case API behavior tests.

Successful split tests mutate case data. Configure a separate, eligible case
for each positive scenario.
"""

import json
import re

import pytest

from input_data import (
    BEARER_TOKEN,
    CONFIG,
    MARKETPLACE_API_URL,
    WORKSPACE_API_URL,
)
from settings_loader import TIMEOUT


pytestmark = pytest.mark.usefixtures("capture_swagger_http")

SPLIT_CASES_URL = WORKSPACE_API_URL + "/split_cases/{case_id}"
CASE_LOOKUP_URL = WORKSPACE_API_URL + "/ost/case_details/{case_number}"
CASE_DETAIL_URL = WORKSPACE_API_URL + "/case/{case_id}"
CASE_PRIORS_URL = MARKETPLACE_API_URL + "/case/priors/{case_id}"
SPLIT_SCENARIOS = (
    "SPLIT_001",
    "SPLIT_002",
    "SPLIT_003",
    "SPLIT_005",
    "SPLIT_006",
    "SPLIT_010",
    "SPLIT_011",
)
SCENARIO_FLAGS = {
    "SPLIT_001": {
        "Scan": False,
        "Attachment": False,
        "Collaboration": False,
    },
    "SPLIT_002": {
        "Scan": True,
        "Attachment": False,
        "Collaboration": False,
    },
    "SPLIT_003": {
        "Scan": False,
        "Attachment": True,
        "Collaboration": False,
    },
    "SPLIT_005": {
        "Scan": True,
        "Attachment": True,
        "Collaboration": True,
    },
}
@pytest.fixture(scope="module")
def split_case_api(playwright):
    if not BEARER_TOKEN or not BEARER_TOKEN.strip():
        pytest.skip("Set BEARER_TOKEN in ic_modules/.env")
    token = BEARER_TOKEN.strip()
    if not token.lower().startswith("bearer "):
        token = "Bearer " + token
    context = playwright.request.new_context(
        extra_http_headers={
            "Accept": "application/json",
            "Authorization": token,
        },
        timeout=TIMEOUT,
    )
    try:
        yield context
    finally:
        context.dispose()


@pytest.fixture(scope="module")
def split_case_inputs():
    configured = CONFIG.get("SPLIT_CASE_API_TESTS")
    assert isinstance(configured, dict), (
        "Add SPLIT_CASE_API_TESTS to ic_config.json with a case_number for each scenario"
    )
    for scenario_id in SPLIT_SCENARIOS:
        scenario = configured.get(scenario_id)
        assert isinstance(scenario, dict), (
            f"SPLIT_CASE_API_TESTS.{scenario_id} must be an object"
        )
        case_number = str(scenario.get("case_number", "")).strip()
        if case_number:
            assert case_number.isdecimal() and int(case_number) > 0, (
                f"SPLIT_CASE_API_TESTS.{scenario_id}.case_number must be a positive numeric ID"
            )
    return configured


def walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def normalized_fields(record):
    return {
        "".join(character for character in str(key).lower() if character.isalnum()): value
        for key, value in record.items()
    }


def positive_id(value):
    text = str(value or "").strip()
    return str(int(text)) if text.isdecimal() and int(text) > 0 else None


def configured_case_number(inputs, scenario_id):
    case_number = str(inputs[scenario_id].get("case_number", "")).strip()
    if not case_number:
        pytest.skip(
            f"Set SPLIT_CASE_API_TESTS.{scenario_id}.case_number in ic_config.json"
        )
    return case_number


def resolve_case_id(api, case_number):
    response = api.get(
        CASE_LOOKUP_URL.format(case_number=case_number),
        max_redirects=0,
    )
    assert response.status == 200, (
        f"GET case lookup for {case_number} returned HTTP {response.status}: "
        f"{response.text()}"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(
            f"GET case lookup for {case_number} returned invalid JSON: {response.text()}"
        )
    assert isinstance(body, (dict, list)), (
        f"GET case lookup for {case_number} returned an invalid response"
    )

    case_ids = set()
    for record in walk_dicts(body):
        fields = normalized_fields(record)
        returned_number = fields.get("casenumber", fields.get("caseno"))
        if str(returned_number or "").strip() == case_number:
            case_id = positive_id(fields.get("caseid"))
            if case_id:
                case_ids.add(case_id)
    assert len(case_ids) == 1, (
        f"GET case lookup for {case_number} must resolve to one case ID; "
        f"found {sorted(case_ids)}"
    )
    return next(iter(case_ids))


def prior_study_ids(api, case_id):
    response = api.get(CASE_PRIORS_URL.format(case_id=case_id), max_redirects=0)
    assert response.status == 200, (
        f"GET case priors for {case_id} returned HTTP {response.status}: "
        f"{response.text()}"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(
            f"GET case priors for {case_id} returned invalid JSON: {response.text()}"
        )
    assert isinstance(body, (dict, list)), (
        f"GET case priors for {case_id} returned an invalid response"
    )

    prior_rows = []
    for record in walk_dicts(body):
        priors = normalized_fields(record).get("priors")
        if isinstance(priors, list):
            prior_rows.extend(priors)

    study_ids = set()
    for record in walk_dicts(prior_rows):
        study_id = positive_id(normalized_fields(record).get("studyid"))
        if study_id:
            study_ids.add(study_id)
    return study_ids


def eligible_prior_studies(api, case_id, minimum):
    study_ids = sorted(prior_study_ids(api, case_id), key=int)
    if len(study_ids) < minimum:
        pytest.skip(
            f"Case {case_id} has {len(study_ids)} prior studies; "
            f"this scenario requires at least {minimum}"
        )
    return study_ids[:minimum]


def split_payload(study_ids, scenario_id="SPLIT_001"):
    return {
        "SplitCaseInfo": [
            {"StudyId": study_id, **SCENARIO_FLAGS[scenario_id]}
            for study_id in study_ids
        ]
    }


def post_split(api, case_id, payload):
    return api.post(
        SPLIT_CASES_URL.format(case_id=case_id),
        data=json.dumps(payload),
        headers={"Content-Type": "application/json"},
        max_redirects=0,
    )


def response_json(response, label):
    try:
        body = response.json()
    except ValueError:
        pytest.fail(f"{label} returned invalid JSON: {response.text()}")
    assert isinstance(body, dict), f"{label} returned a non-object JSON response"
    return body


def assert_split_succeeded(response, label):
    assert response.status in (200, 201), (
        f"{label} returned HTTP {response.status}: {response.text()}"
    )
    body = response_json(response, label)
    envelope = body.get("response")
    assert isinstance(envelope, dict) and type(envelope.get("error")) is int, (
        f"{label} response is missing integer response.error: {body!r}"
    )
    assert envelope["error"] == 0, f"{label} split was rejected: {body!r}"
    return body


def split_destination_ids(body, source_case_id):
    destinations = set()
    for record in walk_dicts(body.get("content", [])):
        case_id = positive_id(normalized_fields(record).get("caseid"))
        if case_id and case_id != source_case_id:
            destinations.add(case_id)
    return destinations


def detail_study_ids(api, case_id):
    response = api.get(
        CASE_DETAIL_URL.format(case_id=case_id),
        max_redirects=0,
    )
    assert response.status == 200, (
        f"GET case detail for {case_id} returned HTTP {response.status}: "
        f"{response.text()}"
    )
    try:
        body = response.json()
    except ValueError:
        pytest.fail(
            f"GET case detail for {case_id} returned invalid JSON: {response.text()}"
        )
    return {
        study_id
        for record in walk_dicts(body)
        if (study_id := positive_id(normalized_fields(record).get("studyid")))
    }


@pytest.mark.parametrize(
    "scenario_id",
    ("SPLIT_001", "SPLIT_002", "SPLIT_003", "SPLIT_005"),
)
def test_split_case_api(
    scenario_id, split_case_api, split_case_inputs, record_property,
):
    case_number = configured_case_number(split_case_inputs, scenario_id)
    case_id = resolve_case_id(split_case_api, case_number)
    study_ids = eligible_prior_studies(split_case_api, case_id, 1)
    payload = split_payload(study_ids, scenario_id)
    body = assert_split_succeeded(
        post_split(split_case_api, case_id, payload), scenario_id
    )
    record_property("case_number", case_number)
    record_property("case_id", case_id)
    record_property("split_study_ids", json.dumps(study_ids))
    record_property("response", json.dumps(body, sort_keys=True))


def test_split_multiple_studies(
    split_case_api, split_case_inputs, record_property,
):
    case_number = configured_case_number(split_case_inputs, "SPLIT_006")
    case_id = resolve_case_id(split_case_api, case_number)
    study_ids = eligible_prior_studies(split_case_api, case_id, 2)
    payload = split_payload(study_ids)
    body = assert_split_succeeded(
        post_split(split_case_api, case_id, payload), "SPLIT_006"
    )
    record_property("case_number", case_number)
    record_property("case_id", case_id)
    record_property("split_study_ids", json.dumps(study_ids))
    record_property("response", json.dumps(body, sort_keys=True))


def test_split_without_authentication(
    playwright, split_case_api, split_case_inputs, record_property,
):
    case_number = configured_case_number(split_case_inputs, "SPLIT_010")
    case_id = resolve_case_id(split_case_api, case_number)
    anonymous_api = playwright.request.new_context(
        extra_http_headers={"Accept": "application/json"},
        timeout=TIMEOUT,
    )
    try:
        response = post_split(
            anonymous_api,
            case_id,
            split_payload(["1"], "SPLIT_001"),
        )
        response_status = response.status
        response_text = response.text()
    finally:
        anonymous_api.dispose()

    if response_status not in (401, 403):
        try:
            body = json.loads(response_text)
        except ValueError:
            pytest.fail(
                f"SPLIT_010 returned invalid JSON: {response_text}"
            )
        envelope = body.get("response")
        message = str(
            envelope.get("message", "") if isinstance(envelope, dict) else ""
        )
        assert re.search(
            r"unauthori[sz]ed|authentication|token|forbidden",
            message,
            re.IGNORECASE,
        ), (
            f"SPLIT_010 was not denied without authentication: "
            f"HTTP {response_status}, {body!r}"
        )
    record_property("case_number", case_number)
    record_property("response_status", response_status)
    record_property("response", response_text)


def test_split_preserves_original_and_creates_new_case(
    split_case_api, split_case_inputs, record_property,
):
    case_number = configured_case_number(split_case_inputs, "SPLIT_011")
    case_id = resolve_case_id(split_case_api, case_number)
    study_ids = eligible_prior_studies(split_case_api, case_id, 1)
    body = assert_split_succeeded(
        post_split(
            split_case_api,
            case_id,
            split_payload(study_ids, "SPLIT_001"),
        ),
        "SPLIT_011",
    )
    destination_ids = split_destination_ids(body, case_id)
    assert destination_ids, (
        f"SPLIT_011 response did not contain a new case ID: {body!r}"
    )

    original_studies = prior_study_ids(split_case_api, case_id)
    assert not set(study_ids).intersection(original_studies), (
        f"SPLIT_011 selected studies remain on original case {case_id}: "
        f"{sorted(set(study_ids).intersection(original_studies))}"
    )
    destination_studies = set()
    for destination_id in destination_ids:
        destination_studies.update(detail_study_ids(split_case_api, destination_id))
    assert set(study_ids).issubset(destination_studies), (
        f"SPLIT_011 selected studies {study_ids} were not found in new cases "
        f"{sorted(destination_ids)}; found studies={sorted(destination_studies)}"
    )

    record_property("case_number", case_number)
    record_property("original_case_id", case_id)
    record_property("destination_case_ids", json.dumps(sorted(destination_ids)))
    record_property("split_study_ids", json.dumps(study_ids))
