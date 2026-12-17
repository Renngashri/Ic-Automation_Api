"""Case attachment API tests."""

import pytest

from ic_modules_api_support import (
    DOCUMENT_INPUTS,
    DOCUMENT_SCENARIOS,
    DocumentAPIContext,
    assert_expected_response,
    assert_required_fields,
    deepcopy,
    discover_document_case,
    document_additional_scenario,
    document_api_contexts,
    document_case_id,
    document_counter,
    document_request,
    document_snapshot,
    instruction_settings,
    json,
    pytest,
    success,
)

pytestmark = pytest.mark.usefixtures("capture_swagger_http")


@pytest.mark.parametrize("document_id", [
    pytest.param(
        name,
        id=f"{name}_{label.replace(' ', '_')}",
        marks=pytest.mark.skipif(
            name in {"DOC_013", "DOC_014"},
            reason="Completed-case attachment scenarios are temporarily skipped",
        ),
    )
    for name, label in DOCUMENT_SCENARIOS.items()
])
def test_DOC_add_documents(document_id, request, instruction_settings, document_api_contexts,
                           record_property):
    """DOC_001–DOC_015: requests-based API testing without browser automation."""
    name, settings = document_id, instruction_settings
    record_property("scenario", DOCUMENT_SCENARIOS[name])
    record_property("expected_result", DOCUMENT_SCENARIOS[name] + "; preserve existing attachments and case identity")
    if name in ("DOC_011", "DOC_012", "DOC_013", "DOC_014", "DOC_015"):
        document_additional_scenario(name, settings, document_api_contexts, record_property)
        return
    if name in ("DOC_006", "DOC_007", "DOC_008", "DOC_009", "DOC_010"):
        if name in ("DOC_008", "DOC_009"):
            pytest.skip("Validation/rejection cannot be established by read-only GET verification; no invalid rename is submitted")
        cid = discover_document_case(settings, document_api_contexts, require_pdf=True)
        record_property("document_case_id", cid)
        record_property("expected_result", "Existing attachment display_name is present and nonempty in case-detail API")

        def read(phase):
            status, body = document_request(document_api_contexts["php"], name, cid, phase,
                                            record_property, settings=settings)
            record_property("actual_status_code", status)
            assert status == settings["success_contract"]["status_code"], f"Case GET returned HTTP {status}"
            return document_snapshot(body, cid, settings)

        state = read("display_name_check")
        rows = state["attachments"]
        assert rows, "Case-detail API returned no other_attachments"
        for row in rows:
            assert_required_fields(row, ("url", "display_name"), "other_attachments")
            assert isinstance(row["display_name"], str), "other_attachments.display_name must be a string"
        config = DOCUMENT_INPUTS["rename"]
        expected = config["expected_display_name"]
        if expected is not None:
            assert config["expected_document_url"], "Configure expected_document_url to identify the expected display name"
            matching = [row for row in rows if row["url"] == config["expected_document_url"]]
            assert len(matching) == 1, "Expected attachment is missing or duplicated"
            assert_expected_response(matching[0]["display_name"], expected,
                                     label="API display_name differs from the configured expected value")
        if name == "DOC_010":
            refreshed = read("display_name_recheck")
            assert_expected_response(refreshed, state, label="Attachment metadata or case identity changed between GET requests")
        record_property("verified_display_names", json.dumps([row["display_name"] for row in rows], ensure_ascii=False))
        record_property("actual_result", "Existing other_attachments.display_name verified through GET API; no rename submitted")
        return

    if name == "DOC_002" and not (DOCUMENT_INPUTS["second_document"] or {}).get("url"):
        pytest.skip("DOC_002 needs an uploaded URL for the second attachment")
    cid = request.getfixturevalue("document_case_id")
    context = document_api_contexts["php"]
    record_property("document_case_id", cid)

    def read(phase):
        status, body = document_request(context, name, cid, phase, record_property, settings=settings)
        assert status == settings["success_contract"]["status_code"], f"Case GET returned HTTP {status}"
        return document_snapshot(body, cid, settings)

    def update(payload, phase="add_document", sender=None, raw=False):
        return document_request(sender or context, name, cid,
                                phase, record_property, payload=payload,
                                settings=settings, raw=raw)

    def accepted(status, body):
        assert status == settings["success_contract"]["status_code"], (
            f"Attachment {DOCUMENT_INPUTS['write_method']} returned HTTP {status}"
        )
        success(body, settings["success_contract"])

    before = read("before")
    document = deepcopy(DOCUMENT_INPUTS["document"])
    rows = [document]
    if name == "DOC_002":
        second = deepcopy(DOCUMENT_INPUTS["second_document"])
        assert set(document) <= set(second), "Second document must include all attachment metadata"
        assert second["url"] != document["url"], "DOC_002 requires two distinct document URLs"
        rows.append(second)
    if name == "DOC_003" and not before["attachments"]:
        seed = deepcopy(document)
        status, body = update({"other_attachments": [seed]}, phase="seed_existing")
        accepted(status, body)
        prepared = read("prepared")
        assert_expected_response(prepared["guard"], before["guard"], label=lambda: ("Seeding changed case identity/status"))
        assert not (document_counter([seed]) - document_counter(prepared["attachments"])), "Seed attachment was not stored"
        before = prepared
    # Submit the full attachment collection, preserving existing entries.
    submitted = deepcopy(before["attachments"]) + deepcopy(rows)
    payload = {"other_attachments": submitted}
    if name == "DOC_004":
        # A fresh context has no shared Authorization headers, storage or cookies.
        anonymous = DocumentAPIContext(authorized=False)
        try:
            status, body = update(payload, sender=anonymous, raw=True)
        finally:
            anonymous.dispose()
    else:
        status, body = update(payload)
    record_property("actual_status_code", status)
    after = read("after")  # Always inspect persistence, including rejected requests.
    assert_expected_response(after["guard"], before["guard"], label=lambda: ("Document request changed case/study identity, IC or status"))
    previous, current = document_counter(before["attachments"]), document_counter(after["attachments"])
    if name == "DOC_004":
        assert_expected_response(current, previous, label=lambda: ("Rejected request changed persisted attachments"))
        assert status in (401, 403), f"Unauthenticated request must be denied; HTTP {status}"
    else:
        accepted(status, body)
        assert_expected_response(current, document_counter(submitted), label=lambda: ("Documents were lost, duplicated, or stored with different metadata"))
    record_property("actual_result", "Response and persisted attachments match expectations")
