"""Move-to-RTA API and worklist comparison tests."""

import pytest

from ic_modules_api_support import (
    CASE_COUNTS,
    assert_cases_absent,
    assert_expected_response,
    assert_update_timestamps,
    case_rows,
    compare_rta,
    get_setting,
    json,
    json_path,
    migration_business_result,
    migration_message_meanings,
    response_structure,
    rta_config,
    rta_contexts,
    rta_data,
    rta_db_reader,
    rta_evidence,
    rta_timestamp_reader,
)

pytestmark = pytest.mark.usefixtures("capture_swagger_http")


def test_RTA_001_single_unassigned_case(rta_data, rta_contexts, record_property, rta_evidence):
    compare_rta("RTA_001", rta_data, rta_contexts, record_property, evidence=rta_evidence)

def test_RTA_002_multiple_unassigned_cases(rta_data, rta_contexts, record_property, rta_evidence):
    compare_rta("RTA_002", rta_data, rta_contexts, record_property, evidence=rta_evidence)

def test_RTA_003_valid_ic_case(rta_data, rta_contexts, record_property, rta_evidence):
    compare_rta("RTA_003", rta_data, rta_contexts, record_property, evidence=rta_evidence)

def test_RTA_004_same_imaging_center_counts(rta_data, rta_contexts, record_property, rta_evidence):
    compare_rta("RTA_004", rta_data, rta_contexts, record_property, evidence=rta_evidence)

def test_RTA_005_verify_database_status(rta_db_reader, rta_data, rta_contexts, record_property, rta_evidence):
    for name in ("RTA_DB_UNASSIGNED_STATUS", "RTA_DB_READY_STATUS"):
        assert get_setting(name), f"Configure {name} using actual DB status values"
    compare_rta("RTA_005", rta_data, rta_contexts, record_property, db_reader=rta_db_reader, evidence=rta_evidence)

def test_RTA_006_cases_disappear_from_unassigned(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    results = compare_rta("RTA_006", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    rows = case_rows(rta_config, rta_contexts)
    for backend, result in results.items():
        assert_cases_absent(rows, result["requested_ids"], rta_config["case_source"])
        rta_evidence("RTA_006", backend, "removed", result["requested_ids"], rta_data["RTA_006"]["case_numbers"])
    record_property("expected_result", "Both backends' moved cases disappear from Unassigned API and UI worklists")

def test_RTA_007_cases_appear_in_rta_worklist(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    # The mandatory after checkpoint asserts each exact ID / Case # in the RTA UI.
    results = compare_rta("RTA_007", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    source = rta_config["ready_case_source"]
    rows = {int(json_path(row, source["id_field"])): row for row in case_rows(rta_config, rta_contexts, source)}
    statuses = {}
    for backend, result in results.items():
        ids = result["requested_ids"]
        assert set(ids).issubset(rows), f"{backend}: moved cases missing from RTA worklist API"
        for cid in ids:
            assert_expected_response(str(json_path(rows[cid], source["center_field"])), str(rta_config["img_center_id"]), label=lambda: (f"{backend}: RTA worklist has wrong IC"))
        statuses[backend] = [json_path(rows[cid], source["status_field"]) for cid in ids]
        assert all(status == rta_config["timestamp_contract"]["ready_status"] for status in statuses[backend]), f"{backend}: RTA worklist status differs"
    assert_expected_response(statuses["php"], statuses["csharp"], label=lambda: ("PHP/C# worklist statuses differ"))
    record_property("expected_result", "Every PHP/C# requested case appears with readytoassign status in RTA API and UI worklists")

def test_RTA_008_successful_response_structure(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    results = compare_rta("RTA_008", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    assert_expected_response(response_structure(results["php"]["body"]), response_structure(results["csharp"]["body"]), label=lambda: ("PHP and C# response fields/types differ"))
    assert results["php"]["status"] == results["csharp"]["status"] == 200
    contract = rta_config["migration_contract"]
    assert_expected_response(migration_message_meanings(results["php"]["body"], contract), migration_message_meanings(results["csharp"]["body"], contract), label=lambda: ("PHP and C# success message meanings differ"))
    record_property("expected_result", "Equivalent HTTP status, success message meanings, response fields and types")

def test_RTA_009_bulk_eligible_ic_cases(rta_data, rta_contexts, record_property, rta_evidence):
    results = compare_rta("RTA_009", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    outcomes = {backend: migration_business_result(result["body"], result["requested_ids"])
                for backend, result in results.items()}
    assert_expected_response(outcomes["php"], outcomes["csharp"], label=lambda: ("Bulk success counts/statuses differ"))
    assert_expected_response(outcomes["php"]["successful_cases"], CASE_COUNTS["RTA_009"])
    record_property("expected_result", "All three eligible IC cases per backend succeed with equivalent counts/statuses")

def test_RTA_010_case_status_update_timestamp(rta_data, rta_contexts, rta_config, record_property, rta_evidence, rta_timestamp_reader):
    results = compare_rta("RTA_010", rta_data, rta_contexts, record_property,
                          evidence=rta_evidence, timestamp_reader=rta_timestamp_reader)
    contract = rta_config["timestamp_contract"]
    offsets = {backend: assert_update_timestamps(result, contract) for backend, result in results.items()}
    for php, csharp in zip(offsets["php"], offsets["csharp"]):
        assert abs(php - csharp) <= contract["backend_timing_tolerance_seconds"], "PHP/C# timestamp timing behavior differs beyond tolerance"
    for backend, result in results.items():
        record_property(f"{backend}_status_update_timestamps", json.dumps(result["timestamp_after"]))
    record_property("expected_result", "New persisted RTA timestamps fall within each execution window; compare relative timing, allowing execution-time differences")

def test_RTA_011_http_status_code_comparison(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    results = compare_rta("RTA_011", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    record_property("expected_result", "PHP and C# statuses match the approved API contract")
    expected = rta_config["migration_contract"]["status_codes"]
    for backend, result in results.items():
        assert_expected_response(result["status"], expected[backend], label=lambda: (f"{backend}: HTTP status differs from the approved contract"))
    print("PASS: RTA_011 | Both HTTP statuses match the approved contract")

def test_RTA_012_response_body_comparison(rta_data, rta_contexts, record_property, rta_evidence):
    results = compare_rta("RTA_012", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    normalized = {backend: migration_business_result(result["body"], result["requested_ids"])
                  for backend, result in results.items()}
    assert_expected_response(normalized["php"], normalized["csharp"], label=lambda: ("PHP and C# business results differ"))
    record_property("expected_result", "Equivalent business results for distinct valid cases")
    print(f"PASS: RTA_012 | Equivalent business results: {normalized['php']}")

def test_RTA_013_success_message_comparison(rta_data, rta_contexts, rta_config, record_property, rta_evidence):
    results = compare_rta("RTA_013", rta_data, rta_contexts, record_property, evidence=rta_evidence)
    meanings = {backend: migration_message_meanings(result["body"], rta_config["migration_contract"])
                for backend, result in results.items()}
    assert_expected_response(meanings["php"], meanings["csharp"], label=lambda: ("Success messages have different business meanings"))
    record_property("expected_result", "Equivalent success message meanings; wording may differ")
    print("PASS: RTA_013 | Success messages have equivalent meaning")
