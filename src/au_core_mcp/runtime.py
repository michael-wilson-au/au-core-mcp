"""Runtime core: FHIR HTTP client, target discovery, and AU Core request validation.

Everything this module knows about AU Core comes from ``au_core_spec.SPEC``, which is
generated from the vendored AU Core 3.0.0-preview1 Responder CapabilityStatement.
This module never invents searches: a request is sent to the target only if it matches
a search the CapabilityStatement defines AND that search is enabled for the target
(see ``Target.search_enabled``).
"""

from __future__ import annotations

import json
import keyword
import os
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from .au_core_spec import AU_CORE_VERSION, CAPABILITY_URL, IG_URL, REST_NARRATIVE, SPEC

DEFAULT_COUNT = 20
MAX_COUNT = 100
_GRADE_ORDER = {"SHALL": 0, "SHOULD": 1, "MAY": 2}


class AuCoreError(ToolError):
    """A request that the AU Core Responder CapabilityStatement does not allow (or the target rejected).

    Subclasses ToolError so the MCP SDK passes the message (with the allowed searches) back to the LLM."""


# ---------------------------------------------------------------------------
# Names the LLM sees. Messages always use tool argument names (clinical_status), never FHIR names
# (clinical-status), so the LLM can act on them directly. Must match scripts/generate.py py_name().
# ---------------------------------------------------------------------------


def arg_name(param: str) -> str:
    """FHIR search parameter -> tool argument name: _id -> id, clinical-status -> clinical_status,
    class -> class_, patient.identifier -> patient_identifier."""
    if param == "_id":
        return "id"
    name = param.replace("-", "_").replace(".", "_")
    return name + "_" if keyword.iskeyword(name) else name


def tool_name(resource: str) -> str:
    return "search_" + re.sub(r"(?<!^)(?=[A-Z])", "_", resource).lower()


# ---------------------------------------------------------------------------
# Value validation (bucket 1: narrative constraints the MCP server enforces)
# ---------------------------------------------------------------------------

_DATE_SECOND = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$"
)
_DATE_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ID = re.compile(r"^[A-Za-z0-9\-.]{1,64}$")
_TYPED_REF = re.compile(r"^([A-Z][A-Za-z]+)/([A-Za-z0-9\-.]{1,64})$")
_PREFIX = re.compile(r"^(eq|ne|gt|lt|ge|le|sa|eb|ap)(?=\d)")


def _split_or(value: str) -> list[str]:
    # FHIR escapes literal commas as "\,"; only unescaped commas separate OR values.
    return [v.replace("\\,", ",") for v in re.split(r"(?<!\\),", value)]


def _rule_text(param: dict, rule: str) -> str:
    for n in param.get("narrative", []):
        if n.get("rule") == rule:
            return n["text"]
    return rule


