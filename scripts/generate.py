"""One-off generator: AU Core Responder CapabilityStatement  ->  static, readable Python + TOOLS.md.

Like `dotnet ef dbcontext scaffold`: run it once, commit the output, and polish the output by hand.
It is NOT used when the MCP server runs. Re-running it overwrites hand edits.

    uv run python scripts/generate.py

Inputs:  vendor/CapabilityStatement-au-core-responder.json   (AU Core 3.0.0-preview1, pinned)
Outputs: src/au_core_mcp/au_core_spec.py    data: searches, grades, parameter rules, narrative buckets
         src/au_core_mcp/au_core_tools.py   one @mcp.tool() per searchable resource + read_resource
         TOOLS.md                           human-readable catalogue

Narrative classification
------------------------
Every sentence of every `documentation` element is copied verbatim and put in one bucket:

  enforced    - a requester-side rule the MCP server applies before calling the target
                (value formats, comparators, multipleOr/multipleAnd, chained identifier search, _include)
  guidance    - requester-side or descriptive guidance, shown to the LLM in tool descriptions
  obligation  - a Responder obligation; documented, NOT checked against responses

The rules below were written by hand from reading the 3.0.0-preview1 narrative. Anything that does not
match a specific rule falls back on its grammatical subject (responder -> obligation, otherwise guidance).
"""

from __future__ import annotations

import json
import keyword
import pprint
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "vendor" / "CapabilityStatement-au-core-responder.json"
OUT_SPEC = ROOT / "src" / "au_core_mcp" / "au_core_spec.py"
OUT_TOOLS = ROOT / "src" / "au_core_mcp" / "au_core_tools.py"
OUT_MD = ROOT / "TOOLS.md"

EXP = "http://hl7.org/fhir/StructureDefinition/capabilitystatement-expectation"
COMBO = "http://hl7.org/fhir/StructureDefinition/capabilitystatement-search-parameter-combination"
IG_PAGE = "https://hl7.org.au/fhir/core/3.0.0-preview1/CapabilityStatement-au-core-responder.html"
AU_CORE_VERSION = json.loads(SOURCE.read_text(encoding="utf-8"))["version"]

# --- hand-written classification rules: (regex, bucket, rule id) -----------------------------
RULES: list[tuple[str, str, str | None]] = [
    (r"requester \*\*SHALL\*\* provide at least a code value", "enforced", "token.code"),
    (r"requester \*\*SHALL\*\* provide both the system and code values", "enforced", "token.system-and-code"),
    (r"requester \*\*SHALL\*\* provide at least an id value", "enforced", "ref.id"),
    (r"requester \*\*SHALL\*\* provide both the type and id values", "enforced", "ref.type-and-id"),
    (r"requester \*\*SHALL\*\* provide a value precise to the \*?second \+ time offset", "enforced", "date.second"),
    (r"requester \*\*SHALL\*\* provide a value precise to the \*?day", "enforced", "date.day"),
    (r"requester \*\*(SHALL|SHOULD)\*\* support these search comparators", "enforced", "date.comparators"),
    (r"requester \*\*(SHALL|SHOULD)\*\* support `multipleOr`", "enforced", "multipleOr"),
    (r"requester \*\*SHOULD\*\* support `multipleAnd`", "enforced", "multipleAnd"),
    (r"requester \*\*SHOULD\*\* support chained search \w+\.identifier", "enforced", "chain.identifier"),
    (r"requester \*\*SHOULD\*\* support the `_include` parameter", "enforced", "include"),
    (r"requester \*\*SHOULD\*\* support `_id`", "enforced", "param.id"),
    # data-content expectations on what the Responder returns
    (r"\*\*SHALL NOT\*\* represent different versions", "obligation", None),
    (r"it \*\*SHOULD\*\* be referenced instead", "obligation", None),
    # tells the requester (the LLM) not to expect more than the listed searches
    (r"requesters \*\*SHOULD NOT\*\* expect responders", "guidance", None),
]
RESPONDER_SUBJECT = re.compile(r"\b(responder|Responders|Servers)\b")
REQUESTER_SUBJECT = re.compile(r"^(The requester|Requesters?|If the requester)")


def classify(sentence: str) -> tuple[str, str | None]:
    for pattern, bucket, rule in RULES:
        if re.search(pattern, sentence):
            return bucket, rule
    if REQUESTER_SUBJECT.search(sentence):
        return "guidance", None
    if RESPONDER_SUBJECT.search(sentence):
        return "obligation", None
    return "guidance", None


