---
name: overmind-experiments
description: Build, run and steer Overmind experiments, saved flows of data, training, evaluation and deployment stages with their own Console agent. Use to chain several platform jobs into one repeatable run, rerun it with reuse, or set triggers.
---

# Overmind Experiments

An experiment is a saved flow of stages. Each save is a numbered revision; each run executes
one revision stage by stage. A stage either reads a project record (Data, Model, Benchmark
suite), calls one platform tool and waits for the job it started (Partition, Data Workshop,
Train, Evaluate, Qualify, Deploy, Run inference, Measure serving…), or decides from its inputs
(Condition, Join, Compare). Variants, Subflow and Iterate run another experiment as child runs.

Start with `list_projects`; pass `project_id` on every call from an account connection.

## Build

1. `create_experiment` with a name, optionally a first `flow` and a `message` for the
   experiment's Console agent (it then starts working on the message).
1. `inspect_experiment` with `catalog` true lists the stage kinds, their typed ports and
   settings. Bind each input to an upstream output of the same type, written `stage.port`.
1. `revise_experiment` saves the next revision, as a whole `flow` or as `changes`
   (`set` a stage or its fields, `remove` a stage, replace `parameters` or `outputs`).
   `expected_version` must be the newest revision: a refusal means someone saved after you;
   inspect again and apply your change on top. The response lists `problems` a run still
   needs solved. A `name` renames the experiment; with no flow or changes it saves no
   revision.
1. `delete_experiment` deletes an experiment the user asked to delete: its running runs stop
   and its triggers end.

A save checks each stage's settings against the catalogue: an unknown key, a wrong type, a
value outside its range or choices is refused with the stage and key named. Null, blank
text and `{"$parameter": …}` are accepted for any setting. A missing required setting still
saves; `problems` lists it until a run.

The final holdout of a Partition stage, or a Data stage that pins one, is read once, by a
Qualify stage that nothing trains or selects after. The flow refuses any other reader, at
save and at plan for a version a parameter supplies, and every read tool refuses its rows.

A setting a person chose is protected: the experiment's Console agent cannot change it; its
change is kept as a proposal the person applies. Your edits count as a person's.

## Evaluate the user's own system

Their application stays where it runs, with its keys. Add a `system` stage ("Your system")
after a Data stage and bind an Evaluate stage's `data` to its output. When a run reaches the
stage, run `overmind run --step <step id> --entry module:function` in the user's repository:
it calls the function on each row (a dict with `source_row`) and sends only the outputs and
the commit that made them. Evaluate scores those outputs on the same criteria as any model
bound to it. `inspect_experiment` with `run` gives the step id.

## Explore data in place

`run_python` runs Python in your own kernel in the experiment's workspace: offline, state
kept between calls, each version you list in `versions` at `data/<cell id>.parquet`. Keep
results as Data Workshop pipelines; the kernel is scratch.

## Run

1. `plan_experiment_run` shows each stage's action (reference, decide, reuse or execute), the
   tools it calls and the plan `fingerprint`. Pass `reuse_run` to reuse unchanged stages of an
   earlier run, and `rerun_from` to force stages again. Cost is not estimated for a flow.
1. `start_experiment_run` with that `plan` fingerprint starts exactly what was reviewed; a
   changed plan is refused. Stages start paid jobs: start a run when the user asked for it.
1. Poll `get_job(kind=experiment_run)`. A run ends `completed`, or `failed` (incomplete: a
   stage failed) or `cancelled` (stopped or past its deadline, 24 hours by default).
   `inspect_experiment` with `run` reads every stage attempt: inputs, outputs, the platform
   records it waited on, the calls it made and its error.
1. `control_experiment_run` stops a run and the work its stages started (work a stage cannot
   stop is named on it), or retries the failed stages of an ended run.

## Steer

- `send_experiment_message` talks to the experiment's Console agent, or answers its question.
  It hears when a run ends and may repair the flow and run again, at most three times per
  person's message or trigger notice. It keeps its notes in the experiment; read them with
  `inspect_experiment`, and write your own with `revise_experiment` and `notes`.
- `configure_experiment_trigger` sends an instruction to that agent every N hours, or when a
  capability's failing traces within N hours reach a threshold, up to `max_sends` times, and
  no unattended run once the experiment's charges reach `max_spend_credits`; `enabled` false ends one.

## From scripts

`overmind experiment` drives the same records over the REST API, with `--json` on every
command: `list`, `show EXPERIMENT`, `create --flow FILE`, `revise EXPERIMENT --flow FILE`,
`plan EXPERIMENT --param name=value`, `start EXPERIMENT --plan FINGERPRINT [--watch]`,
`status RUN [--watch]`, `stop RUN` and `message EXPERIMENT TEXT`. `--watch` exits 1 unless
the run completed. A refused save prints the platform's reason.
