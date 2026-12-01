# Deploy Agent — bundles a project's built code/ into an app image and runs it as a live container.
# It talks to the HOST docker daemon (docker.sock is bind-mounted by compose), so it needs the docker
# CLI; the agent itself is a thin FastAPI service like its siblings.
FROM python:3.12-slim
WORKDIR /app
# git: the release precondition scopes itself to the DELTA since the last deployed
# commit (git diff base..HEAD). Without git the base is always empty, delta scoping
# silently never engages, and every pre-existing finding would gate every release.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
# Only the docker CLI CLIENT is needed — this agent talks to the HOST daemon via the bind-mounted
# socket, it does NOT run its own daemon. On Debian trixie `docker.io` ships only the daemon
# (dockerd), NOT the `docker` client; the client is the separate `docker-cli` package.
RUN apt-get update \
 && apt-get install -y --no-install-recommends docker-cli curl \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip3 install --no-cache-dir -r requirements.txt
COPY src/ ./src/
# The code graph: binary from the shared base image (immutable, one layer for
# every consumer), store on a named volume (mutable, never baked in).
COPY --from=codebase-memory:0.10.8 /usr/local/bin/codebase-memory-mcp /usr/local/bin/codebase-memory-mcp
ENV PYTHONPATH=/app/src
# Runs as root so it can use the mounted docker.sock (matches how the CI/build tooling accesses docker).
CMD ["python3", "-m", "uvicorn", "deploy_agent.api:api", "--host", "0.0.0.0", "--port", "7807"]
