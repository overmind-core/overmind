---
name: data-workshop
description: Data Workshop internals — source landing and OCR, immutable dataset pipelines and runs, lineage-bound external imports, version inspection, consumer pinning and the Workshop canvas. Use when changing these services, their Console screens or their MCP contracts.
---

# Data Workshop

The Workshop agent and external coding agents do the interpretation; the platform does the execution. A Workshop task is one loop on the platform (`workshop_agent/agent.py`): each turn is one streamed model request and the one tool call it asks for. It uses no MCP and no browser. The platform stores evidence and runs explicit, deterministic operations. Landing never diagnoses or generates examples. There is no mutable cell or replay endpoint; old conversations and provider receipts are archived in `DatasetHistory`, and historical cell scripts, reviews and frames stay readable.

The agent's tools: `prepare` (a transform spec; the platform compiles, runs and checks it, and cuts a partition when asked), `python` (the task's sandbox), `contract` (a consumer's rows and how a package is built, or how a presentation is written; read on demand, never sent up front), `publish_package` (a package ZIP from the sandbox, previewed or published through `workbench.submit`), `read_rows`, `present` and `finish`. The first request carries the objective, the pinned source with its stored profile (`column_profile.of`) and three sample rows, any preparation already published from it with its spec, and the conversation so far, so a spec can be written without a read.

`workshop_agent/sandbox.py` starts one network-blocked Modal sandbox per task on the first `python`, `publish_package` or `present` call, and ends it when the task settles. It holds a Python kernel (`agent_runtime/session.py`, shared with the Research workspace), the pinned inputs under `/workspace/inputs`, read-only, and the task's working files. Nothing in it reaches the platform or a provider. A sandbox whose creation was sent and never confirmed is found by its name, never created twice. An absent lookup is not proof of termination. Creation is claimed under the task lock; late acknowledgements cannot overwrite a different workspace generation or its confirmed exit. Kernel memory and working files do not outlive the task: what a task keeps is what it published. Manual interrupts retain an execution-specific request with a ten-second acknowledgement bound; retries do not extend it or signal another execution. Only a real kernel reply plus idle confirms completion. Missing acknowledgement leaves the session unknown and fenced until explicit reset; code is never replayed to recover a reply.

Every publication is a retained package run by the interactive worker in the platform sandbox, the same path REST and MCP pipelines take: the agent waits for the queued run. There is no in-workspace replay and no second copy of the output to compare.

Experiment chat delegates requested data editing through `workshop` and wires verified published cells into its flow; it cannot retain, save or run transformation pipelines directly. Follow-on delegations from published partitions or views stay in the original Workshop. Its canvas retains linked publications and downstream iterations; the experiment shows only consumed cells. Its active delegation opens that Workshop tab once so the activity is visible. Package publication for a consumer with a different intent uses a separate dataset and preserves the source dataset's intent and active version. External coding agents retain their native pipeline-authoring tools. Adaptive Research delegates through its `workshop` tool what a transform spec cannot state; a flow's `transform` stage takes a spec directly (`prepare_dataset`). The handoff pins an approved source cell and carries the request and downstream consumer context. Follow-up attachments are checked against that retained grant before they are frozen or written to the conversation. Research can delegate any published source in its project, including final splits. Retries reuse the task; publications join research evidence and downstream source admission, and stopping the assignment cancels its Workshop tasks. Workshop state changes wake the owning assignment. Public MCP exposes the same tasks through its inspect and control tools.

## Preparation lifecycle

`lifecycle.start` admits a task and opens its `DatasetPreparation`. A dataset created with `prepare` (REST; the New dataset dialog sends it when an intent or a brief is given) starts its first task by itself: the transaction that publishes the source enqueues `prepare_landed`, which sends the intent and brief as the chat's first message. It starts nothing when the dataset already has a task or its project has no credits. Each half of a split gets its own task, and a source that replaces one that failed to land keeps the request. `manage.py workshop_agent_worker` looks every 0.5 s for a task that has no run (`dispatched_at` is null) and starts `WorkshopTaskWorkflow` (`workflows/workshop.py`, task queue `overmind-workshop-agent`): one `supervise_run` activity that works the task until it settles or is paused, and `fence_run` when that activity fails three times. Pause, resume, cancel and a reply to a blocked task clear `dispatched_at` and increment `dispatch_generation`. The dispatcher acknowledges only the captured generation, so a newer control cannot be erased by an older acknowledgement; ordinary task progress does not trigger another dispatch. A run still in hand reads the command itself. Finishing first retains a settlement intent and confirms provider exit before changing the task's terminal state. Unknown creation or termination keeps that intent pending; the workflow retries through durable timers. The dispatcher also revisits old terminal/paused tasks with unresolved workspace receipts. Cancellation, final qualification and a trigger's unattended slot remain blocked by those receipts.

The task's first action (sequence 0) pins its source: the cell Research admitted, else the dataset's active version, stepped back to the version it was prepared from when the platform itself wrote it from a spec. A change to a published preparation is a changed spec over the same raw version.

`model_stream.ModelStream.complete` sends a model request again when the provider fails for now (a lost or unfinished stream, 408, 409, 429 or 5xx): five attempts with waits of 2, 5, 10 and 20 s, at most two that ran to the 150 s deadline, cancellable between attempts. Attempts are counted on the action's receipt before they are sent, so the bound holds across workers. An attempt that neither completed nor was refused outright sets `usage_known` false, and `lifecycle.describe` then reports `used_tokens` as unknown. When every attempt fails the action is `unknown` and the task ends `blocked`; continuing it asks again as a new turn. Model calls use the configured `LLM_PROVIDER` Responses endpoint with full retained context, including encrypted reasoning; provider keys stay in the backend. The provider's reasoning summary is shown as `thinking` messages and kept out of later tasks' history.

A task ends `completed` (a publication, or an answer), `blocked` (it asked the user, its provider did not answer, or it was fenced) or `cancelled`. `complete` without a publication is refused to the model. A blocked task keeps its preparation open as `paused`: the user's next message, or resume, continues the same task and transcript. A message sent to a completed or cancelled task starts a new task, which is given the earlier conversation. A message that arrives while the final reply is being written is answered before the task ends (`agent.settle` checks the inbox under the project lock that `conversation.send` takes). Completion retains the primary dataset cells and partition members in the task result; the preparation record stores only its own primary cells. Tasks have no token budget; `max_steps=0` means no action limit, and a task stops after 60 turns.

## Map

| Path                                                                                      | Owns                                                                                                               |
| ----------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| `services/datasets/dispatch.py`                                                           | Create, split and attach sources                                                                                   |
| `services/datasets/land.py`, `imports.py`, `admission.py`                                 | Reading and publishing rows; the states of a `DatasetImport`; which one starts next                                |
| `services/datasets/transfers.py`                                                          | CLI `DatasetTransfer` receipts                                                                                     |
| `services/datasets/workbench.py`                                                          | Shared REST/MCP pipeline, import and publication lifecycle (`api/workbench.py`, `mcp/tools_workbench.py` adapt it) |
| `models/dataset_pipeline.py`                                                              | Immutable `DatasetPipeline` revisions and `DatasetPipelineRun` receipts                                            |
| `services/datasets/pipeline_run.py`                                                       | One run from claim to publication (`execute`); `Attempt` holds its lease, stages, receipts and scratch             |
| `pipeline_execution.py`                                                                   | Row rules of a step: input merge and contract, lineage carry, count and consumer checks                            |
| `pipeline_packages.py`, `pipeline_runner.py`, `pipeline_graph.py`, `pipeline_bindings.py` | Retained packages, sandbox requests, row batching, the `flow` graph, explicitly enabled bindings                   |
| `services/datasets/versions.py`, `use.py`                                                 | Version resolution; consumer checks and pinning                                                                    |
| `services/datasets/preparation.py`                                                        | The source-to-output graph shared by the Console and MCP                                                           |
| `sandbox/documents/`                                                                      | Document parsing and OCR in the isolated `sandbox` service                                                         |
| `tasks/datasets.py`                                                                       | Landing and pipeline execution; each run's job hands it back when its worker is lost                               |

## Sources and landing

- A dataset may start from a written `brief` with no source or capability. Intent is explicit (`train` with `train_format` `sft` or `decision`, or `eval`) and otherwise stays pending; when no capability is given, REST and MCP landing assign the top-ranked capability if its score is above zero; CLI transfers never infer one.
- The first source attaches to the draft; later uploads append versions. Original bytes, extraction metadata and row evidence are retained.
- CLI uploads use `DatasetTransfer`: a project request key binds SHA-256, byte count and destination. Up to 100 ordered files and 2 GiB per transfer; file order is part of identity; one transfer has one receipt, each dataset it lands gets one source cell, and an added batch becomes one version.
- A new dataset from several files lands one dataset per set of column names (`land._group`: ignoring case and order; value types do not split a set), the first set in the named dataset and the others in datasets saved at publication (`imports._column_groups`). Every landed dataset's `source_spec.column_groups` lists them; the Home composer attaches each landed version to the request. A split or an added batch needs one set of columns.
- XLSX (`spreadsheets.py`, openpyxl read-only) lands one dataset per sheet. The first nonempty row is the header; formulas stay source text, dates become ISO text, durations seconds; `_overmind_evidence` names the sheet, row and typed cells. 100 MiB per workbook and 512 MiB expanded; `.xlsx.gz` is refused. Repeat the identical command after an interruption. `get_job(kind=dataset_transfer)` reads byte and publication state; `dataset_run` reports landing. An explicit `--json-rows-field` selects a top-level JSON row array and is recorded.
- Local upload, export and checkpoint download authenticate separately from MCP. Without an explicit or repository key they use the address-bound account connection at `$XDG_CONFIG_HOME/overmind/connection.toml` (mode `0600`); repository keys are endpoint-bound too. `overmind connection check --project-id PROJECT --json` verifies MCP and transfer access from the invoking environment; MCP connectivity alone is not readiness. Verify the installed CLI from the workspace and from a repository-free directory.
- Confirmed permission denial uses the host's scoped approval. Missing credentials and transfer errors never authorize a browser fallback or an automatic sandbox-policy change.
- Landing admission is one import per project, least-recent-project first, up to the number of landing processes (backend-architecture `references/jobs.md`). `DatasetImport` is one row per source, from request to rows. Its state goes queued, admitted, running, then complete, blocked or cancelled, and `admission.dispatch` gives it the one owner that every later write names. `imports.recover` puts a first import whose worker or document parser stopped back in line under a new owner, up to `imports.MAX_ATTEMPTS` in total; other failures need explicit `resume_dataset_import`. Every later source is an `attachment` row, which is never retried: the user attaches the source again. Locks go datasets first, then the import; a publication locks only the datasets, so its heartbeat continues.
- Trace sources pin `preferred_capability_id`. A unique matching invocation scopes I/O, transcript, usage and score; repeated invocations fail before publication; unmatched traces keep whole-trace evidence. Missing wrapper I/O stays missing and never borrows tool arguments.

## Documents and OCR

- Parsing runs in the `sandbox` service without app credentials, media mounts or outbound network. Landing streams bytes and progress; missing parser configuration fails closed; there is no in-process fallback.
- PDF pages the primary parser misses are recovered through PDFium before OCR. `native_text_recovery` records engine, pages and counts; encoding artifacts are flagged, never corrected.
- OCR is local Tesseract, English by default, with explicit languages through `update_dataset(ocr_languages=[...])` on a draft before upload. Completed pages are cached per project for 30 days, keyed by document, language policy, engine and parser settings.
- Limits (100 MiB per document, 2,000 PDF pages) are discoverable at `overmind://dataset-upload` and enforced before extraction.

## Pipelines

- New revisions need a retained Python package with agent-authored stages; inline operations are rejected (`pipeline_package_required`). Package-free historical revisions are read-only.
- Revisions are immutable and numbered per project family; `derived_from` starts a separate attributed family. Revision keys are project-scoped; run keys are per dataset.
- Packages run only in the isolated sandbox through interactive workers: separate UIDs, no network, credentials, media mounts or Docker socket, measured memory admission. Each run also confines itself (`sandbox/kernel.py:confine`): a script reads only its own scratch folder and the libraries, sees no other run's processes and opens no network socket. Registration and validation never execute code. Process exit status, not a script-written file, establishes completion.
- Steps declare `id` and `input`; `inputs` concatenates disjoint earlier branches in order and rejects overlapping `source_row` identities. It is not a relational join. `flow` (`pipeline_graph.py`) returns `nodes`, `edges` (each with its `condition`), `terminal_steps` and `unconsumed_steps`. Script conditions cite `expression` and `line` and never execute as expressions.
- A successful run publishes all step cells atomically. Preview publishes nothing. `min_rows`/`max_rows` apply at publication and show as deferred in previews; row preservation, schema and lineage checks apply in both. Run receipts expose queue age, a polling interval, terminal time and structured failed checks. Runner heartbeats continue through validation and publication without advancing measured progress.
- Cells carry receipt-backed `transformation` attribution (run, revision, package checksum, entrypoint). External imports and unrecorded history never claim platform execution. Every retained package file is inspectable with checksum-verified pagination.
- Recovery is lease expiry: a heartbeat renews a running run's five-minute lease while the worker lives, and the run's job (`execute_pipeline`) calls `workbench.settle_lost`, which hands a run past its lease back to the queue under a new attempt (`workbench.hand_off`; a sandbox lost mid-step does the same), at most twice, then fails it. Scripts change nothing outside the run and only the attempt holding the run publishes, so a run never publishes twice or partially.
- Failure or cancellation leaves source and consumer versions unchanged. Cancellation prevents publication; it does not claim to stop a running calculation.
- A step is one sandbox request. `batch_rows` (1–100,000) runs a row-independent script once per batch, each in a fresh process, one after another under one memory reservation (`sandbox/execute.py`); global sorting, grouping, splitting and deduplication must not batch. The worker streams the stored Parquet; the sandbox writes JSONL for the script unless the step declares `io: parquet`. A full sandbox makes the request wait inside the run lease.
- `packages.runtime_id()` hashes only what a script observes (the I/O contract, the interpreter, `uv.lock`, `package_child.py`, `kernel.py`). Changing the sandbox server leaves saved packages runnable.
- Bindings start paused, pin a revision, and rebuild full source snapshots; checkpoint and cells commit together.
- Keep each step's logic in its visible entrypoint; helpers hold reusable utilities, not an opaque dispatcher. Change a recipe through a new revision and run; never rewrite historical scripts.
- `save_dataset_pipeline(dataset=..., package=...)` associates the script with the dataset's preparation; retrying an older request never resets a newer association.
- Corrections update the same family and run against the original source; the clean process replaces the displayed cells. There is no repair history or restore view.

## External imports

External results arrive inline (at most 2,000 rows or 4 MiB) or as a project-scoped artifact cell. Every row keeps `source_row` or declares all parents in `_overmind_parent_rows`; publication validates every parent (`pipeline_execution.carry`). External runs are recorded as `external_attributed`, and their cells' `transformation.execution` is `external_import`. Never promote source references or supplied review flags into proof of semantic correctness.

## Storage and queries

- Frames are Parquet at `MEDIA_ROOT/datasets/<dataset>/cells/<cell>.parquet`. Cell IDs bind versions; version labels are derived. Source identity is `source_row`, not display position.
- Lineage lives in a key file beside each frame (`<cell>.keys.parquet`, `lineage.py`): every row's `source_row` and its contamination keys, its own and its parents'. Leakage counts, partitions and validation splits read it; key strings must stay byte-identical across releases. Frames written before key files carry lineage in `_overmind_provenance`, and their key file is derived from it on first read. Document rows keep page regions and extraction method in `_overmind_evidence`.
- A frame is measured once, in one pass (`measure.describe_frame`): format fit for SFT training, decision training and evaluation, the training stats, the analytics checks, column null rates and examples, and the key file. A dataset's intent is train (with `train_format` sft or decision), eval, or pending; publication sets it from a declared final consumer when it is pending.
- A column becomes JSON when it mixes kinds, holds an integer outside signed 64-bit range, or mixes floats with an integer a float cannot represent exactly (`store.py`). Shared pandas readers must not coerce these values again.
- `query_dataset` caps output at 100 rows and 32 KiB and returns `query_result_too_large` without clipping; a configurable ten-second deadline returns `query_timeout`. Redis admission bounds MCP SQL globally and per project; busy admission returns a retryable error with the cell and retry delay.
- `overmind dataset export --source SHA256` downloads retained originals with byte verification.

## Checks and consumers

- The platform measures format. Semantic quality stays unmeasured without attributable evidence; technical compatibility is not semantic correctness. Do not add a universal quality gate.
- Preserve probability targets, option order, weights, duplicates, blank states and declared groups. Never argmax soft targets or invent distributions from means. Decision recipes publish a typed `decision` with tied maxima and supervision metadata.
- The native agent declares target meaning per family from evidence in retained code and output metadata; unknown meaning stays unknown. Analytics keep declared supervision metadata.
- Publication measures analytics on the full rows, bound to the exact fingerprint and rule version. They are advisory; `explore_dataset` backfills older cells, and reads never scan.
- Two leakage checks are warnings that never block publication: one JSON input field gives the observed label on 99% of the rows that share its value with at least four others, when those rows are half the family (`leakage.input_determines_label`; an input with more than 1,000 distinct values is not assessed), and an input's text holds a word of the row's own label and none of another's on 98% of at least 50 rows (`leakage.label_in_input`).
- Raw tables have no inferred feature or target mapping; column names such as `label` or `score` never select columns.
- Column contracts use `object` for a nested decision. A final step's `consumer` (`decision_train`, `decision_eval`, `chat_train`, `model_eval`) validates targets in preview and publication.
- `use.check` verifies technical fit; `use.use` and `use.freeze` pin exact cells inside the consumer transaction.
- The native agent inspects the named capability and verifies published output before it calls preparation complete. Format readiness does not establish task suitability.

## Live updates

The dataset page holds one stream, `GET /api/datasets/{id}/events/`. It carries signals only: `connected` with the dataset's `updated_at`, the `land_*` progress of its source, and `dataset_changed`.

## Console canvas

The landing page is the project dataset table; a row opens its cells on a flow canvas. Data comes in on Home, where files with no message land in a new experiment without an agent turn. Cells stay full-size at scale 1; zoom and Fit view change only the camera. Steps run downward and sibling branches share a horizontal layer. The layered layout owns every position and reruns when a cell's height changes, so cells are not draggable. The folder button opens project-scoped dataset navigation. The active version's footer holds Intent and the Capability switch, ranked by `capability_rank`. There is no funding control, cell search or cell-selector strip.

The inventory columns are Name, Role, Capability, Datapoints, Source and Updated
(`components/datasets/datasets-table.tsx`); every value is one chip shape or an em dash.
Current work (`list_activity.current_work`) shows beside the name only while busy or
failed: upload bytes, landing rows written then measured, and a run's stage with the
sandbox's counted batches or rows written and measured; anything else stays
indeterminate. Role is the intent (Train · SFT, Train · Decision, Train, Eval); its tooltip
names the uses that completed partitions or recorded consumers made (`roles`). With no
intent, a used dataset (often a split's source) shows its uses, with the training
member's format ("Train · SFT + Eval"). Datapoints are compact above 10,000. Source is one chip for
files (first name and `+N`), pasted rows, inline rows, traces, LLM calls, a derived version
or a split.

The Console inventory groups datasets by `workspace_id`, resolved from completed
partition and exploration lineage. One source workspace row combines output roles
and active work; output datasets retain their identities and detail URLs. Counts
and filters operate on grouped workspace rows. MCP keeps individual output records
for exact consumer selection; workspace grouping is Console presentation.
