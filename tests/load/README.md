# Capacity experiments

Run these serially against the local compose PostgreSQL and Redis services.
The tests use a separate database, Redis database 12, real ASGI HTTP, the real worker and
sandbox execution. Only external model providers and Modal SDK calls are faked. Load
sessions clear only their own Redis database (12, or 13 for a separate experiment); 14
and 15 belong to the journeys. GPU startup is excluded.

The read-only and 1,001-request intake tests serve ASGI in two separate processes,
matching the hosted API worker count. The load generator has its own interpreter;
its client-side JSON work must not occupy the API's Python execution lock. Load
databases also have separate cache prefixes, including API and worker processes.
The provider-faked mixed test keeps its API and its worker in one process so its external
network fakes remain effective.

```sh
TEST_REDIS_URL=redis://localhost:6379/12 \
OVERMIND_LOAD_TEST_DATABASE=test_overmind_capacity_manual \
SANDBOX_TEST_IMAGE=<image-with-the-current-sandbox-lock> \
uv run pytest tests/load/mixed.py tests/load/isolation.py tests/load/transfers.py \
  --ds=tests.load.settings -q -s
```

The journey wrapper runs the short regression profile in a child process with its own
database. Long experiments are opt-in:

```sh
TEST_REDIS_URL=redis://localhost:6379/12 \
OVERMIND_LOAD_TEST_DATABASE=test_overmind_capacity_manual \
OVERMIND_SOAK_SECONDS=300 OVERMIND_SOAK_CLIENTS=32 OVERMIND_SOAK_ROWS=65536 \
OVERMIND_SOAK_REPORT=/tmp/overmind-capacity-32.json \
SANDBOX_TEST_IMAGE=<image-with-the-current-sandbox-lock> \
uv run pytest tests/load/mixed.py --ds=tests.load.settings -q -s
```

`mixed.py` combines eight competing reader projects, a noisy project doing
chunked CSV uploads and retained-package transformations, real evaluation
generation/scoring, trace ingestion/scoring, CPU training preparation and durable
inference collection. The quiet project reads and runs small pipelines. Reports
retain baseline and loaded latency, completed work, bytes, errors, process memory
and sampled database connections. Landing runs on threads there, so this does not certify
the memory or the hard limits of the compute processes; `landing.py` and
`landing_burst.py` use the real worker's processes.

Acceptance is quiet REST p95 below max(500 ms, twice baseline), empirical p99 below
one second, small pipelines below ten seconds, and no request/job failures. These
are local regression budgets, not published production SLOs. Inference completion
includes the real collector polling interval even though the provider is fake.

`isolation.py` submits twelve slow pipelines on separate datasets in one project. Its
quiet neighbour must complete within five seconds.
`transfers.py` resumes an interrupted chunk sequence, resends an acknowledged
offset and verifies complete retained bytes by SHA-256.

Do not infer production EFS/RDS capacity from local scratch storage. Resource
sizes, provider quotas, connection limits and production backlog require separate
measurements. Per-project admission prevents monopolising a pool; it does not
make CPU, storage or database resources independent at arbitrary load. AWS CPU,
memory, worker count or database expansion requires the user's prior approval.

### Retained local data

The landing isolation test can use an existing local Parquet file rather than
synthetic CSV rows. It streams upload chunks and checks the published row count
against the retained Parquet metadata. The original file is read-only; all imports
use temporary test projects and media storage.

```sh
OVERMIND_LANDING_SOURCE=/private/tmp/overmind-capacity-real-decisions.parquet \
OVERMIND_LANDING_DEADLINE=3600 \
OVERMIND_LOAD_TEST_DATABASE=test_landing_real \
TEST_REDIS_URL=redis://localhost:6379/12 \
SANDBOX_TEST_IMAGE=YOUR_COMPATIBLE_IMAGE \
uv run pytest tests/load/landing.py --ds=tests.load.settings -q
```

This submits four full imports to one project and a tiny import to another. It
requires the quiet import to start before the noisy project's second import and
requires each project's own imports to run serially. This is an isolation check,
not a production throughput or maximum-concurrent-request certification. Do not
commit retained customer rows or copy them to production as part of this test.

The mixed workload also launches training and records explicit provider-training
windows. It requires a shared instant with training, imports, pipelines, trace
scoring, inference and quiet reads all active. Reports retain individual pipeline
queue and execution times. GPU execution is the external Modal fake; preparation, dispatch, progress
collection and training completion are real platform services. Serving startup
is excluded.
