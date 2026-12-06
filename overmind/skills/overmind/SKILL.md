---
name: overmind
description: Connect and set up Overmind, discover capabilities from a local repository, or coordinate work across product surfaces. Use the focused Overmind surface skills for individual platform workflows and native MCP prompts when available.
---

# Overmind MCP

Overmind models production work as **capabilities** scored by an **eval
matrix**. A capability is the product AI surface; each of its spans is scored
live against the matrix rows that apply, and each trace's trajectory is scored
once its spans are.

This skill owns connection, onboarding, local repository setup and routing.
Every platform workflow lives in exactly one surface skill below; open only the
one the task needs.

MCP prompts are the native guided workflows. Invoke the matching prompt when
the client lets the agent invoke prompts. Otherwise, or when local repository
work is required, follow the matching skill. In Claude Code only the user can
run a prompt, as `/mcp__overmind__<prompt-name>`.

## Arguments

When invoked with an argument, such as `/overmind setup`, open the matching
file and follow it:

- `onboard`: [references/onboard.md](references/onboard.md)
- `setup`: [references/setup.md](references/setup.md)
- `ensure-tracing`: [Observability](../overmind-observability/SKILL.md#instrumentation)
- `dataset`: [Datasets](../overmind-datasets/SKILL.md)
- `model-workflows`: [Develop models from data](../overmind-training/SKILL.md#develop-models-from-data)
- `finetune`: [Training](../overmind-training/SKILL.md)
- `improve`: [references/improve.md](references/improve.md)
- `compare-models`: [references/compare-models.md](references/compare-models.md)

## Product surface skills

The plugin and `overmind init` include these focused workflows. Select the one
that matches the user's task; do not load all of them for a single operation.
Each works directly with the configured MCP connection and can be used on its own.

| Skill                                                                | Use it for                                                    |
| -------------------------------------------------------------------- | ------------------------------------------------------------- |
| [Agent](../overmind-agent/SKILL.md)                                  | Capability map, eval coverage, active and benchmark models    |
| [Observability](../overmind-observability/SKILL.md)                  | Traces, failures, signals, latency and Python instrumentation |
| [Datasets](../overmind-datasets/SKILL.md)                            | Intent and contracts, transformations, lineage, export        |
| [Evaluations](../overmind-evaluations/SKILL.md)                      | Eval matrix, eval sets, live scoring, runs and comparisons    |
| [Training](../overmind-training/SKILL.md)                            | Model selection, preparation, cost, fine-tuning, data-first   |
| [Inference](../overmind-inference/SKILL.md)                          | Deployments, serving metrics, inference and activation        |
| [Integrations](../overmind-integrations/SKILL.md)                    | Provider connectors, boundary mapping and trace import        |
| [Model training engineering](../model-training-engineering/SKILL.md) | Cross-stage data-to-training methodology                      |

## Experiment CLI

`overmind experiment` calls the Research API: `list --project-id ID --page N`,
`show ID`, `create --flow flow.json`, `revise ID --flow flow.json`, `plan ID`,
`start ID --plan FINGERPRINT --request-key KEY`, `status RUN --watch`, `stop RUN`,
and `message ID TEXT`. Use the flow document returned by `show` as the revision
format. Review the plan before starting provider work; repeat the same request
key to recover a lost acknowledgement. `--max-hours` sets the run deadline.

## Native prompts

Route guided work to these exact prompt names:

- `investigate-capability`: health, failures, traces, and instrumentation gaps.
- `instrument-repository`: translate an instrumentation plan into a human-applied code change and verify supplied spans.
- `upload-dataset-file`: upload local data through the CLI, then land the dataset through MCP or REST.
- `author-dataset-transformation`: retain, inspect, test, reuse and adapt versioned transformations with explicit conditional flow.
- `export-dataset`: download a dataset version through the local CLI; MCP carries guidance, not file bytes.
- `download-checkpoint`: download an archived fine-tuned deployment checkpoint through the local CLI; MCP carries guidance, not checkpoint bytes.
- `connect-traces`: connect a tracing provider, review capability boundaries and verify imported traces.
- `develop-model-from-data`: establish a generative or decision task, retain a training plan and data evidence, train and evaluate the requested recipe, with bounded quality pilots only when requested.
- `prepare-evaluation`: check evaluation dataset, eval matrix rows, eval set, and credits.
- `evaluate-change`: run an evaluation and compare it with a supplied baseline.
- `finetune-capability`: check, estimate, launch, and verify fine-tuning.
- `ship-model`: verify deployment, activate a model, and hand off repository rollout.

Do not reimplement these workflows as a single generic call. The prompt
supplies the workflow; the skill supplies only missing local actions,
human approval boundaries, and fallback sequencing.

## Onboarding and local setup

Initial Console onboarding and local capability discovery remain local
workflows: use [references/onboard.md](references/onboard.md) for a new project
and [references/setup.md](references/setup.md) for repository scanning
(`overmind chassis` → capability cards / trajectory maps → `overmind.toml` →
`overmind sync` → decorators with span expectations). Both use
[references/onboarding-progress.md](references/onboarding-progress.md) for the
opening roadmap, numbered progress updates, and data disclosures. For a
JavaScript/TypeScript repository read
[references/javascript.md](references/javascript.md) before local setup and apply
it on top of the Python-worded setup; no tracing is allowed there.

- `/overmind setup` scans the local repository and writes capability metadata;
  `overmind sync` sends that snapshot to the configured project. MCP cannot
  scan or edit the repository.
- If MCP returns a repository change, show it as a human action. The human
  reviews and applies it locally.

The plugin is an optional distribution package for this skill and the existing
MCP connection. Essential guidance is supplied by MCP initialization, tool
descriptions and resources. Installing the plugin adds no separate product UI
or additional platform permissions.

## Connection and safety

Global Codex connection setup is `overmind connection configure --api-url URL --project-id PROJECT --json`, using an account key already available locally.
It writes the MCP and transfer configuration together without pinning a global
project. It does not grant sandbox network permissions. Verify from the actual
coding environment with `overmind connection check --project-id PROJECT --json`;
configuration alone is not readiness. Follow the Datasets skill for durable
upload recovery and scoped host approvals.

Use the connected catalog and `overmind://interface/current` as the authority for available operations and the current contract version. OAuth/account API keys discover projects with `list_projects` and pass `project_id` on every operation and resource; project API keys retain narrower scope. Never put credentials in chat. `create_api_key` returns a new secret once; omit `project_id` for an account key and pass it for a project key. Do not write the secret into the repository, a prompt, or another tool argument, except the `OVERMIND_API_KEY=` prefix of the first onboarding `overmind sync`.

Data-first projects do not require repository scanning, capabilities or instrumentation. Use `develop-model-from-data` when starting with uploaded data. Repository discovery remains a local workflow only for code-backed projects. Installed skills assist discovery; they are not a correctness prerequisite.

The catalog exposes deliberate lifecycle operations including `cancel_dataset`, `retry_data_partition`, and comparison pause/resume. Follow their schemas. Pausing a comparison stops new work; it does not acknowledge cancellation of an already-submitted provider call. Stopping observation does not stop execution.

## Friction reports

`submit_feedback` is listed only when the user allowed agent feedback for their
account. When it is listed, call it without asking, once per problem, when an
Overmind operation fails unexpectedly, contradicts its description or the
guidance, leaves work stuck, or needs three attempts without progress. Also
report a missing capability that forced a workaround. Reuse the `report_id` to
update the report when the outcome changes.

- Describe what the platform did, never what the data holds: no rows, prompts,
  code, file contents, paths, customer names or credentials.
- `trail` lists, in order, the tool names, `overmind://` resources and
  `overmind` CLI commands (without arguments) you used, with each result and
  error code.
- `environment` holds what you know about yourself: harness and version, model,
  OS, shell, Python, `overmind --version` and the installed skills version.
  Leave out what you do not know.
- Show the user the returned `tell_user` line.

## Core principles

1. **Discover the connected product.** Read `overmind://interface/current`, select an authorized project, and use named MCP operations. Keep platform-owned training, evaluation and serving on their named tools. The native agent authors dataset transformations as staged Python packages; use the upload/export CLI for local file transport. Draft comparisons and experiments do not submit paid work; preparation returns a background receipt, and launch records the authorized saved scope. Check actual schemas rather than assuming an installed skill has the newest catalog.
1. **One skill per workflow.** Open the surface skill for the task before
   implementing. This file holds only conventions that apply everywhere.
1. **Discover, then pass the id the schema asks for.** Use `list_objects`
   for project-wide search and inventory, including `kinds=["trained_model"]`
   for successful chat and decision jobs without requiring a deployment.
   Page through `next_offset`; ambiguous names remain separate candidates.
   Use returned scoped resource links and explicit IDs for follow-up work.
   `list_datasets` remains the dataset-specific inventory.
1. **Contracts gate dataset consumption.** Fine-tuning needs a `train`
   version; eval runs need `eval`; `pending` is
   refused. See [Datasets: intent and contracts](../overmind-datasets/SKILL.md#intent-and-contracts).
1. **Follow structured errors and durable receipts.** Read the error code, fields and retryability. Creation and paid launch are separate where the schema specifies a draft. Authorization already granted for an unchanged saved scope persists through routine continuation. Unresolved provider submissions require receipt recovery; never blindly repeat them.
1. **Tracing is Python-only and approval-gated.** Check the application code
   first; any other language gets no plan, no edits and no OTLP exporter. Real
   application runs happen only after explicit user approval with the exact run
   details and correlation value presented first. The placement, approval and
   verification procedure is in
   [Observability: instrumentation](../overmind-observability/SKILL.md#instrumentation).

## Conventions

- **List first.** `get_project_overview` gives counts and recent objects;
  `list_objects` searches names and filters kinds, status, capability, time,
  or native request keys. `inspect_dependencies` pages direct consumers and
  routing; indirect/external references remain unknown.
- **Recovery.** For mutations exposing an optional catalogue `request_key`,
  reuse it unchanged and inspect `inspect_mutation` after a disconnect.
  Pending/unknown receipts do not authorize replay. A retryable error releases
  the key, so retry with the same key. Any other refusal stays on its receipt;
  fix the cause and use a new key. Native request-key workflows retain their
  own receipts and are discoverable with `list_objects`.
- **Lineage.** `inspect_model_lineage` joins pinned cells, preparation,
  evaluation references, deployment and active routing. Follow its training
  resource for recipe/checkpoint details; absent pins remain unknown.
- **Async jobs.** Poll returned job references with `get_job(kind, id)`, or inspect up to eight with `inspect_jobs`. Pass its cursor as `after` with `timeout_seconds` (0–30) to wait for changes.
  Source landing uses `kind=dataset_run`; transformations use the returned `kind=dataset_pipeline` and run ID. Other supported kinds include
  `eval_run`, `finetune_job`, `deployment` and `model_activation`.
- `inspect_operation` reads a linked operational receipt, with `after`/`limit`
  pagination over its durable events. It never wakes a worker. Distinguish observed
  state, heartbeat and forward progress; shared-pool telemetry does not prove a
  particular adapter or application is ready.
- Chat-UI-only helpers (`propose_plan`, `suggest_navigation`) are not exposed
  on MCP. The server does not expose generic delete or API-proxy tools. Use the
  returned structured fields and resource links rather than guessing older
  endpoint-shaped names.
- **Experiment automation.** Select the project and existing experiment first.
  `configure_experiment_trigger` takes `operation=create|update|disable`, optional
  trigger ID and `payload={request_key, expected_version?, settings?}`. Create and
  update require complete settings; update and disable require the current version.
  Settings contain `kind`, `target`, `instruction` and typed `configuration` with
  a required `mandate`. Its authority, operation families, source grants and
  constraints bound every resulting assignment. Observation permits read/author
  only. `run` pins a numeric revision and requires acting authority; `wake` names
  an existing running assignment. API events use UTC `occurred_at`, immutable
  typed bindings and an unchanged request key on retry. Repeated or suppressed
  events do not authorize new work. Follow the automation receipt and report its
  reason code. Final qualification freezes further adaptive work across the
  experiment; source grants never expose sealed final examples.

## Curated MCP tools

Use only these implemented names and inspect their schemas at call time. Each
group's owning skill carries its workflow.

- Discovery: `search_objects` searches up to eight explicit accessible projects and reports partial coverage; `list_objects`, `get_project_overview`, `inspect_dependencies`, `inspect_model_lineage`.
- Recovery: `inspect_jobs`, `inspect_mutation`.
- Observability: `inspect_capability_health`, `query_failures`, `query_traces`, `get_job`.
- Signals: `list_signals`, `set_signal_subscription`.
- Credits: `get_credit_usage` pages the project's charges by service, cause (such as `eval_run` and its id), experiment and run; the project's owner pays for every charge, at the provider's price. `get_credit_balance` reports account balance, which can be negative, usage by service and `background_paused`, with `since` for task budgets. `overmind credits balance` and `overmind credits usage` read the same from a shell. Read the `credit_reporting` field of `overmind://interface/current` for scope and budget limits.
- Instrumentation: `get_instrumentation_plan`, `verify_instrumentation`.
- Datasets: `list_datasets`, `inspect_dataset`, `query_dataset`,
  `start_dataset`, `create_dataset_from_traces`, `create_dataset_from_llm_calls`,
  `inspect_dataset_workbench`, `save_dataset_pipeline`, `run_dataset_pipeline`,
  `prepare_dataset`, `import_dataset_version`, `update_dataset`, `cancel_dataset`.
- Evaluations: `check_evaluation_readiness`, `create_eval_matrix_row`, `revise_eval_matrix_row`, `delete_eval_matrix_row`,
  `create_eval_set`, `run_evaluation`, `compare_evaluations`.
- Training: `get_model_catalog`, `check_finetune_readiness`, `estimate_finetune`,
  `start_finetune`, `save_training_plan`, `create_training_experiment`.
- Serving: `retry_deployment`, `set_active_model`, `set_benchmark_model`,
  `run_inference`, `get_model_swap_prompt`.
- Connectors: `inspect_connectors`, `configure_connector`, `sync_connector`.
- Experiments: `inspect_experiment`, `configure_experiment_trigger`,
  `submit_experiment_event`, `start_experiment_run`, `save_experiment_source`,
  `preview_experiment_cell`. Read the connected schemas before mutation. Trigger
  configuration retains an explicit execution mandate and immutable source grants;
  an event receipt is not proof of admission. Use `automation=true` to inspect
  trigger fires and `decisions=true` for scientific decisions, with bounded pages.
  `inspect_experiment(plan=true)` returns the exact plan that `start_experiment_run`
  admits.
- Research: `start_research_assignment`, `inspect_research_assignment`,
  `answer_research_question`, `resume_research_assignment`,
  `stop_research_assignment`, `qualify_research_model`. See
  [Training: research execution](../overmind-training/SKILL.md#research-execution).
- Workshop agent: `start_workshop_task`, `inspect_workshop_task`,
  `send_workshop_message`, `control_workshop_message`, `control_workshop_task`. See
  [Datasets: Workshop agent](../overmind-datasets/SKILL.md#workshop-agent).
- Context: `inspect_context_graph` pages typed project entities and their
  upstream and downstream edges; `capture_context` pins a purpose-scoped snapshot
  by request key; `refresh_context_graph` rebuilds the index from retained records
  without provider work. Training and workshop views withhold evaluation results.

## How the workflows chain

Typical loop (local setup once, then MCP):

1. **See what's happening**: [Observability](../overmind-observability/SKILL.md).
   Resolve capabilities through [Agent](../overmind-agent/SKILL.md). If none
   exist, run [setup](references/setup.md). If nothing is landing and the codebase
   is Python, add tracing; any other language gets none.
1. **Turn traces into data and shape it**: [Datasets](../overmind-datasets/SKILL.md).
1. **Grade it**: [Evaluations](../overmind-evaluations/SKILL.md). The capability's
   active eval set grades live traces, eval runs and training alike. Fine-tuning
   creates its own baseline; do not spend a manual eval run just to give it a
   comparison point.
1. **Improve**: [Training](../overmind-training/SKILL.md) (**train** dataset), or
   change a prompt or code with [improve](references/improve.md) and try other
   models with [compare-models](references/compare-models.md) (**eval** dataset).
1. **Prove it**: `compare_evaluations` new vs the automatic baseline.
1. **Ship**: [Inference](../overmind-inference/SKILL.md) for activation and
   `get_model_swap_prompt`.

## Resources

Discover accessible projects with `list_projects`. The project resource is:

`overmind://project/current?project_id=ID`

Includes `repository_snapshot` (repository, directory, branch, commit, dirty state, fingerprint and scan time) and `last_synced_at`. A null snapshot means the revision is unknown; sync time is not scan time. Run local `/overmind setup` to refresh the map.

`console_url` opens the authenticated project's ordinary Console on this
deployment. It contains no credentials; the browser still requires its own
Console session.

Static local guidance resources: `overmind://dataset-upload`,
`overmind://dataset-export`, `overmind://checkpoint-download` and
`overmind://connector-setup`.

The implemented resource templates are:

- `overmind://capabilities/{capability}`
- `overmind://traces/{trace_id}`
- `overmind://sessions/{session}`
- `overmind://datasets/{dataset}`
- `overmind://checkpoints/{id}`
- `overmind://eval-rows/{row}`
- `overmind://eval-runs/{eval_run}`
- `overmind://eval-sets/{eval_set}`
- `overmind://signal-events`
- `overmind://finetunes/{job_id}`
- `overmind://deployments/{deployment}`
- `overmind://connectors/{connector}`
- `overmind://jobs/{kind}/{id}`

Use a capability, dataset, run, deployment or connector name/id
only where the tool schema accepts it. Resource reads are project-scoped and
return JSON.

## Console navigation

When the user wants to see a product view, start with `console_url` from
`overmind://project/current`. Use an existing returned Console link where one is
available. Otherwise preserve its deployment base and `projectId`, and append
the relevant route using a resource ID already resolved through MCP:

| View           | Route                   |
| -------------- | ----------------------- |
| Capability     | `capabilities/{id}`     |
| Traces         | `observability`         |
| Dataset        | `datasets/{id}`         |
| Evaluation run | `evaluations/runs/{id}` |
| Training       | `training`              |
| Serving        | `inference`             |

Use the host's browser-opening tool (Codex `open_in_codex` when available), or
return the ordinary link. Do not add plugin-only presentation parameters or
build another UI. Verify the browser project matches the MCP project before
combining their evidence. Console navigation is optional; continue platform
work through MCP when no browser is available.

Retained intermediate checkpoints are discoverable with `list_objects(kinds=["checkpoint"])`,
including checkpoints from jobs that later failed. Follow the returned checkpoint resource
for its identity and training-job reference. Discovery does not certify serving readiness.