def sentences(doc: str) -> list[str]:
    """Split a documentation string into sentences; code-block paragraphs stay with the previous one."""
    out: list[str] = []
    for para in [p.strip() for p in re.split(r"\n\s*\n", doc or "") if p.strip()]:
        if para.startswith("```") and out:
            out[-1] += " " + para.replace("```", "`")
            continue
        out.extend(s.strip() for s in re.split(r"(?<=\.)\s+(?=[A-Z])", para) if s.strip())
    return out


def narrative(doc: str, where: str) -> list[dict]:
    items = []
    for s in sentences(doc):
        bucket, rule = classify(s)
        items.append({"where": where, "bucket": bucket, "rule": rule, "text": s})
    return items


# Server-level obligations that conformance_report CAN check against the target's /metadata.
# (regex on the obligation text, check id used by runtime.build_conformance_report)
METADATA_CHECKS: list[tuple[str, str]] = [
    (r"Support the AU Core Patient resource profile", "patient-declared"),
    (r"Support at least one additional resource profile", "additional-resource-declared"),
    (r"Support JSON source formats", "json-format"),
    (r"Support XML source formats", "xml-format"),
    (r"Declare a CapabilityStatement", "capabilitystatement"),
]


def rest_narrative(doc: str) -> list[dict]:
    """The rest-level documentation is a SHALL list and a SHOULD list. Every item is a Responder obligation.
    Items that can be verified from /metadata get a `check` id; the rest have check=None (not checked)."""
    items = _rest_items(doc)
    for item in items:
        item["check"] = next((cid for pattern, cid in METADATA_CHECKS if re.search(pattern, item["text"])), None)
    return items


def _rest_items(doc: str) -> list[dict]:
    items: list[dict] = []
    modal = ""
    for line in (doc or "").splitlines():
        if not line.strip():
            continue
        m = re.match(r"^The AU Core Responder \*\*(\w+)\*\*:", line.strip())
        if m:
            modal = m.group(1)
            continue
        m = re.match(r"^\s*\d+\.\s+(.*)$", line)
        if m:
            items.append({"where": "server", "bucket": "obligation", "rule": None,
                          "text": f"The AU Core Responder **{modal}** {m.group(1).strip()}"})
            continue
        m = re.match(r"^\s*-\s+(.*)$", line)
        if m and items:
            sep = " " if items[-1]["text"].endswith(":") else "; "
            items[-1]["text"] += sep + m.group(1).strip()
    return items


def expectation(node: dict) -> str | None:
    for e in node.get("extension", []) or []:
        if e.get("url") == EXP:
            return e.get("valueCode")
    return None


# --- build the spec ----------------------------------------------------------------------------

def build_spec(cs: dict) -> tuple[dict, list[dict]]:
    rest = cs["rest"][0]
    spec: dict[str, dict] = {}
    for r in rest["resource"]:
        rtype = r["type"]
        params: dict[str, dict] = {}
        for p in r.get("searchParam", []) or []:
            pnarr = narrative(p.get("documentation", ""), f"param:{p['name']}")
            rules: dict = {}
            for n in pnarr:
                rid = n["rule"]
                if rid in ("token.code", "token.system-and-code"):
                    rules["token"] = rid.split(".", 1)[1]
                elif rid in ("ref.id", "ref.type-and-id"):
                    rules["reference"] = rid.split(".", 1)[1]
                elif rid in ("date.second", "date.day"):
                    rules["precision"] = rid.split(".", 1)[1]
                elif rid == "date.comparators" or rid == "multipleAnd":
                    rules["comparators"] = ["gt", "lt", "ge", "le"]
                    if rid == "multipleAnd":
                        rules["multipleAnd"] = True
                elif rid == "multipleOr":
                    rules["multipleOr"] = True
                elif rid == "chain.identifier":
                    rules.setdefault("chains", []).append("identifier")
            params[p["name"]] = {
                "type": p["type"],
                "expectation": expectation(p),
                "definition": p.get("definition"),
                "rules": rules,
                "narrative": pnarr,
            }

        searches: list[dict] = []
        # 1) single-parameter searches: each searchParam on its own, at its own expectation
        for name, p in params.items():
            if p["expectation"]:
                searches.append({"params": [name], "grade": p["expectation"], "source": "searchParam"})
        # 2) declared combinations
        for e in r.get("extension", []) or []:
            if e.get("url") != COMBO:
                continue
            req = [x["valueString"] for x in e["extension"] if x["url"] == "required"]
            searches.append({"params": req, "grade": expectation(e), "source": "combination"})

        includes = {}
        for i, inc in enumerate(r.get("searchInclude", []) or []):
            meta = (r.get("_searchInclude") or [None] * (i + 1))[i] or {}
            includes[inc] = expectation(meta) or "MAY"

        profiles = [r["profile"]] if r.get("profile") else []
        profiles += r.get("supportedProfile", []) or []

        spec[rtype] = {
            "expectation": expectation(r),
            "profiles": profiles,
            "interactions": {i["code"]: expectation(i) for i in r.get("interaction", []) or []},
            "params": params,
            "searches": searches,
            "includes": includes,
            "narrative": narrative(r.get("documentation", ""), "resource"),
        }
    return spec, rest_narrative(rest.get("documentation", ""))


