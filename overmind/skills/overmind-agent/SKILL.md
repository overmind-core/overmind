---
name: overmind-agent
description: Inspect an Overmind project's agent map, capabilities, repository provenance and evaluation coverage. Use for understanding what the agent does or choosing which capability to improve.
---

# Overmind Agent

Start with `list_projects` and choose the intended accessible project. For an
account connection, pass its `project_id` on every project tool and resource
URI query; follow returned links. Project API keys retain their narrower access.

Turn the Agent surface into an evidence-based account of the project's capabilities,
their contracts and the next improvement to make. The sidebar Agent map represents the project; capabilities are its nodes.

## Establish the map

Use the configured Overmind MCP connection. Read `overmind://project/current?project_id=ID`
for project identity and repository provenance. A missing repository snapshot
means the scanned revision is unknown; `last_synced_at` is not the scan time.
Live traces can come from another revision.

Resolve a supplied capability through `overmind://capabilities/{capability}`.
For project-wide orientation, `get_instrumentation_plan` without a capability
returns registered placements and any required local action. Use returned
identities; there is no `list_capabilities` tool. Placements and observed
executions are evidence about the map, not proof of complete coverage.

Inspect the capability's status, task context, dataset, eval set, benchmark and
live model. A leftover capability is an absent scan result, not a deletion
request. MCP cannot create capability cards by scanning a repository.

## Connect contracts to evidence

When prompts are supported, use `investigate-capability` with the resolved
capability. Otherwise combine `inspect_capability_health` and `query_failures`
as needed. Follow relevant trace resource links.

The capability resource lists the `eval_matrix` rows that score it and the
Default set's `eval_preload` counts. Spans without a capability id indicate a
mapping gap; low scoring coverage means spans arrive without evidence the
matrix can judge. Missing scores do not demonstrate success.

Choose the next action from the evidence: refresh the repository map, instrument
an uncovered entry point (Python codebases only; report any other language as not
applicable), prepare data, repair evaluation coverage or investigate
a measured failure. Do not automatically start those mutations during a map review.

## Read capability state

A capability is the project-scoped product AI surface; use the word capability in
MCP calls, with its eval matrix rows and scored traces underneath it.
`overmind://capabilities/{capability}` returns safe metadata: name, slug, stored
status, model, active dataset, active eval set, active model, selected benchmark and
ready trained benchmark candidates. A reference may be a name, slug or id where the
tool schema accepts it. `get_instrumentation_plan` with no capability returns
placements for every current capability and `inspect_capability_health` reads one.
The resource may report `current`, `leftover` or `deleted`; workflow tools resolve
active current capabilities, and MCP does not reactivate or remove a capability.

## Changes and handoffs

Repository discovery runs locally through the installed Overmind setup workflow
([local repository setup](../overmind/references/setup.md)) and
`overmind sync`; MCP cannot inspect an arbitrary Git provider, create capability
cards or edit files. If the project has no instrumentation plan or capability data,
run local `/overmind setup`, preserve existing project and capability ids and
configuration, run `overmind sync`, then re-read the capability resource and request
`get_instrumentation_plan`. Never invent a capability id. If local tooling is
unavailable, report that handoff and retain the current map.

`benchmark_model` selects the incumbent for future comparisons; `active_model`
controls live serving. Preserve both during a map review. Use their respective
mutation tools only for the user's requested selection.

- `set_active_model` checks a ready deployment, wakes it and verifies inference
  before switching the capability alias. Poll the returned `model_activation` job
  with `get_job`; the old selection stays active until the job is `complete`. Read
  the capability resource for activation progress, previous selection and successful
  application traffic timestamps. Repeat the selection to retry a failed activation;
  omitting the deployment clears routing and cancels a pending switch. Fine-tune
  rollout uses `get_model_swap_prompt` only after a deployed fine-tune is ready, and
  applying that prompt stays a human action
  ([Inference](../overmind-inference/SKILL.md)).
- `set_benchmark_model` selects a ready trained deployment for future incumbent
  evaluations; read `benchmark_candidates` on the capability resource for the
  choices, and omit `deployment` to use the codebase incumbent. It is independent of
  `set_active_model` and does not change serving. The Console exposes the same
  selection on the capability's Models tab, not in training setup. New training jobs
  pin the selection; changing it does not retarget existing jobs.

Return the capability identities, observed coverage, provenance limitations and
the next useful action. For a visual view, open the project's `console_url`;
for one capability use `capabilities/{id}`, preserving its base and `projectId`.

## Set up a persistent agent

New projects include four persistent, project-owned specialists. A guest workspace acquires them when it is claimed. For an existing project, call `install_project_specialists` with its project ID. Repeated installation preserves agent IDs and enabled state. Tracing investigates evidence, Data publishes validated versions and partitions, Training produces checkpoints, and Benchmarking owns comparisons. Use `submit_agent_task` to call one directly, or let Overmind delegate through the existing task runtime. Each specialist can inspect evidence under the current task grant. Its remit limits the operations it can execute. Installing specialists starts no tasks or subscriptions.

Create an agent with `save_agent_setup` using its name, icon, goal and a project-scoped request key. Use `configure_agent` to edit a role. Each admitted task keeps the instructions it received. `inspect_agent_setup` returns the current identity and recent tasks.

Submit through `overmind_task` or directly through `submit_agent_task`. The receipt identifies the continuing objective and its current task. Overmind owns a continuing objective and a versioned plan of assignments and output obligations. Tasks are bounded decision episodes. Independent ready assignments run concurrently; dependent work requires accepted predecessor evidence. Specialists choose operations within objective authority, assignment scope and role policy. Native actions retain their own permits, source identities, request keys and deadlines; a native job may outlive its originating episode.