def validate_value(resource: str, name: str, param: dict, value: str) -> None:
    """Validate one (non-repeated) value for a search parameter against its enforced rules."""
    rules = param.get("rules", {})
    label = f"Argument `{arg_name(name)}`"
    if value is None or str(value).strip() == "":
        raise AuCoreError(f"{label}: empty value.")
    value = str(value)

    parts = _split_or(value)
    if len(parts) > 1 and not rules.get("multipleOr"):
        raise AuCoreError(
            f"{label}: pass a single value. This argument does not accept comma-separated alternatives "
            "(AU Core defines `multipleOr` only for some search parameters, and not this one)."
        )

    for part in parts:
        ptype = param["type"]
        if ptype == "token":
            fmt = rules.get("token")
            if name == "_id":
                if not _ID.match(part):
                    raise AuCoreError(f"{label}: '{part}' is not a valid FHIR id.")
            elif fmt == "system-and-code":
                system, sep, code = part.partition("|")
                if not sep or not system or not code:
                    raise AuCoreError(
                        f"{label}: value must be `system|code` (both parts). "
                        f"AU Core says: \"{_rule_text(param, 'token.system-and-code')}\""
                    )
            elif fmt == "code":
                if "|" in part:
                    _, _, code = part.partition("|")
                else:
                    code = part
                if not code:
                    raise AuCoreError(
                        f"{label}: a code value is required (`code` or `system|code`). "
                        f"AU Core says: \"{_rule_text(param, 'token.code')}\""
                    )
        elif ptype == "reference":
            fmt = rules.get("reference")
            if fmt == "type-and-id":
                if not _TYPED_REF.match(part):
                    raise AuCoreError(
                        f"{label}: value must be `Type/id`. AU Core says: \"{_rule_text(param, 'ref.type-and-id')}\""
                    )
            elif not (_ID.match(part) or _TYPED_REF.match(part)):
                raise AuCoreError(
                    f"{label}: value must be an id or `Type/id`. AU Core says: \"{_rule_text(param, 'ref.id')}\""
                )
        elif ptype == "date":
            m = _PREFIX.match(part)
            prefix = m.group(1) if m else None
            bare = part[len(prefix):] if prefix else part
            allowed = set(rules.get("comparators", []))
            if prefix and prefix != "eq" and prefix not in allowed:
                allowed_txt = ", ".join(sorted(allowed)) or "none"
                raise AuCoreError(
                    f"{label}: comparator `{prefix}` is not allowed. Allowed comparators: {allowed_txt}."
                )
            precision = rules.get("precision")
            if precision == "second" and not _DATE_SECOND.match(bare):
                raise AuCoreError(
                    f"{label}: '{bare}' must be precise to the second with a time offset, "
                    f"e.g. `ge2025-01-01T00:00:00+10:00`. AU Core says: \"{_rule_text(param, 'date.second')}\""
                )
            if precision == "day" and not _DATE_DAY.match(bare):
                raise AuCoreError(
                    f"{label}: '{bare}' must be precise to the day (YYYY-MM-DD). "
                    f"AU Core says: \"{_rule_text(param, 'date.day')}\""
                )


def validate_chain(resource: str, chain_name: str, value: str) -> None:
    """Chained identifier search, e.g. patient.identifier=system|value."""
    for part in _split_or(str(value)):
        system, sep, code = part.partition("|")
        if not sep or not system or not code:
            raise AuCoreError(
                f"Argument `{arg_name(chain_name)}` must be `system|value`, e.g. "
                "`http://ns.electronichealth.net.au/id/hi/ihi/1.0|8003608833357361`."
            )


# ---------------------------------------------------------------------------
# Target discovery (GET [base]/metadata)
# ---------------------------------------------------------------------------


@dataclass
class Target:
    base_url: str
    loaded: bool = False
    error: str | None = None
    metadata: dict | None = None
    resources: dict[str, dict[str, set[str]]] = field(default_factory=dict)

    @classmethod
    def from_metadata(cls, base_url: str, cs: dict) -> "Target":
        t = cls(base_url=base_url, loaded=True, metadata=cs)
        for rest in cs.get("rest", []) or []:
            if rest.get("mode", "server") != "server":
                continue
            for r in rest.get("resource", []) or []:
                entry = t.resources.setdefault(
                    r["type"], {"interactions": set(), "params": set(), "includes": set()}
                )
                entry["interactions"] |= {i.get("code") for i in r.get("interaction", []) or []}
                entry["params"] |= {p.get("name") for p in r.get("searchParam", []) or []}
                entry["includes"] |= set(r.get("searchInclude", []) or [])
        return t

    @classmethod
    def unavailable(cls, base_url: str, error: str) -> "Target":
        return cls(base_url=base_url, loaded=False, error=error)

    # --- gating rules (agreed design: SHALL always; SHOULD/MAY only if declared) ---

    def resource_declared(self, resource: str) -> bool:
        return resource in self.resources

    def resource_enabled(self, resource: str) -> bool:
        """Patient is mandatory in AU Core; other resources are SHOULD, so they need to be declared.
        If /metadata could not be read we cannot tell, so we allow the attempt (SHALL floor)."""
        if not self.loaded or resource == "Patient":
            return True
        return self.resource_declared(resource)

    def param_declared(self, resource: str, name: str) -> bool:
        return name in self.resources.get(resource, {}).get("params", set())

    def search_enabled(self, resource: str, search: dict) -> bool:
        if not self.resource_enabled(resource):
            return False
        if search["grade"] == "SHALL":
            return True
        if not self.loaded:
            return False
        return all(self.param_declared(resource, p) for p in search["params"])

    def include_enabled(self, resource: str, include: str, grade: str) -> bool:
        if not self.resource_enabled(resource):
            return False
        if grade == "SHALL":
            return True
        return self.loaded and include in self.resources.get(resource, {}).get("includes", set())

    def read_enabled(self, resource: str) -> bool:
        return self.resource_enabled(resource)


