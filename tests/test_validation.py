"""Unit tests for the AU Core request validation. No FHIR server needed."""

import pytest

from au_core_mcp.au_core_spec import SPEC
from au_core_mcp.runtime import (
    AuCoreError,
    Target,
    build_conformance_report,
    check_next_url,
    plan_search,
)

BASE = "https://fhir.example.org/r4"


def target_with(resources: dict[str, dict]) -> Target:
    """A target whose /metadata declares the given resources: {type: {"params": [...], "includes": [...]}}."""
    cs = {
        "resourceType": "CapabilityStatement",
        "format": ["json"],
        "rest": [{
            "mode": "server",
            "resource": [
                {
                    "type": t,
                    "interaction": [{"code": "read"}, {"code": "search-type"}],
                    "searchParam": [{"name": p} for p in r.get("params", [])],
                    "searchInclude": r.get("includes", []),
                }
                for t, r in resources.items()
            ],
        }],
    }
    return Target.from_metadata(BASE, cs)


MINIMAL = target_with({"Patient": {"params": ["_id", "identifier"]}, "Observation": {"params": []}})
FULL = target_with({
    "Patient": {"params": ["_id", "identifier", "name", "birthdate", "family", "gender"]},
    "Observation": {"params": ["patient", "category", "code", "date", "status"]},
    "Condition": {"params": ["patient", "category", "clinical-status", "code", "onset-date"]},
    "MedicationRequest": {"params": ["patient", "status", "intent", "authoredon", "_id"],
                          "includes": ["MedicationRequest:medication"]},
})


def q(query):
    return [(k, v) for k, v in query if k != "_count"]


# --- combinations --------------------------------------------------------------------------

def test_shall_combination_allowed_even_if_params_undeclared():
    query = plan_search("Observation", {"patient": "123", "category": "vital-signs"}, MINIMAL)
    assert q(query) == [("patient", "123"), ("category", "vital-signs")]


def test_combination_not_in_capability_statement_is_rejected_with_allowed_list():
    with pytest.raises(AuCoreError) as e:
        plan_search("Observation", {"patient": "123", "category": "vital-signs", "code": "8867-4"}, FULL)
    msg = str(e.value)
    assert "search_observation does not accept the argument combination [category, code, patient]" in msg
    accepted = msg.split("Accepted by this server:")[1]
    assert "  - patient, category, date" in accepted  # argument names, no grades in brackets
    assert "(SHALL)" not in msg


def test_should_combination_needs_target_declaration():
    with pytest.raises(AuCoreError, match="This server does not support the search_patient combination"):
        plan_search("Patient", {"name": "Smith", "birthdate": "1980-01-01"}, MINIMAL)
    assert plan_search("Patient", {"name": "Smith", "birthdate": "1980-01-01"}, FULL)


def test_undeclared_should_resource_is_rejected():
    with pytest.raises(AuCoreError, match="This server does not support Condition"):
        plan_search("Condition", {"patient": "123"}, MINIMAL)


def test_patient_always_enabled_shall():
    assert plan_search("Patient", {"_id": "abc"}, target_with({}))


def test_unreadable_metadata_allows_shall_only():
    t = Target.unavailable(BASE, "boom")
    assert plan_search("Condition", {"patient": "123", "category": "problem-list-item"}, t)
    with pytest.raises(AuCoreError):
        plan_search("Condition", {"patient": "123", "code": "44054006"}, t)  # SHOULD


def test_empty_search_lists_allowed():
    with pytest.raises(AuCoreError, match="search_observation needs arguments"):
        plan_search("Observation", {"patient": None}, FULL)


# --- enforced narrative rules ---------------------------------------------------------------

def test_identifier_requires_system_and_code():
    with pytest.raises(AuCoreError, match="system\\|code"):
        plan_search("Patient", {"identifier": "8003608833357361"}, FULL)
    ok = plan_search("Patient", {"identifier": "http://ns.electronichealth.net.au/id/hi/ihi/1.0|8003608833357361"}, FULL)
    assert ("identifier", "http://ns.electronichealth.net.au/id/hi/ihi/1.0|8003608833357361") in ok


