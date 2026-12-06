# Local workspace deployment

Run the tabbed workspace from one checkout using the repository-root `docker-compose.local.yml`. Python services bind the source directories in that checkout; there are no per-file overrides or release-directory mounts. The frontend uses Vite development mode and the API reloads Python source. Restart the Research driver after changing its code. Rebuild and recreate the collector after changing its Rust source.

```sh
docker compose -p overmind-research-home -f docker-compose.local.yml build api collector
docker compose -p overmind-research-home -f docker-compose.local.yml run --rm --no-deps api python manage.py migrate --noinput
docker compose -p overmind-research-home -f docker-compose.local.yml up -d --no-build
```

The API is `http://localhost:8000`, MCP is `/api/mcp/`, and the Console is `http://localhost:5173`. This configuration joins the existing `overmind-oss_default` infrastructure network and retains the `overmind-research-home_data` and `overmind-research-home_frontend_node_modules` volumes. It uses the `overbae_research_home` database, Redis broker database 14, cache database 15, and the `tabbed-workspace` Temporal namespace. It does not replace the separate `overmind-oss` application stack.

The telemetry collector serves Metrics, Signals and Graph through Vite's `/api.v1.`
proxy at `http://collector:4318`. It authenticates against the same local database
and `DJANGO_SECRET_KEY` as the API, and retains its per-project DuckDB stores in
the `collector_data` volume. Its health endpoint is `http://localhost:4318/healthz`.
Automated collector evaluations are disabled in this local stack. Existing
Postgres traces are not copied into DuckDB by starting the collector.

Local settings are deliberately outside Git:

- `.env.runtime.local`: retained API, worker, provider and telemetry settings.
- `.env.sandbox.local`: the sandbox's scoped settings.
- `.env.compose.local`: `RESEARCH_LOCAL_CREATED_SINCE`, and optional comma-separated `RESEARCH_LOCAL_EXPERIMENT_IDS`.

These are private files in the checkout, containing configuration only. Keep them when moving the checkout and never commit them. Changing local source does not change deployed Modal workers.

The local compose stack enables native agent trace payloads. Configure the existing
`RESEARCH_TELEMETRY_API_URL` for this local API and `RESEARCH_TELEMETRY_PROJECT_ID` for the
project whose runs you want to inspect. Only that project's runs include inputs and
outputs. Other projects' research spans still carry metadata. Outside local compose,
`RESEARCH_TELEMETRY_CAPTURE_PAYLOADS=1` opts in to detailed capture.

`python manage.py workshop_agent_worker` runs each Data Workshop task's loop as an activity of its Temporal workflow on the `overmind-workshop-agent` task queue; it reloads when `overbae/`, `agent_runtime/` or `workshop_runtime/` changes. Code the agent writes runs in a Modal sandbox started for the task, so the worker needs `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET` from `.env.runtime.local`. Workshop tasks do not start without it.

`python manage.py research_agent_worker` runs each research agent's turns as activities of its Temporal workflow on the `overmind-research` task queue; it reloads when `overbae/` or `agent_runtime/` changes. Research runs do not advance without it.

The shared development Temporal server suggests continuing a workflow after 1,000 history events. The Research workflow already honors that signal; keeping histories short prevents replay from exceeding its task timeout on Docker Desktop. Recreate only the `overmind-oss` Temporal service after changing this server setting; its persisted database retains existing workflows.

The local sandbox copies this checkout's mounted `sandbox/` source into container storage before starting. Landlock cannot grant spawned OCR workers reads from Docker Desktop's shared source mount. Recreate the sandbox service after changing `sandbox/`; its network, UID and filesystem isolation remain enforced.

The OpenHands executor uses `docker/research/Dockerfile`. Build each revision under a
distinct retained tag and configure `RESEARCH_SDK_IMAGE` with its immutable image digest.
Keep every image referenced by a retained conversation: replacing a moving tag can remove
the previous image index even while stopped containers still refer to it. Do not prune
those images or replace a conversation's pinned release to recover a missing image.
Restore the original release instead. Changing the configured image applies to new
conversations; existing conversations require their original image.

For a source-only executor repair, `python manage.py upgrade_research_runtime --agent ID --conversation ID --release OLD_DIGEST --replacement NEW_DIGEST --epoch N --reason TEXT` upgrades an explicitly blocked, idle lead. It verifies
the stopped writer and identical image layers outside the runtime source and license copies,
retains the conversation, journal, contract and volumes, and records the upgrade.
Resume through the experiment's normal control afterward. It does not admit an
SDK dependency change or recover a missing image by substituting another release.

Each Celery queue has a dedicated consumer. Scientific planner calls run on the prefork `interactive` worker; campaign reconciliation runs on the separate `io` worker so a blocked model call cannot delay cancellation or provider recovery. `make worker` starts this local compose worker fleet. Queue coverage is checked against the configured task routes.

ECS releases require provisioned `research-agent` and `workshop-agent` services connected to the deployment's Temporal namespace. Release preflight checks both services before migrations; the release updates their commands and images alongside the other workers. This local compose file does not provision remote infrastructure.