# ---------------------------------------------------------------------------
# Search planning (pure; unit-tested without a server)
# ---------------------------------------------------------------------------


def _fmt_search(s: dict) -> str:
    return " + ".join(s["params"])


def _fmt_args(params) -> str:
    """A search as the LLM must call it: tool argument names, comma-separated."""
    return ", ".join(arg_name(p) for p in params)


def _chain_note(resource: str) -> str:
    chains = [p for p, d in SPEC[resource]["params"].items() if d.get("rules", {}).get("chains")]
    return "".join(
        f"\nWherever `{arg_name(p)}` appears above, you may pass `{arg_name(p)}_identifier` (system|value) instead."
        for p in chains
    )


def describe_searches(resource: str, target: Target | None = None) -> str:
    """The argument combinations for a search tool, grouped by whether this server will accept them."""
    ordered = sorted(SPEC[resource]["searches"], key=lambda s: (_GRADE_ORDER[s["grade"]], len(s["params"]), s["params"]))
    if target is None:
        yes = [s for s in ordered if s["grade"] == "SHALL"]
        no = [s for s in ordered if s["grade"] != "SHALL"]
        heads = ("Always available:", "Only if the server supports them:")
    else:
        yes = [s for s in ordered if target.search_enabled(resource, s)]
        no = [s for s in ordered if not target.search_enabled(resource, s)]
        heads = ("Accepted by this server:", "Defined by AU Core but NOT supported by this server (do not use):")
    lines = [heads[0]] + [f"  - {_fmt_args(s['params'])}" for s in yes]
    if no:
        lines += [heads[1]] + [f"  - {_fmt_args(s['params'])}" for s in no]
    return "\n".join(lines) + _chain_note(resource)


