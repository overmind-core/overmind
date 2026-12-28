# Background jobs

A job is a row in Postgres (Procrastinate) that commits or rolls back with the work that asks for it. `overbae/jobs.py` is the only API: declare with `@task`, add with `enqueue`, read with `pending`, drop with `cancel`. Temporal runs only the research and Workshop agent loops.

## Declare

`@task(queue, deadline=, recheck=, once=, alone=, retry=, cron=)`; `jobs.task` documents each option. Pick by what the job does:

- **Follows one item to its end** (a provider run, a landing, a lease): `recheck=N`. It returns the seconds until its next look, or None when the item is done. The next look commits before the work starts, so a killed worker or an exception never ends it; a look that cannot commit it is tried again. There is no periodic scan over all items: the commit that creates an item enqueues its follower.
- **Does one thing**: no option, plus `retry` when the failure is a transient one outside the platform.
- **Wakes something that may already be awake**: `alone` when one transaction wakes several items, `once` when it wakes one. Two transactions that enqueue the same two `once` jobs in opposite order deadlock.
- **Starts because time passed**: the five clock jobs in `tasks/clock.py`. Add a step there only for work that no item owns.

A job whose worker is killed or stops before it ends runs again from its start (`run_lost_again`, at most `MAX_LOST` times; only `cancel` and a deadline interrupt a job), so it decides from its row whether its work may be repeated. Enqueue inside the transaction that writes the row; never in `transaction.on_commit`.

## Queues

| Queue                                  | Runs as                       | Holds                                                          |
| -------------------------------------- | ----------------------------- | -------------------------------------------------------------- |
| `control`                              | 8 threads                     | admission, dispatch, agent wakes, the minute tick              |
| `interactive`                          | 24 threads                    | work a person waits on: Workshop pipelines, inference requests |
| `background`                           | 32 threads                    | provider calls and followers                                   |
| `compute-interactive`, `compute-batch` | one process per job at a time | CPU or memory heavy work in the worker: landings, exports      |

One service, `python -m overbae.worker`, runs them all. `WORKER_COMPUTE` lists the compute processes (`interactive,interactive,batch`; `+` joins queues in one process). A deadline raises `DeadlineExceededError` inside the job; a compute process that passes it by `GRACE_SECONDS`, or passes `WORKER_COMPUTE_MEMORY_MB`, is killed. A thread is interrupted only between bytecodes, so a blocking call needs its own timeout, and async work goes through `core/async_loop.run`. Code that catches `Exception` around a long wait re-raises `INTERRUPTIONS` (`core/errors.py`).

LISTEN needs a session, which RDS Proxy pins: `POSTGRES_LISTEN_HOST` is the database's own address. Everything else uses Django's connection.

## Durable admission

Waiting work with per-project fairness is a domain row, not a queue of jobs:

- `DatasetImport`: one import per project, as many at once as there are `compute-interactive` processes over all workers (`jobs.workers`). Waiting never expires unless `DATASET_IMPORT_MAX_QUEUE_SECONDS` is nonzero. A started import whose worker or document parser stopped goes back to waiting under a new owner until `imports.MAX_ATTEMPTS`; an attachment stops instead.
- `EvalGenerationScheduler`: `EVAL_MAX_IN_FLIGHT`, `EVAL_MAX_IN_FLIGHT_PER_PROJECT` and `EVAL_MAX_IN_FLIGHT_PER_RUN`; each finished row refills the slots.
- `DatasetPipelineRun`: `pipeline_run._claim` takes a queued run while its project runs fewer than `WORKSHOP_PROJECT_CONCURRENCY`; a run that ends wakes the next. A run fails after 15 minutes without a place.

A lost started attempt is repeated only where a repeat has no outside effect: an upload until `imports.MAX_ATTEMPTS`, an eval row's generation once (`generation.GENERATION_ATTEMPTS`), since it replays recorded tools, a Workshop run twice, since its scripts run in a sandbox with no network, credentials or shared disk, and a training-preparation start that had not yet reached `function.spawn`. Anything else becomes an explicit unknown outcome and is never repeated automatically.

## Leases

Long work (exploration, partition plans, experiment preparation, decision measurement, native-eval stages, connector chunks, eval rows) holds a five-minute lease that `services/datasets/heartbeat.py` renews while the worker lives; `models/leases.py` gives a job its `attempt`, which fences every write, and `heartbeat.take` fails a job lost `MAX_ATTEMPTS` times. The item's follower starts it again once the lease lapses. A training-preparation start has its own `attempt` and heartbeat: a start lost before its spawn was marked runs again until the preparation's 24-hour deadline, and one lost after stays failed with an unknown acknowledgement.

A terminal research run records `cleanup_completed_at` only after all owned effects have settled; its follower ends there. Stop and resume clear it.

## Tests

`tests/job_queue.py`: `queued(job)` reads what waits, `run_jobs(*only)` runs it in the test's transaction, `working(*only)` runs it on another thread for code that waits for its job. Journeys run the worker's own loop inside the test process.

## Deployment

Hosted commands come from `docker/worker-topology.json`. A release (`scripts/deploy_ecs.py`) changes only each task definition's image, command and entrypoint; Terraform in cloud-platform owns everything else, including health checks, stop timeouts, scratch volumes and environment. A rollout checks that the consumer services exist, migrates in a one-off task, rolls the workers and the API out together, then runs `seed_jobs`, which gives every unfinished item that has no job its job and changes nothing when it runs again. A worker that stops has 100 seconds to end its jobs.

## HTTP clients

Chat HTTP clients enforce one cancellable elapsed deadline across request bodies, SSE heartbeats and retry waits. A socket read timeout alone is not a total time bound.
