"""Entry point: `au-core-mcp` (stdio). Configure with FHIR_BASE_URL and an optional FHIR_BEARER_TOKEN."""

from typing import Annotated

from pydantic import Field

from . import au_core_tools  # noqa: F401  (registers the generated search_* and read_resource tools)
from .app import READ_ONLY, mcp, runtime


@mcp.tool(annotations=READ_ONLY, structured_output=False)
async def next_page(
    url: Annotated[str, Field(description="The `next` link URL from a Bundle returned by a search tool.")],
) -> str:
    """Fetch the next page of a search. Only `next` links that point at the configured FHIR server are followed.
    Returns the target server's Bundle, unchanged."""
    return await runtime.next_page(url)


@mcp.tool(annotations=READ_ONLY, structured_output=False)
async def conformance_report() -> str:
    """Re-read the target server's CapabilityStatement (/metadata) and compare it with the AU Core Responder.

    Reports the AU Core version the server claims, any SHALL items it does not declare (conformance warnings),
    which SHOULD/MAY searches are enabled, and the Responder obligations that are documented but not checked."""
    return await runtime.conformance_report()


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
