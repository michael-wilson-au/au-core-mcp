"""Smoke test against a live AU Core Responder. It doubles as demo rehearsal and Connectathon evidence.

    FHIR_BASE_URL=https://<server>/fhir uv run python scripts/smoke.py --patient-id <id>
    FHIR_BASE_URL=... uv run python scripts/smoke.py --patient-identifier "http://ns.electronichealth.net.au/id/hi/ihi/1.0|800..."

Steps:
  1. conformance_report  (the target's /metadata compared with the AU Core Responder)
  2. every SHALL patient-scoped search, with sample values, through the same validation the MCP tools use
  3. a deliberately invalid combination, to show that the error quotes the allowed searches

Prints Markdown. Use --out to save it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from au_core_mcp.au_core_spec import SPEC  # noqa: E402
from au_core_mcp.runtime import AuCoreError, Runtime  # noqa: E402

SINCE = "ge2000-01-01T00:00:00+00:00"
# Sample values for parameters in SHALL searches. A search is skipped if a value is missing.
SAMPLES: dict[tuple[str, str], str] = {
    ("Observation", "category"): "vital-signs",
    ("Observation", "code"): "http://loinc.org|8867-4",
    ("Observation", "date"): SINCE,
    ("Condition", "category"): "problem-list-item",
    ("Condition", "clinical-status"): "active",
    ("AllergyIntolerance", "clinical-status"): "active",
    ("MedicationRequest", "status"): "active",
    ("MedicationStatement", "status"): "active",
    ("Immunization", "status"): "completed",
    ("Encounter", "date"): SINCE,
    ("Procedure", "date"): SINCE,
    ("DiagnosticReport", "category"): "LAB",
    ("DiagnosticReport", "date"): SINCE,
    ("Composition", "type"): "http://loinc.org|60591-5",
    ("Composition", "date"): SINCE,
    ("DocumentReference", "type"): "http://loinc.org|60591-5",
}


def summarise(raw: str) -> str:
    try:
        b = json.loads(raw)
    except ValueError:
        return "non-JSON response"
    if b.get("resourceType") != "Bundle":
        return f"{b.get('resourceType')}"
    entries = b.get("entry", []) or []
    matches = [e for e in entries if (e.get("search") or {}).get("mode", "match") == "match"]
    total = b.get("total")
    nxt = any(link.get("relation") == "next" for link in b.get("link", []) or [])
    return f"{len(matches)} match(es)" + (f", total={total}" if total is not None else "") + (", has next" if nxt else "")


async def run(args: argparse.Namespace) -> str:
    rt = Runtime()
    out = ["# AU Core smoke test", ""]
    out.append(await rt.conformance_report())
    out += ["", "## SHALL patient-scoped searches", "", "| Resource | Search | Result |", "|---|---|---|"]

    patient_key, patient_value = (
        ("patient", args.patient_id) if args.patient_id else ("patient.identifier", args.patient_identifier)
    )
    # Patient itself
    pq = {"_id": args.patient_id} if args.patient_id else {"identifier": args.patient_identifier}
    try:
        out.append(f"| Patient | {' + '.join(pq)} | {summarise(await rt.search('Patient', pq))} |")
    except AuCoreError as e:
        out.append(f"| Patient | {' + '.join(pq)} | ❌ {str(e).splitlines()[0]} |")

    for resource, spec in SPEC.items():
        if resource == "Patient":
            continue
        for s in spec["searches"]:
            if s["grade"] != "SHALL" or "patient" not in s["params"]:
                continue
            query: dict[str, str] = {}
            missing = []
            for p in s["params"]:
                if p == "patient":
                    query[patient_key] = patient_value
                elif (resource, p) in SAMPLES:
                    query[p] = SAMPLES[(resource, p)]
                else:
                    missing.append(p)
            label = " + ".join(s["params"])
            if missing:
                out.append(f"| {resource} | {label} | skipped (no sample value for {', '.join(missing)}) |")
                continue
            try:
                out.append(f"| {resource} | {label} | ✅ {summarise(await rt.search(resource, query))} |")
            except AuCoreError as e:
                out.append(f"| {resource} | {label} | ❌ {str(e).splitlines()[0][:160]} |")

    explain = (
        "The smoke test deliberately asks for Observation by patient + category + code. That is a valid FHIR search, "
        "but AU Core does not define this combination, so the MCP server must refuse it before it reaches the FHIR "
        "server. The error message below is what the LLM sees: it lists the allowed combinations so the LLM can "
        "correct itself."
    )
    try:
        await rt.search("Observation", {patient_key: patient_value, "category": "vital-signs", "code": "8867-4"})
        out += ["", "## ❌ Boundary check FAILED: a combination AU Core doesn't define was sent to the server", "",
                explain, "", "The request was accepted. It should have been refused."]
    except AuCoreError as e:
        out += ["", "## ✅ Boundary check: a combination AU Core doesn't define is refused before reaching the server",
                "", explain, "", "```", str(e), "```"]
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--patient-id")
    g.add_argument("--patient-identifier", help="system|value, e.g. an IHI")
    ap.add_argument("--out", help="write the Markdown report to this file")
    args = ap.parse_args()
    report = asyncio.run(run(args))
    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
