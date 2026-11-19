# Local workspace deployment

Run the tabbed workspace from one checkout using the repository-root `docker-compose.local.yml`. All application services bind the source directories in that checkout; there are no per-file overrides or release-directory mounts. The frontend uses Vite development mode and the API reloads Python source. Restart the Workshop worker and Research driver after changing their code.

```sh
docker compose -f docker-compose.local.yml build api
docker compose -f docker-compose.local.yml run --rm --no-deps api python manage.py migrate --noinput
docker compose -f docker-compose.local.yml up -d --no-build
```

The API is `http://localhost:8000`, MCP is `/api/mcp/`, and the Console is `http://localhost:5173`. This configuration joins the existing `overmind-oss_default` infrastructure network and retains the `overmind-research-home_data` and `overmind-research-home_frontend_node_modules` volumes. It uses the `overbae_research_home` database, Redis broker database 14, cache database 15, and the `tabbed-workspace` Temporal namespace. It does not replace the separate `overmind-oss` application stack.

Local settings are deliberately outside Git:

- `.env.runtime.local`: retained API, worker, provider and telemetry settings.
- `.env.workshop.local`: retained Workshop credentials and configuration.
- `.env.sandbox.local`: the sandbox's scoped settings.
- `.env.compose.local`: `WORKSHOP_RUNTIME_SNAPSHOT`, `RESEARCH_LOCAL_CREATED_SINCE`, and optional comma-separated `RESEARCH_LOCAL_EXPERIMENT_IDS`.

These are private files in the checkout, containing configuration only. Keep them when moving the checkout and never commit them. The pinned Workshop snapshot is an immutable execution environment; changing local source does not mutate existing remote workspaces or deployed Modal workers.

`python manage.py local_research_driver` preserves the scoped local reconciliation loop. Only flow research and experiments selected by the local cutoff or explicit IDs are eligible. It refuses other Redis broker databases; do not replace it with an unrestricted scheduler against the retained database.

After a dependency change, rebuild the image and recreate the services. After frontend dependency changes, run `docker compose -f docker-compose.local.yml run --rm --no-deps frontend bun install --frozen-lockfile`.

Verify the deployment with:

```sh
docker compose -f docker-compose.local.yml ps
docker compose -f docker-compose.local.yml exec api python manage.py check
docker compose -f docker-compose.local.yml exec api python manage.py migrate --check
curl --fail http://localhost:8000/health
curl --fail http://localhost:5173/ -o /dev/null
```
