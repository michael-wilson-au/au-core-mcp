"""The shared MCPServer instance and runtime. Tools register themselves against `mcp`."""

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from .au_core_spec import AU_CORE_VERSION
from .runtime import Runtime

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)

mcp = MCPServer(
    name="au-core",
    title=f"AU Core {AU_CORE_VERSION}",
    version="0.1.0",
    instructions=(
        f"Read-only access to an AU Core {AU_CORE_VERSION} Responder (a FHIR R4 server). "
        "Tools are limited to the AU Core Responder CapabilityStatement. Each search tool accepts only the "
        "parameter combinations listed in its description, and rejects anything else with an error that lists "
        "the allowed combinations. Correct the request and try again. Find the patient first (search_patient by "
        "identifier, e.g. IHI as system|value, or by _id), then search clinical resources with patient=<id>. "
        "Results are raw FHIR Bundles. Follow the 'next' link with next_page. Call conformance_report to see "
        "what the connected server supports."
    ),
)

runtime = Runtime()
