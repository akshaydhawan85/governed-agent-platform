# One image for every AgentCore runtime in this platform; GAP_SERVICE picks the role.
# AgentCore Runtime runs ARM64 containers:
#   docker buildx build --platform linux/arm64 -f deploy/agentcore/Dockerfile -t gap:latest .
FROM --platform=linux/arm64 python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install ".[agentcore]" && useradd --uid 1000 --no-create-home app
USER app

# 8080 concierge (HTTP), 8000 MCP tool servers, 9000 refunds agent (A2A)
EXPOSE 8080 8000 9000
CMD ["python", "-m", "gap.agentcore"]
