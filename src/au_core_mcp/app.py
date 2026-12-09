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
        f"Read-only access to an AU Core {AU_CORE_VERSION} server (FHIR R4). "
        "Each search_* tool accepts only the argument combinations listed in its description: pass exactly one "
        "combination and no other search arguments. If a call is rejected, the error lists the combinations this "
        "server accepts; pick one of those and call again. "
        "Typical flow: find the patient with search_patient (identifier as system|value, e.g. an IHI, or id), then "
        "call other search tools with patient=<the Patient id>. Use read_resource to follow references, and "
        "next_page with a Bundle's 'next' link for more results. Results are raw FHIR JSON. "
        "Call conformance_report to see which optional searches this server supports."
    ),
)

runtime = Runtime()