def test_date_must_be_second_precision_with_offset():
    with pytest.raises(AuCoreError, match="precise to the second"):
        plan_search("Observation", {"patient": "1", "category": "vital-signs", "date": "ge2024-01-01"}, FULL)
    assert plan_search(
        "Observation", {"patient": "1", "category": "vital-signs", "date": "ge2024-01-01T00:00:00+10:00"}, FULL
    )


def test_date_comparator_restricted():
    with pytest.raises(AuCoreError, match="comparator `ne`"):
        plan_search("Observation", {"patient": "1", "category": "vital-signs", "date": "ne2024-01-01T00:00:00Z"}, FULL)


def test_multiple_and_date_range():
    query = plan_search("Observation", {
        "patient": "1", "category": "laboratory",
        "date": ["ge2024-01-01T00:00:00+10:00", "lt2025-01-01T00:00:00+10:00"],
    }, FULL)
    assert [v for k, v in query if k == "date"] == ["ge2024-01-01T00:00:00+10:00", "lt2025-01-01T00:00:00+10:00"]


def test_birthdate_day_precision():
    with pytest.raises(AuCoreError, match="precise to the day"):
        plan_search("Patient", {"family": "Smith", "birthdate": "1980-01-01T00:00:00Z"}, FULL)


def test_multiple_or_only_where_allowed():
    # Observation.code SHALL support multipleOr
    assert plan_search("Observation", {"patient": "1", "code": "8867-4,9279-1"}, FULL)
    # Condition.category has no multipleOr statement
    with pytest.raises(AuCoreError, match="multipleOr"):
        plan_search("Condition", {"patient": "1", "category": "problem-list-item,encounter-diagnosis"}, FULL)


def test_reference_format():
    assert plan_search("Observation", {"patient": "Patient/123", "category": "vital-signs"}, FULL)
    with pytest.raises(AuCoreError, match="id or `Type/id`"):
        plan_search("Observation", {"patient": "not an id!", "category": "vital-signs"}, FULL)


def test_chained_patient_identifier():
    query = plan_search("Condition", {
        "patient.identifier": "http://ns.electronichealth.net.au/id/hi/ihi/1.0|8003608833357361",
        "clinical-status": "active",
    }, FULL)
    assert ("patient.identifier", "http://ns.electronichealth.net.au/id/hi/ihi/1.0|8003608833357361") in query
    with pytest.raises(AuCoreError, match="system\\|value"):
        plan_search("Condition", {"patient.identifier": "8003608833357361", "clinical-status": "active"}, FULL)
    with pytest.raises(AuCoreError, match="not both"):
        plan_search("Condition", {"patient": "1", "patient.identifier": "a|b"}, FULL)


def test_include():
    query = plan_search("MedicationRequest", {"patient": "1", "status": "active"}, FULL,
                        include="MedicationRequest:medication")
    assert ("_include", "MedicationRequest:medication") in query
    with pytest.raises(AuCoreError, match="This server does not support include="):
        plan_search("MedicationRequest", {"patient": "1", "status": "active"},
                    target_with({"MedicationRequest": {"params": ["patient", "status"]}}),
                    include="MedicationRequest:medication")


def test_count_bounds_and_default():
    assert ("_count", "20") in plan_search("Patient", {"_id": "1"}, FULL)
    assert ("_count", "5") in plan_search("Patient", {"_id": "1"}, FULL, count=5)
    with pytest.raises(AuCoreError):
        plan_search("Patient", {"_id": "1"}, FULL, count=1000)


# --- paging + report ------------------------------------------------------------------------

