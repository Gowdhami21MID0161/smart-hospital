# Agent runtime image: one image, three roles selected by APP_MODULE:
#   shagents.service:app        A2A agent(s)  (AGENT_NAME=concierge|...|all)
#   mcp_servers.main:app        MCP tool servers
#   orchestrator.main:app       LangGraph orchestrator
# Build from the repository root: docker build -f agents/Dockerfile -t smarthospital/agents .
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
COPY agents/requirements.txt /tmp/agents-requirements.txt
RUN pip install -r /tmp/requirements.txt -r /tmp/agents-requirements.txt
COPY common /opt/common
RUN pip install /opt/common
COPY agents/shagents /app/shagents
COPY agents/mcp_servers /app/mcp_servers
COPY agents/orchestrator /app/orchestrator
COPY data/kb /app/data/kb
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin appuser
USER 10001
ENV APP_MODULE=shagents.service:app AGENT_NAME=all KB_DIR=/app/data/kb
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"
CMD ["sh", "-c", "exec uvicorn \"$APP_MODULE\" --host 0.0.0.0 --port 8000 --proxy-headers"]
