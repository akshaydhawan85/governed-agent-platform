"""Entrypoints for Amazon Bedrock AgentCore Runtime.

One image, four runtimes. GAP_SERVICE picks which service this container is, and
each listens where AgentCore expects that protocol:

    concierge      HTTP  0.0.0.0:8080  POST /invocations, GET /ping
    orders-mcp     MCP   0.0.0.0:8000  /mcp
    refunds-mcp    MCP   0.0.0.0:8000  /mcp
    refunds-agent  A2A   0.0.0.0:9000  /

AgentCore Runtime validates the caller's JWT before the request reaches the
container (custom JWT authorizer). The services check it again: the platform
does not rely on a single layer.
"""

from __future__ import annotations

import os

PORTS = {"concierge": 8080, "orders-mcp": 8000, "refunds-mcp": 8000, "refunds-agent": 9000}


def concierge_app():
    from bedrock_agentcore.runtime import BedrockAgentCoreApp, RequestContext

    from gap.agents import concierge
    from gap.identity.tokens import InvalidToken, bearer_token, exchange_token_sync
    from gap.settings import AUD_GATEWAY, read_secret

    app = BedrockAgentCoreApp()

    @app.entrypoint
    def invoke(payload: dict, context: RequestContext) -> dict:
        # Needs request_header_allowlist = ["Authorization"] on the runtime.
        user_token = bearer_token(context.request_headers or {})
        try:
            who = concierge.verifier().verify(user_token)
            gateway_token = exchange_token_sync(user_token, AUD_GATEWAY, concierge.CLIENT_ID,
                                                read_secret(concierge.CLIENT_ID))
        except InvalidToken as exc:
            return {"error": "unauthorized", "detail": str(exc)}
        return {"user": who.user, **concierge.handle(str(payload.get("prompt", "")), user_token, gateway_token)}

    return app


def main() -> None:
    service = os.environ.get("GAP_SERVICE", "concierge")
    if service not in PORTS:
        raise SystemExit(f"GAP_SERVICE must be one of {sorted(PORTS)}")
    os.environ.setdefault("BIND_HOST", "0.0.0.0")  # noqa: S104 - inside the runtime's microVM
    os.environ.setdefault("POLICY_URL", "embedded")
    os.environ.setdefault("AUDIT_LOG", "-")
    port = str(PORTS[service])

    if service == "concierge":
        concierge_app().run(port=PORTS[service], host=os.environ["BIND_HOST"])
    elif service == "orders-mcp":
        os.environ["ORDERS_MCP_PORT"] = port
        from gap.tools.orders_server import mcp

        mcp.run(transport="streamable-http")
    elif service == "refunds-mcp":
        os.environ["REFUNDS_MCP_PORT"] = port
        from gap.tools.refunds_server import mcp

        mcp.run(transport="streamable-http")
    else:
        os.environ["REFUNDS_AGENT_PORT"] = port
        import uvicorn

        from gap.agents.refunds_specialist import create_app

        uvicorn.run(create_app(), host=os.environ["BIND_HOST"], port=PORTS[service])


if __name__ == "__main__":
    main()