`python manage.py local_research_driver` preserves the scoped local reconciliation loop. Only flow research and experiments selected by the local cutoff or explicit IDs are eligible. Active assignments, ongoing campaigns and owners with unfinished measurement or decision receipts are reconciled every pass; settled historical cleanup rotates through ten assignments per pass. Ordinary benchmarks and qualifications on completed owners retain their original plan/action identities during recovery. Missing executor deliveries can retry after 300 seconds, or 30 seconds for benchmarks and qualifications, when the broker has no delivery and a fresh worker observation begun after dispatch shows the task absent. Unknown, stale or active worker observations keep executor delivery suppressed. The idempotent Temporal wake retains its 300-second fallback without worker inventory. Retries keep the original record identity and still pass the domain's admission and provider-submission checks. The driver refuses other Redis broker databases; do not replace it with an unrestricted scheduler against the retained database. It drains retained wakes only for eligible assignments and compares saved wait evidence, so a lost notification can wake an existing Temporal execution. Unknown training acknowledgements and pending publications use their original retained identities. There is no beat here, so the driver also fires the due triggers of those experiments once a minute.

The `slack-notifications` service dispatches only configured Slack project notifications to the existing `io` worker every 30 seconds. It does not start beat or admit research, evaluation or training work. Its OAuth app configuration and approval steps are in `docs/integrations/slack.md`.

After a dependency change, rebuild the image and recreate the services. After frontend dependency changes, run `docker compose -p overmind-research-home -f docker-compose.local.yml run --rm --no-deps frontend bun install --frozen-lockfile`.

Verify the deployment with:

```sh
docker compose -p overmind-research-home -f docker-compose.local.yml ps
docker compose -p overmind-research-home -f docker-compose.local.yml exec api python manage.py check
docker compose -p overmind-research-home -f docker-compose.local.yml exec api python manage.py migrate --check
curl --fail http://localhost:8000/health
curl --fail http://localhost:5173/ -o /dev/null
curl --fail http://localhost:4318/healthz
```

## Recovery and validation

Keep this checkout in a durable project directory, not the operating system temporary directory.
The local application uses `overmind-local:latest`; sandbox tests must use that same image
so its libraries and retained-package runtime identity match the application:

```sh
SANDBOX_TEST_IMAGE=overmind-local:latest make test WORKERS=4
```

Use a dedicated test database and unused Redis database pair for recovery journeys.
Never run journey cleanup against the application's Redis databases 14 and 15.

## Migrate retained Research state

Stop the local application services before applying the authority schema. This
checkout's model code expects the new columns; existing API, Research, Workshop,
driver and Celery processes must not read or advance the database midway through
the cutover. Retain a restorable backup using the database's normal backup process.
The separate infrastructure stack remains in place.

Run the read-only preflight against the selected database. Resolve every reported
authority issue before the backfill. The additive migration is
`0093_research_execution_authority`; `0094_campaign_decision_ownership` performs
the backfill, `0095_research_trigger_firings` installs ownership constraints and
trigger receipts, and `0096_research_trigger_scans` adds bounded scan records.

```sh
docker compose -p overmind-research-home -f docker-compose.local.yml stop
docker compose -p overmind-research-home -f docker-compose.local.yml build api
docker compose -p overmind-research-home -f docker-compose.local.yml run --rm --no-deps api python manage.py research_autonomy_preflight
docker compose -p overmind-research-home -f docker-compose.local.yml run --rm --no-deps api python manage.py migrate overbae 0093_research_execution_authority --noinput
```

If a mapping is required, create a reviewed JSON array of entries with
`entity_type` (`assignment` or `campaign`), `entity` UUID, the row's exact
`expected_fingerprint`, and its explicit `mandate`. Validate it with
`research_autonomy_preflight --mapping PATH --operator USER_UUID`. This validates
within a transaction and rolls it back. Add `--apply-mapping` to retain the same
mapping after validation. The operator must be an active member of each mapped
project. Mount the reviewed mapping file read-only into the one-off API container;
the compose source mounts do not include `scratch/`.

Campaign mappings require the additive schema first. Existing mappings are
immutable; changed scope, stale row fingerprints, broadened parent authority or
unsupported controls must be resolved, not bypassed. Run preflight again after
retaining mappings, then apply the remaining migrations and check the schema
before starting application services.

```sh
docker compose -p overmind-research-home -f docker-compose.local.yml run --rm --no-deps api python manage.py research_autonomy_preflight
docker compose -p overmind-research-home -f docker-compose.local.yml run --rm --no-deps api python manage.py migrate --noinput
docker compose -p overmind-research-home -f docker-compose.local.yml run --rm --no-deps api python manage.py migrate --check
docker compose -p overmind-research-home -f docker-compose.local.yml up -d --no-build
```

Backfills preserve original request keys, fingerprints, provider call identities
and retained execution limits. Historical triggers are disabled with
`mandate_update_required`; inspect and configure an explicit mandate before
re-enabling them. Re-enable starts a new effective interval without catch-up.
An unknown provider acknowledgement is reconciled from its saved identity and
must never be resubmitted. These data migrations are irreversible; restore a
verified backup or apply a forward repair instead of attempting a schema downgrade
after new authority or trigger records have been written.

The local driver reconciles standalone training through preparation, execution,
artifact publication, background assessment and deployment notification. Set
`RESEARCH_LOCAL_PROJECT_IDS` and `RESEARCH_LOCAL_TRAINING_CREATED_SINCE` to discover
new jobs in an explicit project/time scope. The training cutoff is independent of
`RESEARCH_LOCAL_CREATED_SINCE`; omitting it does not admit historical standalone jobs.
`RESEARCH_LOCAL_TRAINING_JOB_IDS` additionally selects exact older jobs, restricted
to the project scope when configured. Recreate `research-driver` after changing its
environment. Research operators for eligible experiments are reconciled separately
from authoring chat. Remove completed qualification IDs when their assessments and
deployment outcomes have settled. Never enable unrestricted beat to repair a missed
local lifecycle transition.

The same assignment scope redelivers queued partition work and partitions whose
worker lease expired. It keeps the original action and partition identities and
leaves active leases untouched.
