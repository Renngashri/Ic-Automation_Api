"""Case instruction API and persistence tests."""

import pytest

from ic_modules_api_support import (
    INSTRUCTION_ADDITIONAL_SCENARIOS,
    INSTRUCTION_EXTRA_INPUTS,
    additional_instruction_pair,
    additional_instruction_request,
    additional_instruction_snapshot,
    assert_additional_instruction_rejection,
    assert_expected_response,
    assert_instruction_state,
    assert_optional_instruction_state,
    assert_unrelated_instruction_fields,
    concurrent_addition_state,
    concurrent_instruction_updates,
    datetime,
    deepcopy,
    escape,
    html_extras,
    instruction_cases,
    instruction_evidence,
    instruction_payload,
    instruction_records,
    instruction_response_outcome,
    instruction_response_schema,
    instruction_settings,
    json,
    load_case_instruction_config,
    optional_instruction_outcome,
    pytest,
    record_instruction_data,
    redact_sensitive_text,
    rta_contexts,
    run_instruction_case,
    snapshot,
    timezone,
)

pytestmark = pytest.mark.usefixtures("capture_swagger_http")


@pytest.mark.parametrize("instruction_id", [
    pytest.param(name, id=f"{name}_{scenario['label']}")
    for name, scenario in load_case_instruction_config()["scenarios"].items()
])
def test_INS_case(instruction_id, instruction_settings, instruction_cases, rta_contexts, record_property, extras, instruction_evidence):
    """Compare instruction PUTs and persisted state on independent Unassigned cases."""
    if instruction_id not in instruction_cases:
        pytest.skip(f"{instruction_id} requires two distinct eligible Unassigned cases")
    pair = instruction_cases[instruction_id]
    assert pair["php"] != pair["csharp"], "PHP/C# instruction cases must be independent"
    record_property("instruction_case_ids", json.dumps(pair))
    run_instruction_case(instruction_id, pair, instruction_settings, rta_contexts, record_property, extras, instruction_evidence)

