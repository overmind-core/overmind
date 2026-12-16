# Headless orchestration tracing and qualification

A task passes when its requested outcome is independently observable. For an inventory question, compare the answer and referenced action with the project inventory. For an execution request, inspect the native job, pinned inputs and result. A terminal state alone measures lifecycle completion.

## Architecture

Overmind owns a continuing objective and a versioned plan of assignments and output obligations. Tasks are bounded decision episodes. Independent ready assignments run concurrently; dependent work requires accepted predecessor evidence. Specialists choose operations within objective authority, assignment scope and role policy. Native actions retain their own permits, source identities, request keys and deadlines; a native job may outlive its originating episode. Specialists nominate exact outputs with `validate_outputs` or `finish`. Acceptance records, including required independent review, gate downstream admission and objective completion. A successful child status or narrative alone is insufficient.

A finished task records optional unknowns in `limitations` and missing required work in `unresolved`. For a rejected operation input, the agent can send `repair_action` with changed top-level fields. The runtime loads the prior arguments from the same task, validates the complete change, and records the correction as a new action.

- The lead owns the request, specialist grants and handoffs. Tools own retrieval, transformation and execution. Send a request directly to a known specialist when routing and synthesis add no value. Compare routes on the same task before changing the default. [Anthropic on agent design](https://www.anthropic.com/research/building-effective-agents)
- Preserve the causal chain across worker boundaries. The task owns the turn, the turn owns the model call and tool action, and the delegating action identifies the child. Predecessor links describe additional dependencies. Persisting identities through dispatch and completion follows the pattern in [Hermes delegation](https://github.com/NousResearch/hermes-agent/blob/main/tools/delegate_task_tool.py). Agent, model, tool and handoff spans also appear in the [OpenAI Agents SDK tracing design](https://openai.github.io/openai-agents-python/tracing/).
- PostgreSQL holds the execution receipts. A project-scoped projection builds the live trace from those receipts. The root task UUID in hexadecimal is the trace ID. Deterministic span IDs survive duplicate delivery and process restarts. Export runs on the I/O worker, outside the execution transaction. A collector outage leaves the root eligible for retry. Reads, export and replaying a trace never dispatch agent work.
- Model-call timestamps measure the coordinator's observed call boundary. Decision usage includes the lead and managed bots. Research assignments and their actions have separate receipts. Sum of concurrent span durations is work time and can exceed elapsed wall time. An unavailable timestamp, token count or cost remains unknown. Historical traces can have fewer timed spans.

## Debug a task through MCP

1. Read the task receipt and its `trace_id`. Call `read_project_operation` with `operation=inspect_agent_trace` and `parameters={"task":"TASK_UUID"}`. A child task resolves the same tree. Page using `next_offset`. A live tree can grow between reads.
1. Start with the failed or blocked span. Follow the parent to its turn and task, and check the model response ID, context size, validation field/code, pending decision, Temporal activity or workflow execution ID. A wake measures the interval from the durable enqueue to Temporal acknowledging delivery. Time to first decision also includes worker pickup.
1. Call `query_traces` with the root `trace_id` and `all_spans=true`. Each captured span carries its redacted input and available output in `overmind.input` and `overmind.output`. For model calls these hold the messages sent and the public assistant response. For tools they hold the arguments and returned result or error. Decisions, handoffs, evaluation jobs and imports use their own execution receipts. For large values, page through `inspect_trace_evidence` using the trace ID, span ID, field and returned offset.
1. Configure `RESEARCH_TELEMETRY_CAPTURE_PAYLOADS=1` and `RESEARCH_TELEMETRY_PROJECT_ID` on the local workers for the project whose payloads you intend to retain. Credential fields and private model reasoning are removed before export. The collector retains exported payloads under the project's trace access rules. The additional operator read `inspect_agent_step` takes a run UUID and a section from `instructions`, `context`, `decision`, `arguments` and `result`.
1. The live journal works during collector outages. Admission, model calls, actions and lifecycle transitions queue automatic export. Pending work can have an input before an output exists. A point marked `.started` or `.record_created` has no measured duration. For historical repair, run `manage.py rebuild_agent_traces --project PROJECT_UUID --include-retained` in the configured capture project. It only reads retained receipts. Older records can lack original messages or timestamps.
1. Use `summarize_agent_performance` for a project window and optional ingress source. Check task outcomes, p50/p95 terminal latency, tool failures by operation, measured model usage and coverage. Use the individual trace to identify which bot, model decision or tool contributed to an outlier.

## Qualify a model release through MCP

Use `read_project_operation` with `search_inference_models` to resolve exact OpenRouter candidate IDs, listing timestamps and published input/output prices. Both the lead and its specialist can use the operation. The local inference catalog caches the provider response for up to one hour. An unavailable catalog raises an error. A search with zero matches returns an empty page.

Pin a dataset version, its content fingerprint and a grader. For a cell, `resolve_resource` returns the graph fingerprint and the separate `content_fingerprint`, plus the row count when visible. Submit an execution task through `overmind_task`. Inspect the `evaluate` action’s retained plan and standing execution grant. Its request pins the dataset version, ordered models, grading suite and row budget. Read its terminal job IDs, scores, paired sample count and coverage. If the grant restricts approved plan fingerprints, the worker checks the selected plan before dispatch. A product verdict additionally requires a verified ordinary-workload baseline, a held-out cohort with session lineage and verified serving receipts from both models.

Read `coordinator_and_bot_model_calls` and `execution_model_actions_by_state` separately in the task trace. Worker and provider wait time contributes to elapsed wall time. Candidate predictions have separate model action and evaluation receipts, so decision cost alone cannot establish total benchmark cost.

## Build and test gates

| Property           | Workload and oracle                                                                                                                                                    | Measurement                                                                                                                               |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| Correct delegation | Submit through MCP and by webhook. Compare the intended bot, role and retained result with the actual executor.                                                        | Outcome pass, handoff links, duplicate external operations                                                                                |
| Efficient routing  | Send the same inventory question to the lead and directly to the specialist against the same project snapshot. Require the source count and receipt ID in each answer. | Elapsed time, time to first decision, calls, input/output tokens, reported cost and cost coverage                                         |
| Recoverable tools  | Reject an invalid argument, accept a corrected request, then finish. Inspect both actions under their model turns.                                                     | Failed tool and field, retry count, final persisted evidence                                                                              |
| Provider failures  | Reject the context twice. Inspect each attempted request, reported usage and final blocker. Exercise the existing unknown-acknowledgement and budget tests.            | Rejections versus unknown outcomes, bounded calls, missing measurements                                                                   |
| Trace integrity    | Run the real Temporal and MCP journey. Redeliver an export. Inspect the collector using the task's trace ID.                                                           | Every completed measured interval has one span ID and the expected parent or dependency link                                              |
| Isolation          | Read another project's task or step. Disable payload capture after recording. Put a credential and a private model field inside JSON arguments.                        | Other projects cannot retrieve the evidence. Capture policy applies at read time. Neither sensitive value appears in the returned detail. |

For a routing release, freeze representative inventory, investigation, transformation, approval and execution cases with independently checked outcomes. Run repeated, paired trials on the same source versions and model configuration. Report first-attempt pass rate and consistency across repeats, p50/p95 latency, cost per verified success, blocked/unknown outcomes and measurement coverage by case family. Count failures and timeouts in the denominator. Keep human approval time visible separately. A single successful replay validates the plumbing. A performance claim requires repeated trials and sufficient coverage. [Anthropic on agent evaluations](https://www.anthropic.com/research/demystifying-evals-for-ai-agents)

## Interpreting headless task receipts

A named trigger executes under the bot saved on its subscription. An untargeted subscription admits a lead task. Inspect the occurrence, task actor and first successful source action to see which path ran. A paused subscription retains its backlog until an authorized owner resumes it.

Inspect `inspect_agent_trace.summary.deterministic_repair_history` for the first rejected action and its repeat. A specialist can return a sourced, unresolved prerequisite with `report_gap`. A repeated schema error blocks the task. Budget and deadline receipts preserve successful source action IDs. Interrupted model calls retain their separate recovery procedure.

Use `inspect_workload` to discover services and select a stage in an absolute time interval. The result distinguishes requested aliases, observed served identities, unmatched attempts, unknown requests and scan completeness. For a measured product decision, submit with `deliverable="product_verdict"`. A specialist uses `evaluate` to bind a verified single-route workload, two catalogue candidates, a held-out trace partition, a grading suite and a minimum gain to the execution approval. The verdict reports the paired measurements for that stratum or the missing evidence. Evaluation job receipts also retain the measured benchmark scores.

Independent ready assignments start together from the shared plan. Task ancestry records causality; objective and assignment revisions and native permits determine current authority. Late native receipts retain their original action identity.

`inspect_agent_execution` returns bounded identity, decisions, actions or events. Follow `next_item_offset`; continuation within an item requires its returned fingerprint. Readback never starts work. Prompt and provider payloads remain behind capture consent through `inspect_agent_step`. Native compute charges and decision usage are separate; missing coverage remains unknown.

The Data specialist can use `assemble_dataset` to delegate a preparation objective to the native Workshop. It supplies a source version and fingerprint, plus optional pinned controls. Workshop publishes to a separate dataset. With the matching grants it can find other project versions, capture original workload cases across independent sessions, and check candidate arguments against the live parser. It chooses targets and publishes the transformation through the platform validators. Inspect the originating action for the Workshop task, output versions, consumer fit and partition evidence. A preview or a prose answer alone produces no artifact. Use `prepare_dataset` when the caller already has the transformation script.

A product comparison can pin a workload receipt, held-out cell, challenger and evaluation set directly. Its protocol binds the incumbent to provider responses and each measured case to a distinct observed session. For a historical verdict, explicitly supply the frozen `prior_protocol` fingerprint on task submission. The runtime checks its paired execution evidence again. On an interrupted model turn, `reconcile` can record provider metadata for a known generation ID. Only a retained decision can drive a subsequent tool action.

### Following a specialist's evidence

Assignment `scope.decision_allowance` bounds specialist decisions under existing objective limits. A specialist can report a missing prerequisite with authorized source receipts. Related work remains distinct from the evidence establishing that prerequisite.

The native decision context carries a compact tool directory with required and optional parameter names. Exact descriptions include field constraints, enums and nested schemas. Use `describe_operation` for the full schema. An `inspect_receipt` handle identifies a successful action that the receiving agent can read. For catalogue pages, `next_receipt_offset` continues through the original captured page. The collection's `next_offset` continues the live inventory. Access is checked again on read.

When inspecting a product trace, `root_io` identifies the unique recorded root and whether it captured input and output. A null boundary can coexist with verified model calls on descendant spans. Use `trace_ids` on `capture_selection` to import an exact subset of already selected traces. A dataset-version catalogue entry carries its fingerprint. A read-only query accepts the immutable version ID alone and returns its stored fingerprint. An explicit mismatch rejects the query. A SQL result with a `projection_notice` calls for inspecting types or completeness in the frozen cell before treating its displayed text as source evidence.

For candidate evaluations, `generation_strategy="single_completion"` generates one response for each recorded input. Use it when the rubric judges the next decision. The default, `replay`, follows tool calls against recorded tool results. Inspect row degradation and scoring coverage before comparing means. The selected strategy is part of the comparison protocol.

A workload receipt can be reopened at the original observation time. For service discovery, paginate its captured service list. For a selected workload, the receipt carries the observation window, stage, baseline evidence and request count.

The task's `recovered_executions` links a failed attempt to the later successful action that produced its intended output. For Workshop preparation the output contract includes the frozen source, publication mode, name and schema. A corrected package can produce that output while keeping its own unique execution fingerprint. Unresolved attempts remain in `failed_executions`.

### Low-cost verification

Run the receipt and execution checks locally without provider spend.

```sh
uv run pytest -q tests/test_agent_platform_operations.py tests/test_agent_orchestration.py tests/test_agent_comparison.py tests/test_llms.py
make test-journeys WORKERS=1 test_args='-k headless_requests_and_triggers'
```

The integration suite uses the network provider fixture for decisions and candidate responses. It checks real project grants, collector reads, partitioned cells, approval records and evaluation scores. The headless journey exercises the MCP server, worker and workflow runtime. For a live qualification, submit a bounded request against a known local project, repeat its request key, inspect the child action IDs, then query the source independently. Record the root’s decision count and measured cost alongside its outcome.

## Discovering tools and source records

An MCP client calls `search_platform_tools` with its project ID and a query, domain or surface. Each match identifies the tool to call. An MCP entry names the wire tool. A native project read names `read_project_operation` and the operation to pass in its payload. Use `next_offset` to continue a search. A native bot uses `search_tools` with the same search parameters. It sees operations available to its current role and grant. Execution checks authority again.

Look up a returned `tool_id` for its declared input and output schemas. Native contracts also describe which fields and collections can be reopened from an action receipt. To inspect one field in a small decision context, pass a JSON Pointer as `schema_path`. Concatenate successive `schema_chunk` values using `schema_offset=next_schema_offset`, then decode the assembled JSON value. For example, a specialist authorized to publish evaluation sets can read `native:publish_evaluation_set` at `/input_schema/$defs/EvalCriterion/properties/source/description` to obtain the deterministic grader's actual Python calling convention.

`read_project_records` returns typed references and current source facts. Its input schema lists the supported kinds and readable fields under `x-readable-fields`. Pass a returned `related` reference directly as `reference` to open its source record. Look up a record with `kind` and `id`, search a named kind with `query`, or page through a kind with `offset`. Follow the reference with `resolve_resource` for relationships. Use domain readers for trace payloads, dataset rows, scores and checkpoint details. Reopening a record page rechecks visibility and reads the surviving records' current values. The action trace records the original observation. Catalogue lookups describe capabilities and cannot serve as evidence of a product outcome.

## Agent-to-agent evidence

Overmind creates revisioned assignments and output obligations through `revise_plan`. An assignment binds the specialist, scope, source receipts and prerequisites. Specialists nominate exact action outputs for validation and send typed feedback when a dependency or premise changes. Completion requires accepted evidence for the required obligations. A child receives the operation and action ID for each accessible shared source in `shared_sources`; every lookup rechecks current authority.

Native decisions use `kind: "invoke"`, a selected `call.operation`, and typed `call.parameters`. Coordination decisions use their matching `kind` and fields. The runtime retains the exact provider schema, native schema and instructions before the call. Recovery decodes against those retained schemas, then checks current authority and operation contracts before dispatch. Dynamic JSON maps use unique key/value entries in the provider format and become ordinary objects before domain validation. Workers read the validated parameter object retained on the action.

Discovery and owned output obligations select the available native schemas. The four latest distinct, authorized exact lookups remain selected across intervening reads. Every action records the objective, assignment, authority revision and decision contract used at dispatch. An unrelated catalogue addition does not invalidate an admitted selection.

On `finish`, supply `evidence_actions` to cite selected source reads or retained operation outputs. An omitted list uses the eligible local action history. Required operations, saved artifacts and executions are verified separately. Reopening a receipt preserves the ID of the originating operation for citation. A successful intermediary can relay a cited source to its parent. An uncited grandchild action stays outside that grant. Both a UUID and its `action:UUID` form identify the same source.

On `report_gap`, a successful authorized source read must establish the missing prerequisite. A delegate action identifies related work. A tool lookup describes what the runtime can do. Three identical tool lookups exhaust progress with no domain evidence.

Large successful handoffs reserve space for source citations before shortening the summary. Saved record pages recheck current visibility, including through inspection receipts. Saved SQL query rows and per-case evaluation scores recheck access to the pinned cell. A receiving agent whose grant cannot support a child’s free-text conclusion gets an unavailable result. A repair supplies the complete typed input under the retained correction allowance. Malformed provider responses produce no action; a bounded correction receives the validation failure.

The Console’s Agent runs page lists individual tasks across chat, direct requests, triggers and delegation. Duration measures admission to completion. Cost covers the task’s own reported decision calls. Missing or incomplete charges are displayed as unknown. Each run links to its root trace. Home chat associates tool calls and delegated tasks with their originating request. Expand a call to inspect its current receipt or its captured span input. Sidebar agent activity and run history use project-scoped summary reads. These views introduce no new MCP operations.

Tool spans for training, checkpoint comparison and evaluation carry `native_records` for work admitted under that action's project and request key. Page `inspect_agent_trace` through its final cursor to collect them across descendants. `summary.attributed_compute` reports posted provider charges for those records in USD. Missing charges stay unknown, and decision costs are reported separately. A checkpoint comparison earns a completed execution receipt only with scored matching pairs across the frozen final suite.

### Reading large cells and unavailable sources

A bounded SQL read returns complete rows until it reaches the receipt byte limit. If the first row alone exceeds that limit, the receipt identifies the omitted fields and retains their encoded sizes. Read a nested field or a bounded slice from the same version to recover the value. Use an explicit order and offset to continue through rows.

The task trace summary counts model calls by their loaded tool catalogue fingerprint across every page and delegated task. Historical calls without a fingerprint appear under `unknown`. Compare this count with the expected catalogue before attributing a replay to a release.

A failed collector read carries `source_read_failed` and a `retryable` flag on both MCP and native tool receipts. Known read operations retry a transient transport or server error once on the same page. Rate limits return immediately so callers can back off. Ordinary collector mutations make a single attempt. Requested imports use a stable collector-owned publication receipt, so a retry reconciles the same publication rather than creating another effect.

### Verifying an evaluation

A score page identifies the native run, frozen dataset and criteria, comparison group, and output mode. A generated case includes the requested route and provider-reported model identities when captured. Recorded and caller-supplied outputs retain their origin mode. A missing provider identity stays unknown. Pass the returned record reference to the project record reader for the owning run.

### Verifying asynchronous outcomes

A whole-service `inspect_workload` read includes a sample of completions from linked assignments, filtered by completion time in the selected interval. Follow the sampled completion’s read descriptor, including its completion UUID, to reopen exactly that request. Use `inspect_trace_evidence` with `field=request_outcomes` for request completions on research assignments linked to a trace. Follow `next_request_offset` to the last page. Each entry links a request opening to its completed finish action on the same assignment and supplies both timestamps. An assignment can handle several requests or later become blocked. Use the request outcome as evidence of delivery. Grade recorded replies with a pinned criterion. Supply reference answers when the criterion requires them.

For asynchronous research assignments, the workload summary lists linked request completions. Read a trace with `inspect_trace_evidence(field="request_outcomes")` to retrieve the opening instructions and the response recorded by its lead at completion. Pass the read action ID to `capture_selection` and supply additional page receipts to join the same capture. Each saved row identifies its trace, request event and completion action. The outcome and delivery columns describe the recorded execution. Quality scores require a separate evaluation. The import rechecks source visibility before publication. If its worker fails after admission and before claiming the import, reconciliation retries the same receipt within its existing attempt limit.

A saved trace selection opens through `inspect_trace_collection` with its original filters. Optional service and signal filters narrow it. Mixed memberships identify their count and return up to ten examples. A project reader can reopen a completed task’s selection. Active bots use their existing task grants.

A gap report needs a successful source read. A saved output or delegation cited alongside it is retained as related work. These references do not establish the missing prerequisite by themselves.

### Decision budgets and repeated reads

A decision counts against the shared root ceiling even when a tool returns unchanged evidence. Reads compare their validated request and result with the last matching request in the same task and instruction version. A new page or changed result counts as fresh evidence. When the latest read is a revisit and three of the last six successful, uninterrupted reads revisited unchanged evidence, the next decision receives recovery feedback and up to two currently accessible source receipts. If it again obtains unchanged evidence, the runtime returns a partial `no_new_evidence` result and wakes the parent. An exact tool lookup keeps its input schema in the next decision packet when it fits. Compressed packets retain invocation fields and a path to the full schema. Three consecutive identical reads retain the earlier stop. Both checks defer to pending child or native work. An automatic stop certifies no artifact, execution or missing product prerequisite.

A partial specialist handoff includes the actions that produced durable outputs. The parent can cite a producing action to adopt its verified artifact or execution. Its own decision packet lists completed work and its originating action IDs. The runtime rechecks access before returning or adopting these references.
