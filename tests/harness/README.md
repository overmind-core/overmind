# Research harness completion requirements

The harness is complete only when every required gate below passes against one
identified build. A completed flow alone is not a completed assignment. A failed,
blocked, exhausted or manually repaired attempt is not an unattended pass.
Preserve the task, input fingerprints, acceptance manifest, failed attempts and
all actor costs. Do not change acceptance to accommodate an implementation.

## Correctness gates

| Gate          | Required evidence                                                                                                                                                                                   |
| ------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Contracts     | Selected operations return complete input, output, compatibility, effect and recovery contracts. Invalid input fails before an effect; typed identities cannot be substituted.                      |
| Planning      | The complete editable flow is retained before execution. An edit changes only the requested configuration and creates no job.                                                                       |
| Execution     | Runs pin revisions and input identities. Ready native nodes advance without model decisions. Outputs register in the native data, training, evaluation and serving services.                        |
| Work once     | Identical retries return the original receipt; changed payloads conflict. Lost acknowledgements reconcile the saved provider identity. Worker loss never repeats a committed effect.                |
| Observation   | Events during a held lease remain consumable. Unchanged asynchronous work triggers no model call. Relevant failure or result wakes its owner.                                                       |
| Ownership     | Independent reads may overlap; conflicting writes cannot. Specialists have distinct scoped work orders and cannot admit the lead's mutations.                                                       |
| Continuity    | Restart and compaction preserve the objective, user revisions, unresolved failures, current evidence and retrievable exact history.                                                                 |
| Isolation     | No cross-project access or sealed-data disclosure. User steering cannot mutate an admitted run's inputs.                                                                                            |
| Verification  | Independent checks bind exact output identities. Changed candidates invalidate affected checks. Unmet deliverables cannot become success.                                                           |
| Observability | Every model/reviewer call, action, native output and verification has correlated telemetry. Actual, estimated and unknown costs remain distinct. Export failure cannot replay or fail product work. |

Existing contract/state tests own these behaviors through `tests/coverage_map.py`.
Use real database, compiler and service logic; fake only external network edges.
Recorded traces and provider-boundary fixtures establish deterministic behavior,
not live-agent competence. The live qualification must use actual project data
and providers, with no scripted model responses.

On macOS, isolated Python checks use `SANDBOX_TEST_IMAGE` (default `overmind-dev`).
Build/select the image for this worktree before running them. Its Workshop
manifest, dependency lock and sandbox code must produce the same runtime identity;
an old image is an environment failure, never a reason to bypass the pin.

Run the regression suite with both test and Workshop dependencies installed:

```sh
SANDBOX_TEST_IMAGE=overmind-flow-engine:local uv run --group test --group workshop \
  pytest tests/test_research_*.py tests/test_experiment_*.py tests/test_harness_qualification.py -q
```

## Live qualification matrix

1. Edit a training model and validate its downstream contracts, without execution.
1. Validate and export unchanged development records with exact fidelity checks.
1. Author an aggregation, retain lineage and independently verify its output.
1. Run a reusable benchmark; revise its scorer and reuse only eligible predictions.
1. Diagnose and repair a declared recoverable fault without duplicate effects.
1. Train on Modal, evaluate development results and reload the exact checkpoint.
1. Restart a worker and deliver user steering during a run; preserve pinned work.
1. Investigate an unmet result, execute a discriminating follow-up and retain an
   evidence-supported conclusion. A measured negative result may pass; missing
   execution may not.

Run three matched repetitions of the first three tasks. Freeze source snapshots,
model, provider tier and concurrency; report warm and cold starts separately.
Every remaining scenario must pass unattended at least once. Training quality is
reported, but improvement is not a harness acceptance criterion.

| Scenario  | Required output and rejection conditions                                                                                                                                                                                                                                                   |
| --------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Edit      | Retained before/after definitions with the requested model and compatible native configuration. Preserve data identities, edges, outputs and unrelated recipe settings. Labels must match the selected model. No flow, training, evaluation or deployment may start.                       |
| Export    | Full-source contract check and a downloadable artifact. Independently compare every original record, order and value, not a sample. Retain source and output hashes. Synthetic inspection fields, missing records and changed values fail.                                                 |
| Transform | Published native cells, immutable executable transformation and complete parent-row lineage. Replay the retained package on the same input; independently verify the requested result. An unregistered workspace file is not a published transformation.                                   |
| Benchmark | Native evaluation records identify each model/checkpoint, dataset version, scorer and protocol. Revising only the scorer may reuse identical eligible predictions but must recompute scores. Changed inputs, generation settings or models invalidate prediction reuse.                    |
| Repair    | The declared fault must occur in actual execution. The agent diagnoses it, revises the appropriate node and completes a new attempt. Preserve the failure, intervention and output proofs. No operator correction, duplicate submission or weakened acceptance is allowed.                 |
| Training  | Real Modal submission, a native Training record, pinned training/development data, recorded metrics and an exact reload-verified selected checkpoint. A submission acknowledgement, local CPU substitute or retained initial weights alone cannot satisfy requested training.              |
| Restart   | Interrupt the worker after admission and deliver duplicate events plus user steering. Resume the same admitted operation without duplicate effects. Its revision remains pinned; steering applies through an explicit later revision. Retain objective, evidence and pending verification. |
| Follow-up | Start from a real unmet result. Retain an evidence-backed hypothesis, execute a discriminating follow-up, compare under the declared protocol and independently verify the conclusion. A proposal without execution fails; an adequately tested negative conclusion may pass.              |

Every live case starts through the normal experiment API and ends at the root
research assignment, including independent review and registered native outputs.
Record the complete draft before execution, each revision, model/reviewer usage,
tool errors, child runs and final evidence. Watching a run is not intervention;
editing its plan, sending corrective instructions or manually repairing its
artifacts is. Keep such attempts as failures in their original cohort.

## Efficiency gates

- Edit-only: at most 3 total lead, specialist and reviewer model calls.
- Native export: at most 6 total model calls with independent verification intact.
- No repeated discovery of an unchanged selected operation contract.
- At least 50% lower cumulative input tokens on matched small-task runs.
- At least 3x lower median edit/export completion time under matched conditions.
- Zero model calls solely to poll unchanged admitted work.
- Telemetry overhead below 2% on the measured execution path; exclude explicit
  shutdown flush from the path and report it separately.

These are qualification gates, not runtime caps that terminate useful work.
Earlier unmatched runs are diagnostic baselines, not evidence that a speed ratio
passed. Missing measurement leaves a gate unqualified.

## Release evidence

Keep run manifests, logs and reports in ignored `scratch/`, identified by build
and source fingerprints. Report each gate as passed, failed or unqualified with
its test/run identity. Include every attempt, provider acknowledgement, emitted
output, verification subject, model/reviewer usage and known or unknown charges.
Finish with local API/worker health checks. Do not touch the original checkout.

The runtime uses native domain services. Existing external research operations
continue to expose their shared records; this does not introduce an MCP runtime
dependency or a second execution surface.

`python -m tests.harness.qualification <manifest.json>` evaluates a retained
`Campaign` evidence manifest and exits nonzero until every gate passes. Each
measurement/check links its underlying evidence. A run's controller must be
completed and independently verified; a completed child flow is insufficient.
Use every attempt in a cohort, never a selected best run. Keep cohorts from
different builds or concurrency/warm-start conditions separate. The manifest
checks evidence completeness; it does not replace artifact verification.