# --- code emission -----------------------------------------------------------------------------

def snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def py_name(param: str) -> str:
    if param == "_id":
        return "id"
    name = param.replace("-", "_").replace(".", "_")
    return name + "_" if keyword.iskeyword(name) else name


IDENTIFIER_SYSTEMS = {
    "IHI": "http://ns.electronichealth.net.au/id/hi/ihi/1.0",
    "Medicare Number": "http://ns.electronichealth.net.au/id/medicare-number",
    "DVA Number": "http://ns.electronichealth.net.au/id/dva",
    "HPI-I": "http://ns.electronichealth.net.au/id/hi/hpii/1.0",
    "HPI-O": "http://ns.electronichealth.net.au/id/hi/hpio/1.0",
    "ABN": "http://hl7.org.au/id/abn",
    "Medicare Provider Number": "http://ns.electronichealth.net.au/id/medicare-provider-number",
}


# Hand-written notes for the LLM. These are NOT from the CapabilityStatement: they add the codes and identifier
# systems that the narrative refers to ("the category code defined in each profile", "IHI ... as defined in the
# profile"). They are labelled as hand-written wherever they appear.
HAND_NOTES: dict[str, list[str]] = {
    "Patient": [
        "identifier systems: IHI " + IDENTIFIER_SYSTEMS["IHI"] + ", Medicare " + IDENTIFIER_SYSTEMS["Medicare Number"]
        + ", DVA " + IDENTIFIER_SYSTEMS["DVA Number"] + " (format system|value).",
    ],
    "Observation": [
        "category codes (http://terminology.hl7.org/CodeSystem/observation-category): vital-signs, laboratory, "
        "social-history, imaging.",
        "LOINC codes of AU Core vitals profiles: blood pressure 85354-9, body weight 29463-7, body height 8302-2, "
        "body temperature 8310-5, heart rate 8867-4, respiration rate 9279-1, waist circumference 8280-0, "
        "smoking status 72166-2.",
    ],
    "Condition": [
        "category codes: problem-list-item, encounter-diagnosis (http://terminology.hl7.org/CodeSystem/condition-category); "
        "clinical-status codes: active, recurrence, relapse, inactive, remission, resolved.",
    ],
    "AllergyIntolerance": ["clinical-status codes: active, inactive, resolved."],
    "Practitioner": ["identifier system: HPI-I " + IDENTIFIER_SYSTEMS["HPI-I"] + "."],
    "PractitionerRole": ["identifier system: Medicare Provider Number " + IDENTIFIER_SYSTEMS["Medicare Provider Number"] + "."],
    "Organization": ["identifier systems: HPI-O " + IDENTIFIER_SYSTEMS["HPI-O"] + ", ABN " + IDENTIFIER_SYSTEMS["ABN"] + "."],
}


def strip_md(s: str) -> str:
    return s.replace("**", "").replace("`", "").replace("*", "")


def param_description(resource: str, name: str, p: dict) -> str:
    r = p["rules"]
    bits = [f"FHIR `{name}` ({p['type']})."]
    if r.get("token") == "system-and-code":
        bits.append("Format: system|code (both required).")
    elif r.get("token") == "code":
        bits.append("Format: code or system|code.")
    elif name == "_id":
        bits.append("A resource id.")
    if r.get("reference") == "type-and-id":
        bits.append("Format: Type/id.")
    elif r.get("reference") == "id":
        bits.append("Format: id or Type/id.")
    if r.get("precision") == "second":
        bits.append("Precise to the second with offset, e.g. ge2025-01-01T00:00:00+10:00.")
    elif r.get("precision") == "day":
        bits.append("Precise to the day, e.g. 1980-03-15.")
    if r.get("comparators"):
        bits.append("Optional prefix: gt, lt, ge, le.")
    if r.get("multipleOr"):
        bits.append("Comma-separate values for OR.")
    if r.get("multipleAnd"):
        bits.append("Give a list for AND (e.g. a date range).")
    for n in p["narrative"]:
        if n["bucket"] == "guidance":
            bits.append(strip_md(n["text"]))
    return " ".join(bits)