def plan_search(
    resource: str,
    args: dict[str, Any],
    target: Target,
    include: str | None = None,
    count: int | None = None,
) -> list[tuple[str, str]]:
    """Validate a search request and return the query parameters to send.

    ``args`` maps FHIR parameter names (e.g. ``clinical-status``, ``patient.identifier``)
    to a value, a list of values (multipleAnd), or None. Error messages use tool argument names.
    """
    spec = SPEC.get(resource)
    tool = tool_name(resource)
    if spec is None or not spec["searches"]:
        raise AuCoreError(f"The AU Core Responder CapabilityStatement defines no search for {resource}.")
    if not target.resource_enabled(resource):
        raise AuCoreError(
            f"This server does not support {resource}: its CapabilityStatement does not list it. "
            f"{resource} is optional in AU Core {AU_CORE_VERSION} (SHOULD), so {tool} cannot be used with this "
            "server. Do not retry with other arguments."
        )

    supplied = {k: v for k, v in args.items() if v is not None and v != [] and v != ""}
    if not supplied:
        raise AuCoreError(
            f"{tool} needs arguments. Pass exactly one of these argument combinations "
            f"(plus optional {'include and count' if spec.get('includes') else 'count'}):\n"
            f"{describe_searches(resource, target)}"
        )

    # Chained identifier params (e.g. patient.identifier) stand in for their base reference param.
    base_names: set[str] = set()
    for name in supplied:
        base = name.split(".", 1)[0]
        if base in base_names:
            raise AuCoreError(
                f"Pass either `{arg_name(base)}` or `{arg_name(base)}_identifier`, not both."
            )
        base_names.add(base)
    given = ", ".join(sorted(arg_name(n) for n in supplied))

    match = next(
        (s for s in spec["searches"] if set(s["params"]) == base_names), None
    )
    if match is None:
        raise AuCoreError(
            f"{tool} does not accept the argument combination [{given}]: AU Core {AU_CORE_VERSION} does not define "
            f"it. Pass exactly one of these combinations instead (no extra arguments):\n"
            f"{describe_searches(resource, target)}"
        )
    if not target.search_enabled(resource, match):
        raise AuCoreError(
            f"This server does not support the {tool} combination [{given}]. It is optional in AU Core "
            f"({match['grade']}) and the server's CapabilityStatement does not list all of its parameters. "
            f"Use one of the combinations this server accepts:\n{describe_searches(resource, target)}"
        )

    query: list[tuple[str, str]] = []
    for name, value in supplied.items():
        if "." in name:
            base, chained = name.split(".", 1)
            param = spec["params"][base]
            if chained not in param.get("rules", {}).get("chains", []):
                raise AuCoreError(f"`{arg_name(name)}` is not an AU Core search for {resource}.")
            if isinstance(value, list):
                raise AuCoreError(f"Argument `{arg_name(name)}` takes a single value, not a list.")
            validate_chain(resource, name, value)
            query.append((name, str(value)))
            continue
        param = spec["params"][name]
        values = value if isinstance(value, list) else [value]
        if len(values) > 1 and not param.get("rules", {}).get("multipleAnd"):
            raise AuCoreError(f"Argument `{arg_name(name)}` takes a single value, not a list.")
        for v in values:
            validate_value(resource, name, param, v)
            query.append((name, str(v)))

    if include:
        grade = spec.get("includes", {}).get(include)
        if grade is None:
            allowed = ", ".join(spec.get("includes", {})) or "none"
            raise AuCoreError(f"include='{include}' is not defined for {tool}. Allowed values: {allowed}.")
        if not target.include_enabled(resource, include, grade):
            raise AuCoreError(
                f"This server does not support include='{include}' (optional in AU Core, and not listed in its "
                "CapabilityStatement). Search without include, then use read_resource for the referenced resources."
            )
        query.append(("_include", include))

    if count is not None:
        if not 1 <= int(count) <= MAX_COUNT:
            raise AuCoreError(f"Argument `count` must be between 1 and {MAX_COUNT}.")
    query.append(("_count", str(count or DEFAULT_COUNT)))
    return query


# ---------------------------------------------------------------------------
# The live runtime used by the MCP tools
# ---------------------------------------------------------------------------


def _normalise_base(url: str) -> str:
    return url.rstrip("/")