Pause, resume and ownership transfer use `objective_id`, `request_key` and `expected_authority_revision`. Task cancellation affects its logical branch; objective cancellation affects all assignments and permitted native work. A trigger can bind to an objective. Loss of owner membership pauses future admissions until explicit takeover.

Create an `agent_triggers` subscription with an agent ID and objective. Stable source IDs deduplicate repeated deliveries. Loss of the owner's project membership pauses future admissions. A current member can take ownership subject to the same plan restrictions and limits.

With `agent_triggers(operation="configure")`, owners can patch individual limits for future tasks. Set `limits.max_steps` to `null` to clear the shared decision cap. Existing objectives keep their grants. A repeated source ID returns the original occurrence. Use a new source ID for a deliberate replay.

For matched comparisons, inspect the stored grading reference and generation strategy. `inspect_dataset_contract` with `consumer=model_eval` distinguishes supervised `expected_output` from reference-free `criteria_eval`. Reuse a compatible version before requesting Data preparation. Specialists can report missing inputs to the lead. A failed operation can explain an unresolved assignment, but only verified outputs satisfy it.

A bot can use `inspect_signals` and `inspect_trace_collection` to find evidence, `capture_selection` to capture the selected traces, and `prepare_dataset` to transform an exact source version. `evaluate` runs the resolved grading plan on a pinned dataset version and returns native evaluation jobs and measured scores. Include an `inspect_workload` receipt and held-out sessions for a scoped product verdict. Use `inspect_agent_trace` and `inspect_trace_evidence` to follow delegation, tool input, output and errors.

`plan.assignments` describes specialist ownership, scope and prerequisites; `plan.obligations` describes required outputs and validators. Inspect revision history using `plan_cursor=0` and `plan_history.next_cursor`. Accepted receipts, not task status alone, establish completion.

A completed specialist exposes a `handoff_read` in its predecessor or child result. Call `inspect_handoff` with the producer task ID and follow `next_read` until it is absent. Each source identifies its owner, receipt, observation time and visible outputs. For linked files, include the returned `required_readers` in the receiver's scope when authorized. These hints grant no access. Use `inspect_task_context` with the `accepted_inputs` section to check current bindings and prerequisite evidence. Output reads open the current project record, its relationships, and evidence-linked interpretations when permitted. A decision checkpoint keeps its content fingerprint and the producing job. Independent reviewers cite their own inspections for exact obligation revisions. Accepted prerequisite evidence is exposed in `shared_plan.accepted_prerequisites`. To locate a named entity of unknown type, call `read_project_records` with `query` alone and reopen a returned reference.

Discover `execute_workspace`, `inspect_workspace`, `inspect_agent_artifact`, `read_procedure` and `inspect_task_context` through the current catalogue. `execute_workspace` computes over exact authorized inputs in a network-blocked, credential-free sandbox and publishes immutable `AgentArtifact` outputs. It requires no dataset or experiment. Artifacts retain checksum, size, source references and owner action. An artifact is not itself a validated dataset version, trained checkpoint or scored evaluation. Procedures and recalled interpretations do not widen authority.

Workspace logs and artifact reads default to text. Follow `content.next_offset` and the exact `content.readback` handle for continuation; offsets count characters. Artifacts also support `view=json` with an RFC 6901 `value_path`, or explicit `view=bytes` for base64 and byte offsets. Reopening a receipt rechecks current source access and retained hashes without starting compute. Use `artifact.file.v1` for an exact file content kind and required input provenance; `artifact.retained.v1` still identifies platform record kinds.

An agent may issue independent, fully specified coordination and platform calls together. Each call has its own durable receipt; asynchronous admission or a recoverable tool error does not discard later independent calls. Calls needing earlier results belong in the next decision. Planning is incremental: ready assignments can start while the lead adds other outcomes. Preserve all requested outcomes in the shared plan. Leads retain their authorized tools while specialists work; repeated unchanged reads can suspend until new input arrives. Unadmitted work carries its current dependency reason for plan repair.

By default the lead can call the tools of enabled project specialists directly. It executes dependent steps directly and delegates independent work that benefits from separate context. The latest user direction or addressed parent feedback remains in the decision context after acknowledgement, subject to current receipt access and assignment revision. An explicit operation grant controls the available tools for the lead and limits every child. To request pinned plans without dispatching them, send an `overmind_chat` message with `deliverable=proposal`. Follow-ups keep the active task’s deliverable. A narrow delegation grant can identify built-in specialists and their permitted writes without reading private role descriptions. Discovered tools stay callable while authorized. A batch that returns fresh evidence keeps the lead active even if its final read repeats earlier evidence.

Use the catalogue’s `workspace_input` flag to identify receipts that can be staged as `action:UUID`. A saved trace page contains exactly its recorded spans. Use `inspect_receipt` to recover the rest of that page before using the source’s `next_offset` to fetch another. The `output_reader` field identifies the operation needed to open a produced artifact. A handoff requires that reader and access to the underlying sources. For example, a dataset-backed workspace artifact needs `inspect_agent_artifact` and `query_dataset_version`.

Cancelled tasks retain `result.cancellation` with the cause and control source alongside prior evidence. Objective controls identify the actor and request; automatic owner-access loss is recorded as a system cause. Repeating a control does not overwrite the first cancellation cause.