def tool_docstring(resource: str, spec: dict) -> str:
    lines = [f"Search {resource} resources on the connected AU Core {AU_CORE_VERSION} server."]
    lines.append("")
    if spec["expectation"] == "SHALL":
        lines.append(f"Every AU Core server supports {resource}.")
    else:
        lines.append(f"Supporting {resource} is optional for an AU Core server. If this server does not support it, "
                     "every call returns an error saying so; then stop using this tool.")
    lines.append("")
    lines.append("HOW TO CALL: pass exactly ONE of the argument combinations below, with no other search arguments. "
                 "Any other combination is rejected.")
    order = {"SHALL": 0, "SHOULD": 1, "MAY": 2}
    ordered = sorted(spec["searches"], key=lambda s: (order[s["grade"]], len(s["params"]), s["params"]))
    always = [s for s in ordered if s["grade"] == "SHALL"]
    maybe = [s for s in ordered if s["grade"] != "SHALL"]
    if always:
        lines.append("Always accepted:")
        lines += [f"  - {', '.join(py_name(p) for p in s['params'])}" for s in always]
    if maybe:
        lines.append("Accepted only if this server supports them (otherwise the error lists what it does accept):")
        lines += [f"  - {', '.join(py_name(p) for p in s['params'])}" for s in maybe]
    chains = [n for n, p in spec["params"].items() if p["rules"].get("chains")]
    for c in chains:
        lines.append(f"Wherever `{py_name(c)}` appears above, you may pass `{py_name(c)}_identifier` (system|value) "
                     f"instead, to find records by the {c}'s identifier.")
    extras = ["`count`"] + (["`include`"] if spec["includes"] else [])
    lines.append(f"Optional with every combination: {' and '.join(extras)}.")
    for inc in spec["includes"]:
        target_type = inc.split(":", 1)[1]
        lines.append(f"  include='{inc}' also returns the referenced {target_type} resources in the same Bundle "
                     "(only if this server supports it).")
    guidance = [n for n in spec["narrative"] if n["bucket"] == "guidance"]
    obligations = [n for n in spec["narrative"] if n["bucket"] == "obligation"]
    if guidance:
        lines.append("")
        lines.append("AU Core guidance:")
        lines += [f"  - {strip_md(n['text'])}" for n in guidance]
    if resource in HAND_NOTES:
        lines.append("")
        lines.append("Useful codes and identifier systems (hand-written, not from the CapabilityStatement):")
        lines += [f"  - {t}" for t in HAND_NOTES[resource]]
    if obligations:
        lines.append("")
        lines.append("Server obligations in AU Core (background only, nothing for you to do):")
        lines += [f"  - {strip_md(n['text'])}" for n in obligations]
    lines.append("")
    lines.append("Returns the server's FHIR searchset Bundle, unchanged. If the Bundle has a link with "
                 "relation 'next', call next_page with that URL to get more results.")
    return "\n".join(lines)


