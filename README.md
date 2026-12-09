# AU Core MCP server (AU Core 3.0.0-preview1)

An [MCP](https://modelcontextprotocol.io) server that gives LLM agents **read-only** access to any FHIR server that
implements the **AU Core Responder**. It can do only what the
[AU Core 3.0.0-preview1 Responder CapabilityStatement](https://hl7.org.au/fhir/core/3.0.0-preview1/CapabilityStatement-au-core-responder.html)
defines, and it enforces that CapabilityStatement's constraints.

Built at the HL7 Australia FHIR Connectathon, December 2026.

## What it does

- **One search tool per AU Core resource**: 20 tools in total, such as `search_patient`, `search_condition` and `search_observation`. Each tool accepts only the
  parameter combinations the CapabilityStatement defines. Tool descriptions and errors name combinations by the exact
  argument names the LLM passes (`patient, clinical_status`). Anything else is rejected with an error that lists the
  combinations the connected server accepts and the ones it doesn't, so the LLM can correct itself and try again.
- **Discovery**: on first use the server reads the target's `/metadata`. **SHALL** searches are always available.
  **SHOULD** and **MAY** searches are enabled only if the target declares them.
- **Narrative constraints are applied too**. Every sentence of the CapabilityStatement's `documentation` is copied verbatim and
  sorted into one of three buckets:
  - 🛡️ **Enforced** before the request is sent: `system|code` identifiers, date precision and comparators (`gt`, `lt`, `ge`, `le`),
    `multipleOr`/`multipleAnd`, chained `patient.identifier` searches (IHI, Medicare, DVA) and `_include`.
  - 💡 **Guidance** for the LLM, included in the tool descriptions.
  - 📋 **Responder obligations**, documented in `TOOLS.md` and `conformance_report` but not checked against responses.
- `read_resource` reads any AU Core resource type by id. `next_page` follows a Bundle's `next` link, but only on the
  configured server. `conformance_report` compares the target with the AU Core Responder.
- Responses are the target's **raw FHIR JSON, unchanged**.

The full catalogue of tools, searches, rules and narrative is in **[TOOLS.md](TOOLS.md)**.

## Run it

Requires Python 3.11+, Git and [uv](https://docs.astral.sh/uv/). On Windows you can install uv with
`winget install astral-sh.uv`; open a new terminal afterwards so `uv` is on your PATH.

Clone the repository into a short path. On Windows a deeply nested folder can make the clone fail with
"Filename too long"; if it does, clone somewhere shorter (such as `C:\mcp`) or run `git config --global core.longpaths true`.

```powershell
git clone https://github.com/michael-wilson-au/au-core-mcp.git C:\mcp\au-core-mcp
cd C:\mcp\au-core-mcp
uv sync
$env:FHIR_BASE_URL = "https://your-au-core-server/fhir"
$env:FHIR_BEARER_TOKEN = "optional-token"
uv run au-core-mcp
```

| Variable | Required | Meaning |
|---|---|---|
| `FHIR_BASE_URL` | yes | Base URL of the AU Core Responder (FHIR R4) |
| `FHIR_BEARER_TOKEN` | no | Sent as `Authorization: Bearer …`. SMART on FHIR is not implemented yet. |

### Claude Desktop

Add the following to `claude_desktop_config.json` (Settings → Developer → Edit Config):

```json
{
  "mcpServers": {
    "au-core": {
      "command": "uv",
      "args": ["run", "--directory", "C:/mcp/au-core-mcp", "au-core-mcp"],
      "env": { "FHIR_BASE_URL": "https://your-au-core-server/fhir" }
    }
  }
}
```

### Claude Code

```powershell
claude mcp add au-core --scope user --env FHIR_BASE_URL=https://your-au-core-server/fhir -- uv run --directory C:/mcp/au-core-mcp au-core-mcp
claude mcp get au-core
```

- `--scope user` makes the server available in every project. Without it, Claude Code registers the server only for
  the folder you ran the command in.
- Use the folder you cloned into for `--directory`.
- `claude mcp get au-core` should report the status as Connected. The tools appear in Claude Code sessions started
  after you add the server.
- If `claude` is not recognised (for example, you only have the Claude desktop app), install the
  [Claude Code CLI](https://code.claude.com/docs/en/setup) or add the server from a Claude Code session.

To try it against the public Sparked AU Core test server, use
`FHIR_BASE_URL=https://smile.sparked-fhir.com/aucore/fhir/DEFAULT`. Sparked's `/metadata` does not declare that it
instantiates the AU Core Responder, so `conformance_report` shows a warning there; the searches still work.

## Demo prompts

1. *"Run the AU Core conformance report for the connected server. Which SHALL capabilities are missing?"*
2. *"Find the patient with IHI 8003608833357361 and summarise their active conditions and allergies."*
3. *"Show this patient's vital signs from the last two years, and their most recent blood pressure."*
4. *"What medications is this patient currently prescribed? Resolve any referenced Medication resources."*
5. *"Search observations for this patient by both category and code."* The tool rejects this combination, and
   you can watch the LLM correct itself using the allowed list.

The IHI in prompt 2 is not on the Sparked server. There, use patient id `howe-deangelo` (Medicare number
`49516512111`) instead: it has conditions, allergies, medications, observations and encounters.

## How it is built

```
vendor/CapabilityStatement-au-core-responder.json   pinned AU Core 3.0.0-preview1 Responder CapabilityStatement
scripts/generate.py      one-off generator: CapabilityStatement -> static code + TOOLS.md
src/au_core_mcp/
  au_core_spec.py        GENERATED: searches, grades, parameter rules, narrative + bucket per sentence
  au_core_tools.py       GENERATED: one @mcp.tool() per resource + read_resource (readable; polish by hand)
  runtime.py             FHIR client, /metadata discovery and gating, validation, conformance report
  app.py, server.py      MCP server, next_page, conformance_report, entry point
tests/test_validation.py unit tests for validation (no server needed)
scripts/smoke.py         live smoke test and Connectathon evidence
```

The generator works like `dotnet ef dbcontext scaffold`: you run it once and commit the output, and it plays no part
at runtime. Re-running it (`uv run python scripts/generate.py`) overwrites any hand edits to the generated files. The
narrative classification rules are written by hand and live at the top of `scripts/generate.py`. Notes in tool
descriptions that do not come from the CapabilityStatement, such as category codes, LOINC codes and identifier
systems, are labelled **hand-written**.

## Test

```powershell
uv run pytest
$env:FHIR_BASE_URL = "https://your-au-core-server/fhir"
uv run python scripts/smoke.py --patient-id <id> --out smoke-report.md
```

## Not in this version

- Trimming responses to Must Support elements
- Checking Responder obligations against responses
- SMART on FHIR authorisation (App Launch or Backend Services)
- AU Core 1.0.0 and 2.0.0
- Publishing to PyPI or `uvx`

## Licence

The code is released under [MIT No Attribution (MIT-0)](LICENSE): use it for anything, no credit required.
The AU Core CapabilityStatement in `vendor/` is published by HL7 Australia under Creative Commons No Rights Reserved (CC0).