def test_next_url_must_be_on_target():
    check_next_url(BASE, f"{BASE}?_getpages=abc&_getpagesoffset=20")
    check_next_url(BASE, f"{BASE}/Observation?patient=1&_page=2")
    for bad in ["https://evil.example.org/r4?x", "http://fhir.example.org/r4?x", "https://fhir.example.org/other?x"]:
        with pytest.raises(AuCoreError):
            check_next_url(BASE, bad)


def test_conformance_report_flags_missing_shall():
    report = build_conformance_report(MINIMAL)
    assert "SHALL search [patient + category]" in report
    assert "instantiates does not include" in report


def test_metadata_checked_obligations_are_labelled_checked_not_unchecked():
    report = build_conformance_report(MINIMAL)  # declares json, Patient + Observation; no xml
    checked, unchecked = report.split("## Resources")[0], report.split("## Responder obligations not checked")[1]
    for text in ("Support JSON source formats", "Declare a CapabilityStatement",
                 "Support the AU Core Patient resource profile", "Support at least one additional resource"):
        assert text in checked and text not in unchecked
    assert "Support JSON source formats for all AU Core interactions. | `format` = json | ✅ pass |" in checked
    assert "ℹ️ not declared (SHOULD)" in checked  # XML is SHOULD: reported, not a warning
    assert "Implement the RESTful behaviour" in unchecked
    assert "Return the following response classes" in unchecked


def test_failed_shall_server_check_becomes_warning():
    report = build_conformance_report(target_with({"Patient": {"params": ["_id", "identifier"]}}))
    warnings = report.split("## Conformance warnings")[1].split("## Server-level")[0]
    assert "at least one additional resource profile" in warnings
    assert "⚠️ fail" in report


# --- spec sanity: generated from the CapabilityStatement ----------------------------------

def test_spec_matches_capability_statement_highlights():
    assert SPEC["Patient"]["expectation"] == "SHALL"
    obs = {(tuple(s["params"]), s["grade"]) for s in SPEC["Observation"]["searches"]}
    assert (("patient", "category"), "SHALL") in obs
    assert (("patient", "code", "date"), "SHOULD") in obs
    assert SPEC["MedicationRequest"]["includes"] == {"MedicationRequest:medication": "SHOULD"}
    assert SPEC["Patient"]["params"]["identifier"]["rules"]["token"] == "system-and-code"


# --- the LLM sees argument names, consistent everywhere ---------------------------------------

def test_errors_use_tool_argument_names_and_group_by_server_support():
    with pytest.raises(AuCoreError) as e:
        plan_search("Condition", {"patient": "1", "clinical-status": "active", "code": "x"}, MINIMAL_WITH_CONDITION)
    msg = str(e.value)
    assert "[clinical_status, code, patient]" in msg
    accepted, rejected = msg.split("Accepted by this server:")[1].split("NOT supported by this server")
    assert "  - patient, clinical_status" in accepted      # SHALL: always accepted
    assert "  - patient, code" in rejected                 # SHOULD, not declared by this server
    assert "patient_identifier" in msg


def test_value_errors_name_the_tool_argument():
    with pytest.raises(AuCoreError, match="Argument `onset_date`"):
        plan_search("Condition", {"patient": "1", "onset-date": "2020-01-01"}, FULL_WITH_ONSET)


def test_arg_name_matches_generated_tool_signatures():
    import inspect

    from au_core_mcp import au_core_tools
    from au_core_mcp.runtime import arg_name, tool_name

    for resource, spec in SPEC.items():
        if "search-type" not in spec["interactions"] or not spec["searches"]:
            continue
        fn = getattr(au_core_tools, tool_name(resource))
        sig = set(inspect.signature(fn).parameters)
        for name, p in spec["params"].items():
            assert arg_name(name) in sig, (resource, name)
            for chain in p["rules"].get("chains", []):
                assert arg_name(f"{name}.{chain}") in sig


MINIMAL_WITH_CONDITION = target_with({"Patient": {"params": ["_id"]}, "Condition": {"params": ["patient"]}})
FULL_WITH_ONSET = target_with({"Condition": {"params": ["patient", "onset-date"]}})
