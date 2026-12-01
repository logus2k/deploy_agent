# deploy_agent

The final stage of the FACTORY chain (Analyst → Architect → Planner → Builder → **Deploy**). It takes
the Builder's output for a project (`project-repos/<pid>/code/` — a FastAPI backend + `frontend/`
static UI) and **publishes it live in a container**.

Domain-agnostic: it deploys whatever the Builder produced for ANY project — no project-specific logic.

## Run
```
cd compose && docker compose build deploy-agent && docker compose up -d deploy-agent
# then, per project:
curl -X POST http://localhost:7807/projects/<pid>/deploy:run
curl http://localhost:7807/jobs/<job_id>
```

## What a deploy does
1. Writes a generic app `Dockerfile` into `code/`.
2. `docker build` an image `app-<pid>` (build context = the host path to `code/`).
3. `docker run -d` it on a deterministic host port (`8100 + hash(pid) % 400`), `--restart unless-stopped`.
4. Health-checks the live app and writes `code/deploy.manifest.json` (`url`, `docs_url`, `port`, …).

Talks to the host docker daemon via the mounted `/var/run/docker.sock`. Register the live app on the
domain proxy by adding a `location /app-<pid>/ { proxy_pass http://localhost:<port>/; }` block to
`~/env/assets/proxy_server/conf/nginx.conf` (same pattern as the other services).