class Runtime:
    def __init__(self, base_url: str | None = None, token: str | None = None, timeout: float = 30.0):
        self.base_url = _normalise_base(base_url or os.environ.get("FHIR_BASE_URL", ""))
        self.token = token if token is not None else os.environ.get("FHIR_BEARER_TOKEN")
        self.timeout = timeout
        self._target: Target | None = None

    def _require_base(self) -> None:
        if not self.base_url:
            raise AuCoreError("FHIR_BASE_URL is not set. Configure it to point at an AU Core Responder.")

    def _headers(self) -> dict[str, str]:
        h = {"Accept": "application/fhir+json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    async def _get(self, url: str, params: list[tuple[str, str]] | None = None) -> httpx.Response:
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
            return await client.get(url, params=params, headers=self._headers())

    async def target(self, refresh: bool = False) -> Target:
        self._require_base()
        if self._target is not None and not refresh:
            return self._target
        try:
            resp = await self._get(f"{self.base_url}/metadata")
            resp.raise_for_status()
            cs = resp.json()
            if cs.get("resourceType") != "CapabilityStatement":
                raise ValueError(f"/metadata returned {cs.get('resourceType')}, not CapabilityStatement")
            self._target = Target.from_metadata(self.base_url, cs)
        except Exception as e:  # noqa: BLE001 - report, fall back to SHALL-only
            self._target = Target.unavailable(self.base_url, f"{type(e).__name__}: {e}")
        return self._target

    @staticmethod
    def _raw(resp: httpx.Response) -> str:
        if resp.status_code >= 400:
            raise AuCoreError(f"Target server returned HTTP {resp.status_code}:\n{resp.text}")
        return resp.text  # raw FHIR JSON, unchanged

    async def search(self, resource: str, args: dict[str, Any], include: str | None = None,
                     count: int | None = None) -> str:
        target = await self.target()
        query = plan_search(resource, args, target, include=include, count=count)
        return self._raw(await self._get(f"{self.base_url}/{resource}", params=query))

    async def read(self, resource: str, id: str) -> str:
        spec = SPEC.get(resource)
        if spec is None or "read" not in spec["interactions"]:
            raise AuCoreError(f"The AU Core Responder CapabilityStatement defines no read interaction for {resource}.")
        if not _ID.match(id or ""):
            raise AuCoreError(f"'{id}' is not a valid FHIR id.")
        target = await self.target()
        if not target.read_enabled(resource):
            raise AuCoreError(f"This server's CapabilityStatement does not declare {resource}.")
        return self._raw(await self._get(f"{self.base_url}/{resource}/{id}"))

    async def next_page(self, url: str) -> str:
        self._require_base()
        check_next_url(self.base_url, url)
        return self._raw(await self._get(url))

    async def conformance_report(self) -> str:
        return build_conformance_report(await self.target(refresh=True))


def check_next_url(base_url: str, url: str) -> None:
    base = urlsplit(_normalise_base(base_url))
    u = urlsplit(url)
    same_origin = (u.scheme, u.netloc.lower()) == (base.scheme, base.netloc.lower())
    base_path = base.path.rstrip("/")
    if not same_origin or not (u.path == base_path or u.path.startswith(base_path + "/")):
        raise AuCoreError(
            "next_page only follows `next` links from a Bundle returned by the configured FHIR_BASE_URL."
        )


# ---------------------------------------------------------------------------
# Conformance report
# ---------------------------------------------------------------------------


def metadata_checks(target: Target) -> dict[str, tuple[bool, str]]:
    """Results for the server-level obligations that can be verified from /metadata, keyed by check id
    (the ids the generator puts on REST_NARRATIVE items)."""
    cs = target.metadata or {}
    fmts = [f.lower() for f in cs.get("format", []) or []]
    others = sorted(r for r in SPEC if r != "Patient" and SPEC[r]["searches"] and target.resource_declared(r))
    return {
        "capabilitystatement": (
            target.loaded and cs.get("resourceType") == "CapabilityStatement",
            "`GET /metadata` returns a CapabilityStatement",
        ),
        "patient-declared": (
            target.resource_declared("Patient"),
            "Patient is declared (the profile itself is not validated)",
        ),
        "additional-resource-declared": (
            bool(others),
            f"{len(others)} other AU Core resource type(s) declared" if others
            else "no other AU Core resource type declared",
        ),
        "json-format": (any("json" in f for f in fmts), f"`format` = {', '.join(fmts) or 'none'}"),
        "xml-format": (any("xml" in f for f in fmts), f"`format` = {', '.join(fmts) or 'none'}"),
    }


def build_conformance_report(target: Target) -> str:
    out: list[str] = [f"# AU Core {AU_CORE_VERSION} conformance report", "", f"Target: {target.base_url}"]
    if not target.loaded:
        out += [
            "",
            f"⚠️ Could not read the target's CapabilityStatement (`/metadata`): {target.error}",
            "Only SHALL searches will be attempted. SHOULD/MAY searches stay disabled until /metadata is readable.",
        ]
        return "\n".join(out)

    cs = target.metadata or {}
    sw = cs.get("software") or {}
    out.append(f"Software: {sw.get('name', '?')} {sw.get('version', '')}".rstrip())
    out.append(f"FHIR version: {cs.get('fhirVersion', '?')}")
    instantiates = cs.get("instantiates") or []
    igs = cs.get("implementationGuide") or []
    claims = [u for u in instantiates if u.split("|")[0] == CAPABILITY_URL]
    out.append(f"Instantiates AU Core Responder: {', '.join(claims) if claims else 'NO'}")
    ig_claims = [u for u in igs if u.split("|")[0] == IG_URL]
    out.append(f"Declares AU Core IG: {', '.join(ig_claims) if ig_claims else 'NO'}")

    warnings: list[str] = []
    if not claims:
        warnings.append(f"CapabilityStatement.instantiates does not include {CAPABILITY_URL}.")

    # Server-level obligations that /metadata can verify (tagged with a `check` id by the generator).
    checks = metadata_checks(target)
    server_rows: list[str] = []
    for n in REST_NARRATIVE:
        if not n.get("check"):
            continue
        passed, detail = checks[n["check"]]
        is_shall = "**SHALL**" in n["text"]
        status = "✅ pass" if passed else ("⚠️ fail" if is_shall else "ℹ️ not declared (SHOULD)")
        server_rows.append(f"| {n['text']} | {detail} | {status} |")
        if not passed and is_shall:
            warnings.append(f"{n['text']} ({detail})")

    rows: list[str] = []
    for resource, spec in SPEC.items():
        if not spec["interactions"]:
            continue  # referenced only (no Responder interactions defined)
        declared = target.resource_declared(resource)
        if not declared:
            rows.append(f"| {resource} | {spec['expectation']} | not declared | – | – |")
            if spec["expectation"] == "SHALL":
                warnings.append(f"{resource}: SHALL resource not declared.")
            continue
        have = target.resources[resource]
        for code, grade in spec["interactions"].items():
            if grade == "SHALL" and code not in have["interactions"]:
                warnings.append(f"{resource}: SHALL interaction `{code}` not declared.")
        enabled, disabled = [], []
        for s in spec["searches"]:
            missing = [p for p in s["params"] if p not in have["params"]]
            if s["grade"] == "SHALL" and missing:
                warnings.append(
                    f"{resource}: SHALL search [{_fmt_search(s)}] — parameter(s) not declared: {', '.join(missing)}."
                )
            (enabled if target.search_enabled(resource, s) else disabled).append(f"{_fmt_search(s)} ({s['grade']})")
        for inc, grade in spec.get("includes", {}).items():
            if grade == "SHALL" and inc not in have["includes"]:
                warnings.append(f"{resource}: SHALL _include {inc} not declared.")
        rows.append(
            f"| {resource} | {spec['expectation']} | declared | {'; '.join(enabled) or '–'} | {'; '.join(disabled) or '–'} |"
        )

    out += ["", "## Conformance warnings", ""]
    out += [f"- ⚠️ {w}" for w in warnings] or ["- None. Every SHALL item checked here is declared."]
    out += [
        "",
        "## Server-level obligations checked against /metadata",
        "",
        "| Obligation | What was checked | Result |",
        "|---|---|---|",
        *server_rows,
        "",
        "## Resources",
        "",
        "| Resource | AU Core support | Target | Searches enabled | Searches disabled (SHOULD/MAY not declared) |",
        "|---|---|---|---|---|",
        *rows,
        "",
        "## Responder obligations not checked",
        "",
        "These are documented only. Checking them needs probe requests, response inspection, a profile validator, or "
        "auth scenarios, none of which this report does.",
        "",
    ]
    for n in REST_NARRATIVE:
        if n["bucket"] == "obligation" and not n.get("check"):
            out.append(f"- Server: {n['text']}")
    for resource, spec in SPEC.items():
        if target.resource_declared(resource):
            for n in spec["narrative"]:
                if n["bucket"] == "obligation":
                    out.append(f"- {resource}: {n['text']}")
    out.append("")
    out.append("Parameter-level obligations are listed per tool in TOOLS.md.")
    return "\n".join(out)


def dumps(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False)
