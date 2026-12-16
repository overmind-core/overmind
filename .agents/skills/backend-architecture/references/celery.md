# Celery topology

Seven workers over seven queues. Workers are resource profiles; queues are fairness classes.

| Worker        | Pool    | Conc | Holds                                                                               |
| ------------- | ------- | ---- | ----------------------------------------------------------------------------------- |
| `control`     | threads | 8    | orchestration, chord callbacks, FSM advances, reconcilers                           |
| `io`          | threads | 24   | preparation, eval launch, serving, connector polling                                |
| `assistant`   | threads | 24   | assistant turns, kernel stops, workspace cleanup and billing                        |
| `io_traces`   | prefork | 4    | remaining live-scoring tasks until the collector eval worker is the only scorer     |
| `batch`       | prefork | 6    | pipeline bindings, evaluation generation and scoring, partitions, native evaluation |
| `landing`     | prefork | 1    | source imports                                                                      |
| `interactive` | prefork | 4    | retained-package Workshop pipelines, runtime health                                 |

Each worker consumes only its own queue. Beat runs as its own `celery-beat` service; its tasks route like any other task.

## Why the split exists

- Only prefork enforces `time_limit` and `revoke(terminate=True)`. Every time-limited task routes to `batch`, `landing`, `interactive` or `io_traces`.
- A loaded prefork child costs hundreds of MB, so wide fan-out stays on thread pools.
- Orchestration has its own lane: a chord callback stuck behind work never finalises its run.
- `run_eval_run` routes to `io` because Modal warm-up blocks for minutes.
- `io_traces` is separate from `io` so trace scoring cannot occupy preparation or serving slots.

Every worker lane runs `--prefetch-multiplier=1 --disable-prefetch`. A reserved late-ack message is redelivered after the broker `visibility_timeout` (2 h), which must stay above every late-ack time limit.

## Routing must agree in four places

`CELERY_TASK_ROUTES`, `make worker` (one local process, so its `-Q` lists every queue), docker-compose and `docker/worker-topology.json`. `tests/test_celery_topology.py` checks that compose and `make worker` drain every routed queue, rejects a time-limited task on a compose thread pool, checks every lane's prefetch flags and the `io`/`io_traces` split in `worker-topology.json`, and imports `overbae.tasks` in a fresh worker. Nothing checks that `worker-topology.json` drains every queue; keep it in step by hand. Workers hot-restart via watchmedo on `.py` changes.

## Durable admission

Waiting work is a PostgreSQL row, admitted by a row-locked dispatcher in least-recent-project order:

- `LiveScoringWork` — spans, trajectories and signals; global and per-project caps; fenced running lease longer than the five-minute hard limit.
- `DatasetLandingWork` — one import per project, global admission follows observed landing capacity up to eight. Waiting never expires unless `DATASET_IMPORT_MAX_QUEUE_SECONDS` is nonzero. A started import whose worker or document parser stopped goes back to waiting under a new owner until `imports.MAX_ATTEMPTS`; the claim counts each attempt, so a file that keeps killing its worker stops.
- `EvalGenerationScheduler` — `EVAL_MAX_IN_FLIGHT`, `EVAL_MAX_IN_FLIGHT_PER_PROJECT` and `EVAL_MAX_IN_FLIGHT_PER_RUN`; completion and a 30-second control tick refill slots.
- `DatasetPipelineRun` is the exception: a queued run takes a per-project Redis slot or retries through the broker every 2 s, and fails after 15 minutes without capacity. The default project limit stays below the minimum interactive worker size.

A lost started attempt is repeated only where a repeat has no outside effect: an upload until `imports.MAX_ATTEMPTS`, an eval row's generation once (`generation.GENERATION_ATTEMPTS`), since it replays recorded tools, a Workshop run twice, since its scripts run in a sandbox with no network, credentials or shared disk, and a training-preparation start that had not yet reached `function.spawn`. Anything else becomes an explicit unknown outcome and is never repeated automatically. Queue metrics report durable backlog and oldest waiting age.

## Leases and reconcilers

Long background jobs (exploration, partition plans, experiment preparation, decision measurement, native-eval stages, connector chunks, eval rows) hold a five-minute lease that `services/datasets/heartbeat.py` renews while the worker lives; `models/leases.py` gives a job its `attempt`, which fences every write, and `heartbeat.take` fails a job lost `MAX_ATTEMPTS` times. A stopped job restarts once its lease lapses, not after its time limit. A training-preparation start has its own `attempt` and heartbeat: a start lost before its spawn was marked runs again until the preparation's 24-hour deadline, and one lost after stays failed with an unknown acknowledgement.

Frequent beat tasks (live-scoring admission, import and evaluation dispatch, Workshop bindings, queue metrics, sweeps) set short `expires`, so a busy queue drops stale ticks; most domain reconcilers set none. The training reconciler renews a 30-second Redis lease, so a dead worker stops suppressing observations quickly. Reconciliation repairs missed terminal events from local receipts; it never polls or resubmits a provider to do so.

Research reconciliation runs on the prefork batch lane with a 220-second soft limit and 240-second hard limit. Its five-second ticks expire after five seconds, and a renewable 60-second lock prevents overlapping scans. Terminal assignments record `cleanup_completed_at` only after all owned effects have settled; stop and resume clear it. Completed cleanup leaves the periodic scan, while unknown provider exits and continuing admitted work remain recoverable.

## Deployment

Hosted commands come from `docker/worker-topology.json`. A release (`scripts/deploy_ecs.py`) changes only each task definition's image, command and entrypoint; Terraform in cloud-platform owns everything else, including health checks, stop timeouts, scratch volumes and environment. A rollout checks the consumer services exist, runs migrations as a one-off task (waiting up to `MIGRATION_SECONDS`), then updates every service at once; each waits until its tasks run the new revision, healthy where the task definition has a health check (`overbae.worker_health <queue>` on queue lanes). Drain old consumers before stopping them; never discard reserved tasks or revoke acknowledged provider work. A worker stopped by scale-in or a release loses its running tasks; its lease lapses and a reconciler recovers it (durable admission above; the evaluation and assistant references; data-workshop).

## HTTP clients

Chat HTTP clients enforce one cancellable elapsed deadline across request bodies, SSE heartbeats and retry waits. A socket read timeout alone is not a total time bound.