@pytest.mark.parametrize("instruction_id", [
    pytest.param(name, id=f"{name}_{label}")
    for name, label in INSTRUCTION_ADDITIONAL_SCENARIOS.items()
])
def test_INS_additional_case(instruction_id, request, instruction_settings, rta_contexts,
                             record_property, extras, instruction_evidence):
    """INS_011–023: validation, workflow protection, preservation and concurrency."""
    name, settings = instruction_id, instruction_settings
    pair = additional_instruction_pair(name, request)
    record_property("instruction_case_ids", json.dumps(pair))
    record_property("expected_result", INSTRUCTION_ADDITIONAL_SCENARIOS[name])
    optional_input = name in {"INS_011", "INS_012", "INS_021", "INS_023"}
    invalid = name in {"INS_013", "INS_014", "INS_015", "INS_016"}
    expected_status = ("Equivalent acceptance or rejection with consistent saved data" if optional_input
                       else "Equivalent documented rejection" if invalid else "Equivalent success")
    record_property("expected_status", expected_status)

    def send(backend, phase, rows=None):
        return additional_instruction_request(name, backend, pair[backend], settings, rta_contexts,
                                              record_property, extras, phase, rows)

    def read(backend, phase):
        status, body = send(backend, phase)
        try:
            instruction_response_outcome(status, body, settings)
            snapshot = additional_instruction_snapshot(body, pair[backend], settings, name)
        except AssertionError as exc:
            record_instruction_data(name, backend, pair[backend], phase + "_read_error",
                                    {"http_status": status, "response": body.get("response"),
                                     "error": str(exc)}, record_property, extras)
            raise
        record_instruction_data(name, backend, pair[backend], phase + "_saved_instructions",
                                snapshot["instructions"], record_property, extras)
        return snapshot

    # Read and verify both independent cases before issuing the first write.
    before = {backend: read(backend, "before") for backend in ("php", "csharp")}
    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    record = instruction_records(settings, [INSTRUCTION_EXTRA_INPUTS["text"]], True, timestamp)[0]
    observations, submitted = {}, {}
    if name == "INS_018":
        for backend in before:
            if not before[backend]["instructions"]:
                status, body = send(backend, "seed_delete", [record])
                instruction_response_outcome(status, body, settings)
                seeded = read(backend, "seeded")
                assert_instruction_state(seeded, [record], before[backend]["guard"])
                before[backend] = seeded

    for backend in ("php", "csharp"):
        desired = deepcopy(before[backend]["instructions"]) + [deepcopy(record)]
        if name in {"INS_011", "INS_021"}:
            bad = deepcopy(record)
            bad.pop("Instruction")
            desired = [bad]
        elif name == "INS_012":
            desired = [dict(record, Instruction=None)]
        elif name == "INS_013":
            desired = [dict(record, Instruction="A" * (INSTRUCTION_EXTRA_INPUTS["max_instruction_length"] + 1))]
        elif name == "INS_018":
            desired = []
        elif name == "INS_023":
            bad = deepcopy(record)
            bad.pop("Instruction")
            desired = [deepcopy(record), bad]
        submitted[backend] = desired
        if name == "INS_022":
            baseline = deepcopy(before[backend]["instructions"])
            payloads = [baseline + [dict(record, Instruction="Concurrent instruction A")],
                        baseline + [dict(record, Instruction="Concurrent instruction B")]]
            for index, payload in enumerate(payloads, 1):
                record_instruction_data(name, backend, pair[backend], f"concurrent_{index}_input_payload",
                                        instruction_payload(payload), record_property, extras)
            responses = concurrent_instruction_updates(name, backend, pair[backend], payloads, settings)
            for index, (status, body) in enumerate(responses, 1):
                record_instruction_data(name, backend, pair[backend], f"concurrent_{index}_api_response",
                                        {"http_status": status, "body": body}, record_property, extras)
            record_property(f"{backend}_concurrent_responses", redact_sensitive_text(json.dumps(responses)))
            after = read(backend, "after_concurrent")
            storage_outcome = concurrent_addition_state(before[backend], after, payloads)
            outcomes = [instruction_response_outcome(status, body, settings) for status, body in responses]
            record_property(f"{backend}_concurrent_storage", storage_outcome)
            persisted = json.dumps(after["instructions"], ensure_ascii=False, indent=2)
            extras.append(html_extras.html(
                f"<section><h3>{name} | {backend.upper()} | Simultaneous additions</h3>"
                f"<p>{escape(storage_outcome)}</p><pre>{escape(persisted)}</pre></section>"
            ))
            observations[backend] = {
                "outcomes": sorted(outcomes, key=lambda value: json.dumps(value, sort_keys=True)),
                "storage_outcome": storage_outcome,
            }
            continue
        status, body = send(backend, "instruction_response", desired)
        after = read(backend, "after")
        observations[backend] = {"status": status, "body": body, "after": after}
        persisted = json.dumps(after["instructions"], ensure_ascii=False, indent=2)
        record_property(f"{backend}_persisted_instructions", persisted)
        extras.append(html_extras.html(
            f"<section><h3>{name} | {backend.upper()} | Persisted instructions</h3>"
            f"<pre>{escape(persisted)}</pre></section>"
        ))

    if name == "INS_022":
        assert_expected_response(observations["php"], observations["csharp"], label=lambda: ("Concurrent business outcomes differ between PHP/C#"))
        record_property("actual_result", "Simultaneous additions succeeded; PHP/C# persistence behavior is equivalent")
        return

    outcomes = {}
    for backend, observation in observations.items():
        status, body, after = observation["status"], observation["body"], observation["after"]
        if optional_input:
            outcome = optional_instruction_outcome(status, body, settings)
        else:
            outcome = (assert_additional_instruction_rejection(status, body, settings, name) if invalid
                       else instruction_response_outcome(status, body, settings))
        expected = before[backend]["instructions"] if outcome["rejected"] else submitted[backend]
        if optional_input and not outcome["rejected"]:
            assert_optional_instruction_state(after, expected, before[backend]["guard"], context=f"{name} | {backend}:")
            record_property(f"{backend}_input_handling", "Accepted and saved the complete submitted collection")
        else:
            assert_instruction_state(after, expected, before[backend]["guard"], context=f"{name} | {backend}:")
        if outcome["rejected"] or name == "INS_018":
            assert_unrelated_instruction_fields(before[backend]["unrelated"], after["unrelated"])
        outcomes[backend] = outcome
        if name == "INS_019":
            instruction_evidence(name, backend, pair[backend], submitted[backend], after["instructions"], {})
        record_property(f"{backend}_response_schema", json.dumps(instruction_response_schema(body), sort_keys=True))
    assert_expected_response(outcomes["php"], outcomes["csharp"], label=lambda: ("PHP/C# HTTP or business outcomes differ"))
    if name in {"INS_020", "INS_021"}:
        assert_expected_response(instruction_response_schema(observations["php"]["body"]), instruction_response_schema(observations["csharp"]["body"]), label=lambda: ("PHP/C# response field names/types differ"))
    record_property("actual_status_code", "; ".join(f"{backend.upper()}={value['status']}" for backend, value in observations.items()))
    record_property("actual_result", json.dumps(outcomes, sort_keys=True))