def emit_tools(spec: dict) -> str:
    out = [
        '"""GENERATED by scripts/generate.py from the AU Core 3.0.0-preview1 Responder CapabilityStatement.',
        "",
        "One tool per AU Core resource that the Responder CapabilityStatement lets you search, plus read_resource.",
        "This is static code, so you can polish the docstrings and descriptions by hand.",
        "Re-running the generator overwrites any hand edits.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Annotated, Literal",
        "",
        "from pydantic import Field",
        "",
        "from .app import READ_ONLY, mcp, runtime",
        "",
        "COUNT = Annotated[int | None, Field(description=\"Page size (_count). Default 20, max 100.\")]",
        "",
    ]
    for resource, rs in spec.items():
        if "search-type" not in rs["interactions"] or not rs["searches"]:
            continue
        fn = f"search_{snake(resource)}"
        sig = []
        mapping = []
        for name, p in rs["params"].items():
            pn = py_name(name)
            typ = "str | list[str] | None" if p["rules"].get("multipleAnd") else "str | None"
            desc = param_description(resource, name, p).replace('"', '\\"')
            sig.append(f'    {pn}: Annotated[{typ}, Field(description="{desc}")] = None,')
            mapping.append(f'        "{name}": {pn},')
            for chain in p["rules"].get("chains", []):
                cn = f"{pn}_{chain}"
                cdesc = (f"Chained search {name}.{chain}: system|value, e.g. "
                         f"{IDENTIFIER_SYSTEMS['IHI'] if name == 'patient' else IDENTIFIER_SYSTEMS['HPI-I']}|<number>. "
                         f"Use instead of `{pn}`.")
                sig.append(f'    {cn}: Annotated[str | None, Field(description="{cdesc}")] = None,')
                mapping.append(f'        "{name}.{chain}": {cn},')
        if rs["includes"]:
            lits = ", ".join(f'"{k}"' for k in rs["includes"])
            sig.append(f'    include: Annotated[Literal[{lits}] | None, Field(description="_include")] = None,')
        sig.append("    count: COUNT = None,")
        doc = tool_docstring(resource, rs).replace('"""', "'''")
        out += [
            "",
            "@mcp.tool(annotations=READ_ONLY, structured_output=False)",
            f"async def {fn}(",
            *sig,
            ") -> str:",
            '    """' + doc.replace("\n", "\n    ").replace("\n    \n", "\n\n") + '\n    """',
            f'    return await runtime.search("{resource}", {{',
            *mapping,
            "    }, include=" + ("include" if rs["includes"] else "None") + ", count=count)",
            "",
        ]
    readable = [r for r, rs in spec.items() if "read" in rs["interactions"]]
    lits = ", ".join(f'"{r}"' for r in readable)
    out += [
        "",
        "@mcp.tool(annotations=READ_ONLY, structured_output=False)",
        "async def read_resource(",
        f"    resource_type: Literal[{lits}],",
        '    id: Annotated[str, Field(description="The resource id, e.g. from a search result or a reference like Patient/123.")],',
        ") -> str:",
        '    """Read one AU Core resource by type and id (FHIR read interaction, SHALL for every type listed).',
        "",
        "    Only the resource types that the AU Core 3.0.0-preview1 Responder CapabilityStatement defines a read for are allowed.",
        "    Use it to resolve references such as MedicationRequest.medicationReference or Observation.performer.",
        "    Returns the target server's resource JSON, unchanged.",
        '    """',
        "    return await runtime.read(resource_type, id)",
        "",
    ]
    return "\n".join(out)


def emit_spec(spec: dict, rest: list[dict], cs: dict) -> str:
    return "\n".join([
        '"""GENERATED by scripts/generate.py from vendor/CapabilityStatement-au-core-responder.json.',
        "",
        "This is the machine-readable content of the AU Core Responder CapabilityStatement used at runtime:",
        "the searches and their grades, the parameter rules taken from the narrative, and every narrative",
        "sentence with its bucket (enforced / guidance / obligation).",
        '"""',
        "",
        f"AU_CORE_VERSION = {cs['version']!r}",
        f"CAPABILITY_URL = {cs['url']!r}",
        "IG_URL = 'http://hl7.org.au/fhir/core/ImplementationGuide/hl7.fhir.au.core'",
        "",
        "REST_NARRATIVE = " + pprint.pformat(rest, width=110, sort_dicts=False),
        "",
        "SPEC = " + pprint.pformat(spec, width=110, sort_dicts=False),
        "",
    ])


