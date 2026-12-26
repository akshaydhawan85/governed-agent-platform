"""Knowledge MCP server: search support documents with the caller's own rights.

Run: python -m gap.tools.knowledge_server   (listens on :9203, path /mcp)

The token names the signed-in user, not the agent, so the policy service decides
which classifications and regions that user may read. The search then runs over
those documents only. Text from any other document never leaves this process, so
it can't reach the model, the reply, the trace or a cache.
"""

from __future__ import annotations

import os
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from opentelemetry import trace
from strands.tools.mcp.mcp_instrumentation import mcp_instrumentation

from gap import telemetry
from gap.policy import client as policy
from gap.settings import AUD_KNOWLEDGE_MCP, settings
from gap.telemetry import tool_span
from gap.tools.common import JwtVerifier, audit, auth_settings, current_identity
from gap.tools.knowledge import load_documents, readable, search

PORT = int(os.environ.get("KNOWLEDGE_MCP_PORT", "9203"))

telemetry.setup("knowledge-mcp", start_traces=False)
mcp_instrumentation()

mcp = FastMCP(
    "knowledge",
    instructions="Search support policies and procedures. Results include only documents the user may read.",
    token_verifier=JwtVerifier(AUD_KNOWLEDGE_MCP),
    auth=auth_settings(AUD_KNOWLEDGE_MCP, PORT),
    host=settings.bind_host,
    port=PORT,
    stateless_http=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)
DOCUMENTS = load_documents()


@mcp.tool()
async def search_docs(query: str) -> dict[str, Any]:
    """Search support policies, procedures and runbooks. Cite the document id in your answer."""
    who = current_identity()
    with tool_span("search_docs", who):
        decision = await policy.decide(who, "docs.read", tool="knowledge.search_docs")
        if not decision.allowed:
            audit("docs.search", who, allowed=False, reason=decision.reason)
            return {"allowed": False, "reason": decision.reason, "results": []}
        classifications = decision.obligations.get("classifications", [])
        regions = decision.obligations.get("regions", [])
        hits = search(readable(DOCUMENTS, classifications, regions), query[:500])
        returned = [d.id for d in hits]
        trace.get_current_span().set_attribute("gap.retrieval.returned", returned)
        # Which documents each user received. The query is conversation text, so it stays out.
        audit("docs.search", who, allowed=True, returned=returned, classifications=classifications,
              regions=regions)
        # The same shape whether nothing matched or matches were hidden: no "N results withheld".
        return {"allowed": True, "results": [d.citation() for d in hits]}


app = mcp.streamable_http_app()

if __name__ == "__main__":
    mcp.run(transport="streamable-http")
