# Evaluation

## Runs

An `EvalRun` scores one target (`mode` `recorded` or `generate`) over one pinned dataset cell with a frozen `matrix` (`runs.freeze_matrix`: the eval set's rows, else every enabled row for the capability). Creating several `targets` makes one run per target under a shared `group`; REST creation allows at most one `is_baseline` and takes an optional project-scoped `request_key`: an identical retry returns the same group, a changed request conflicts; MCP `run_evaluation` uses the catalog mutation receipt. Training groups can mark several baselines, and `baseline_of` takes the newest completed one. Startup commits the running state and the complete row inventory atomically before admission; model warm-up stays outside that transaction.

- `innermind/runs.py` owns the lifecycle (create, launch, generate, score, aggregate, finish, cancel, relaunch, reap). `generation.py` and `replay.py` produce outputs. A `provided` run cannot relaunch.
- `dataset.DatasetRowProcessor` scores rows with the live span evaluators. `scoring.settle` saves each `EvalScore(source_type=dataset_row)` and the row's `score_state` as it is written, only while the scorer's token holds the run's scoring lease (`scoring_expires_at`, renewed every 30 s). `reap_stalled` hands a run whose scorer went silent to a new scorer, which skips settled rows, and fails it after three lost scorers; a pending run whose start message was lost is sent again, then failed.
- Supplied predictions bind the exact cell, dataset and project. Posting identical finite JSON outputs and trace identities is idempotent across PostgreSQL numeric normalization; changed predictions or additions after startup conflict. Missing selected predictions remain degraded rows in the denominator. Aggregate trust requires complete scored-row coverage without row or scorer errors. Scoring persists after the gather; durable per-row scorer resume is not implemented.
- A row stands for the capability's answer: it takes every frozen row whose `span_type` is blank or `llm_call`, whatever its `span_name`. `tool_call`, `retrieval` and `workflow` rows stay live-only.
- A training job reuses its first run's matrix for its later evaluations.
- `comparison.compare` pairs the latest score per row that both runs scored into wins, losses and ties (`EPSILON` 0.005), and labels per-metric and overall means improved, regressed or unchanged; added and removed mark a metric present in only one run. It also reports trust.
- Replayed rows snapshot the runner's initial request (`replay.RunResult.request`). A token-limited generation keeps its partial answer and usage, is marked degraded, and is excluded from trusted scores rather than scored as zero.

## Judges and context estimates

- `EvalRun.judge_model` freezes the explanation judge; blank uses the `EVAL_EXPLANATION` registry default. It never changes Jev. Existing runs reject judge changes. Training's `eval_judge_model` overrides it for that job's runs, and baseline sharing requires the same judge selection.
- `innermind/context.py` supplies advisory context estimates for generate targets and the judge, including reserved output (REST `POST /api/eval-runs/context-check/`, run detail, MCP readiness). Warnings never change `ready`, gate launch or remove a candidate. Unknown limits stay unverified; unknown prices are null.
- The Console creates standalone runs (`CreateRunDialog`, with judge model and context preview), relaunches and deletes runs, and creates and deletes matrix rows. Training setup carries its own judge selector and advisory warnings: selectors are tinted only for estimated overflows, undersized options stay selectable, and Start opens a short risk summary with Start anyway. Unverified and pending checks stay neutral. Nothing blocks launch or changes a model automatically.

## Training evaluations and benchmark selection

Training has four persisted choices: `eval_model_before` and `eval_model_after` (untouched base, then the trained deployment; on by default) and `eval_incumbent_before` and `eval_incumbent_after` (opt-in). An eval dataset and an eval set with at least one enabled row are required only when at least one choice is on. MCP turns `eval_model_before` and `eval_model_after` off by default for native decision cells.

- The benchmark model is a ready trained model or null for the codebase incumbent. A job snapshots it as `baseline_model`; it never changes `active_model` or serving. The capability default is `benchmark_model` (MCP `set_benchmark_model`).
- Every evaluation of a job uses all rows of the same pinned eval cell and the same frozen matrix, in one run group. There is no row cap or sampling.
- Chat-training setup can pin extra benchmark models for the same eval set and dataset; with benchmarking on, they and the selected training bases are scored before training.
- Baseline evaluations run alongside GPU training and never gate it. After-evaluations start when training finishes.
- Foundation entries in `models.json` carry a nullable `openrouter_id`. The resolver matches that mapping, then exact model or checkpoint identities, never fuzzy names or another size. Catalogues expose `openrouter_status`: `available`, `not_listed` or `catalog_unavailable`. A started evaluation or unresolved deployment keeps its route.
- Training jobs and eval sets may have no capability. Unassigned eval sets are project-scoped and cannot be activated.

API modules: `api/eval_views.py`, `api/signal_views.py`.

Benchmark participants are OpenRouter models and verified project training outputs. For chat comparisons, pass a project `eval_set` or connect a published suite to supply the scoring criteria. `benchmark.catalog` with `eval_set` or `suite` includes OpenRouter models without token probabilities. The benchmark queues sibling generation EvalRuns on one pinned dataset version and criterion matrix. Trained chat targets use their ready deployments. Final comparisons retain their selected criteria and require trusted development evidence for the same candidates plus a disjoint sealed input. Native probability and ROUGE benchmarks retain their runner for saved operations without a selected eval set. Native agent, MCP and provider validation share `MAX_EVALUATION_PARTICIPANTS`, including the connected model.

Research controllers and independent evaluators can inspect benchmarks owned by their exact child flows. This grants observation only, not stop or mutation authority. Inspection returns per-participant metrics, coverage, prediction hashes and compact costs; `detail=true` returns full retained evidence and rate cards. Native flow scores retain a per-participant report collection; Compare uses `/report/metrics/<metric>/mean` for generation benchmarks. Reuse verifies completed native evaluation identity and fingerprints; routine provider-stage changes do not wake a waiting research agent.

## Offline criterion editor

Native decision reports retain per-option `labels` under each benchmark in the raw baseline and candidate summaries. Precision, recall and F1 use scored hard targets with a fixed option order; soft targets do not enter these denominators and undefined ratios remain null. Flow predicates can gate those values by option index, alongside the label identity and full benchmark coverage. Missing or invalid predictions remain in coverage, never zero-valued scores. Calibration remains in `expected_top1_ece` and `metrics.brier.mean`. The shared report serves native agents, Console and MCP inspection; no separate client calculation is needed.

`EvalSet.criteria` stores platform-authored offline criteria independently of online `EvalMatrix` rows. A non-null criteria list is the run snapshot; a null value selects the set’s code-managed row membership. Judge criteria use yes/no or multiple-choice answer labels with finite scores from 0 to 1. Jev computes their probability-weighted score. Python criteria use the shared deterministic audit on preview and save; output shape remains code-defined. Editing a benchmark never changes live rules or frozen runs. The Console displays online rules as individual read-only cards; there is no Eval Matrix tab.

MCP-ready: `create_eval_set` accepts the same criteria and the eval-set resource exposes them. Run, training and optimiser readiness use the criterion snapshot.

Missing native provider identities are reconciled through the trusted `resolve_evaluation_intent` management command with an exact bounded creation receipt and active project operator. REST/MCP resume accepts only an already-retained stage identity. Cancelled or expired-owner recovery settles that original call without admitting dependent stages.

## Provider exit evidence

`provider_calls.finished` checks a bounded Modal call-graph snapshot. A truncated response, missing root or input record, nonterminal status, schema mismatch or unavailable RPC keeps ownership unresolved. Successful native results do not admit dependent stages until this check passes. The adapter pins Modal 1.6.4 and uses its internal RPC on the SDK event loop because the public method discards the truncation flag; hydration and network waits are bounded.

Modal documents call graphs as best-effort and not real-time. A terminal snapshot establishes that all reported inputs are terminal; it is not authoritative proof that every descendant was reported. Neither repeated snapshots nor elapsed time strengthens that evidence into such a proof. Stronger descendant guarantees require durable child-submission receipts and a provider completion contract.
