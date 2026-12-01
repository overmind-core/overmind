# Experiments

An experiment is a saved flow of stages with its own conversation. The Console, MCP and the experiment's agent drive it through the same services in `services/experiments/`.

## Records

- `Experiment` holds the name, objective and `version`, the newest revision's number. `records.revise` saves the next immutable `ExperimentRevision` only from `expected_version`: a save over a newer one is refused, so neither the user nor the agent overwrites the other's change unseen. The same request key returns the first save.
- The flow document (`document.py`) holds `parameters`, retained `outputs` and `nodes` with `inputs` bound as `stage.port`. `normalize` refuses an unknown kind or port, a binding between types, a loop, and a read of a Partition's `final` output by anything but one Qualify stage that nothing trains or selects after. `problems` lists what a run still needs; a saved revision may be unfinished. `apply` performs stage edits (`set`, `remove`, `parameters`, `outputs`).
- `catalog.py` is the one stage catalogue: kinds, typed ports, settings as JSON Schema, and the platform tool each calls. The Console reads it from `GET /api/experiments/catalog/`; agents from `inspect_experiment(catalog=true)`.
- `ExperimentEvent` is the sequenced log of revisions, runs, stage transitions and trigger fires. Every change publishes on `experiment:<id>`, which the page streams from `GET /api/experiments/{id}/stream/`, together with its conversation's `assistant` and `assistant.draft` events.

## Runs

- `runs.plan` resolves parameters and gives each stage an action: `reference` (an input stage), `decide` (a control stage), `reuse` (unchanged since the run named by `reuse_run`, by stage identity: kind, resolved settings and upstream identities) or `execute`. Its fingerprint pins `runs.start`: a changed plan is refused. A run's deadline is 24 hours unless set (1–168).
- A stage is one call to an MCP catalog tool, made in process for the run's starter (`stages.START`), then the records it started read through `get_job` until they end (`stages.FINISH`). Input and control stages decide at once. Variants, subflow and iterate run another experiment as child runs under their step. `ExperimentStep` holds each attempt's inputs, outputs, receipts and calls.
- `runs.advance` (task `experiments.advance_run`, io queue) holds a cache lock, never a transaction across tool calls. It starts every stage whose inputs arrived, reads running ones, skips a branch a condition did not take, and ends the run `completed` or `unmet`. The `experiments.reconcile` beat task (control, 15 s) advances every active run not checked in 30 s: that is the polling interval and the recovery from a lost task.
- `stop` marks the run `stopping`; the next advance cancels each running stage's work through the cancel tool of its record's kind (`stages.CANCEL`) and names on the step what it could not stop. `retry` adds an attempt for each failed or cancelled stage.

## The experiment's agent

- Its conversation is an `AssistantThread` with `experiment` set (a thread has a dataset or an experiment). The brief (`describe.brief`) carries the flow, its problems and the newest runs; the experiment tools are in `tools.CATALOG_TOOLS`, so the assistant and an MCP client call the same tools.
- When a top-level run ends, `operator.run_ended` queues a notice (`AssistantInput.origin=run`) as the run's starter, and the turn reads it as the platform's words. The agent starts at most `runs.AGENT_RUNS` runs (3) since a person last sent a message or started a run.
- Triggers (`triggers.py`, beat `experiments.fire_triggers` every minute) send their instruction (`origin=trigger`) every N hours, or when a capability's failing traces within N hours reach a threshold (counted again every 10 minutes), until `max_sends`.