def emit_markdown(spec: dict, rest: list[dict], cs: dict) -> str:
    order = {"SHALL": 0, "SHOULD": 1, "MAY": 2}
    md = [
        f"# AU Core {cs['version']} MCP tools",
        "",
        "> Generated by `scripts/generate.py` from the vendored "
        f"[AU Core Responder CapabilityStatement]({IG_PAGE}) (`{cs['url']}|{cs['version']}`).",
        "",
        "Every tool is limited to what this CapabilityStatement defines. At runtime the server reads the target's "
        "`/metadata`. **SHALL** searches are always available. **SHOULD** and **MAY** searches are available only if the "
        "target declares them. Any other parameter combination is rejected, and the error lists the allowed ones.",
        "",
        "Narrative constraints are copied verbatim and sorted into three buckets:",
        "",
        "- 🛡️ **Enforced**: the MCP server checks the request before it is sent.",
        "- 💡 **Guidance**: shown to the LLM in the tool description.",
        "- 📋 **Responder obligation**: documented here and in `conformance_report`, but not checked against responses.",
        "",
        "## Tools",
        "",
        "**AU Core resource support** says whether an AU Core Responder has to support the resource type at all. "
        "Patient is SHALL. Every other resource is SHOULD, and a Responder must support at least one of them. Once a "
        "Responder supports a resource, each of its searches has its own grade, listed in that tool's section below.",
        "",
        "| Tool | Purpose | AU Core resource support |",
        "|---|---|---|",
    ]
    searchable = [(r, rs) for r, rs in spec.items() if "search-type" in rs["interactions"] and rs["searches"]]
    for r, rs in searchable:
        md.append(f"| [`search_{snake(r)}`](#search_{snake(r)}) | Search {r} | {rs['expectation']} |")
    md += [
        "| `read_resource` | Read any AU Core resource by type and id | – |",
        "| `next_page` | Follow a Bundle `next` link (only on the configured server) | – |",
        "| `conformance_report` | Compare the target's `/metadata` with the AU Core Responder | – |",
        "",
        "Referenced only (the Responder CapabilityStatement defines no interactions for these, so there is no tool): "
        + ", ".join(r for r, rs in spec.items() if not rs["interactions"]) + ".",
        "",
        "## Server-level Responder obligations",
        "",
        "✔️ = checked by `conformance_report` against the target's `/metadata`; 📋 = documented, not checked.",
        "",
        *[f"- {'✔️' if n.get('check') else '📋'} {n['text']}" + (f" `[check: {n['check']}]`" if n.get("check") else "")
          for n in rest],
        "",
    ]
    icon = {"enforced": "🛡️", "guidance": "💡", "obligation": "📋"}
    for r, rs in searchable:
        md += [f"## search_{snake(r)}", "", f"**{r}**: AU Core support **{rs['expectation']}**. Profiles:"]
        md += [f"- `{p}`" for p in rs["profiles"]]
        md += ["", "| Search | Grade | Source |", "|---|---|---|"]
        for s in sorted(rs["searches"], key=lambda s: (order[s["grade"]], s["params"])):
            md.append(f"| `{' + '.join(s['params'])}` | {s['grade']} | {s['source']} |")
        if rs["includes"]:
            md += ["", "`_include`: " + ", ".join(f"`{k}` ({v})" for k, v in rs["includes"].items())]
        md += ["", "| Parameter | Type | Grade | Tool argument | Enforced rules |", "|---|---|---|---|---|"]
        for name, p in rs["params"].items():
            rules = ", ".join(
                f"{k}={v}" if not isinstance(v, bool) else k for k, v in p["rules"].items()
            ) or "–"
            arg = f"`{py_name(name)}`" + "".join(f", `{py_name(name)}_{c}`" for c in p["rules"].get("chains", []))
            md.append(f"| `{name}` | {p['type']} | {p['expectation']} | {arg} | {rules} |")
        md += ["", "Narrative:", ""]
        for n in rs["narrative"]:
            md.append(f"- {icon[n['bucket']]} *(resource)* {n['text']}")
        for name, p in rs["params"].items():
            for n in p["narrative"]:
                rule = f" `[{n['rule']}]`" if n["rule"] else ""
                md.append(f"- {icon[n['bucket']]} *(`{name}`)* {n['text']}{rule}")
        if r in HAND_NOTES:
            md += ["", "Hand-written notes for the LLM (not from the CapabilityStatement):", ""]
            md += [f"- ✍️ {t}" for t in HAND_NOTES[r]]
        md.append("")
    md += [
        "## AU identifier systems (from AU Base, for `identifier` and chained searches)",
        "",
        *[f"- {k}: `{v}`" for k, v in IDENTIFIER_SYSTEMS.items()],
        "",
    ]
    return "\n".join(md)


def main() -> None:
    cs = json.loads(SOURCE.read_text(encoding="utf-8"))
    spec, rest = build_spec(cs)
    OUT_SPEC.write_text(emit_spec(spec, rest, cs), encoding="utf-8")
    OUT_TOOLS.write_text(emit_tools(spec), encoding="utf-8")
    OUT_MD.write_text(emit_markdown(spec, rest, cs), encoding="utf-8")
    n_tools = sum(1 for rs in spec.values() if "search-type" in rs["interactions"] and rs["searches"])
    buckets: dict[str, int] = {}
    for rs in spec.values():
        for n in rs["narrative"] + [n for p in rs["params"].values() for n in p["narrative"]]:
            buckets[n["bucket"]] = buckets.get(n["bucket"], 0) + 1
    print(f"AU Core {cs['version']}: {n_tools} search tools + read_resource; narrative sentences by bucket: {buckets}; "
          f"server-level obligations: {len(rest)}")


if __name__ == "__main__":
    main()
