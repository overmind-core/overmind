// covers: console-logic
import { expect, it } from "vitest";

import { ExperimentMonitorAgentFromJSON, TrainingExecutionFromJSON } from "@/openapi";
import type { ExperimentRun } from "./document";
import { campaignBindings, campaignEvents, campaignWorker, operatorWorkers } from "./monitor-data";

it("shows waiting operators and queued reviews without claiming that a model is working", () => {
  const agent = ExperimentMonitorAgentFromJSON({
    active: true,
    activity: { reason: "The flow is complete" },
    assignment: "owner",
    id: "agent",
    role: "operator",
    state: "waiting",
    tool: "wait",
    updated_at: "2026-12-03T12:00:00Z",
  });
  expect(operatorWorkers([agent])[0]).toMatchObject({
    detail: "The flow is complete",
    state: "waiting",
  });
  expect(operatorWorkers([{ ...agent, active: false }])).toEqual([]);
  const binding = { id: "campaign", node: "train", run: "run", title: "Train" };
  expect(
    campaignWorker(binding, { latest_decision: { state: "queued" }, state: "running" }).state
  ).toBe("waiting");
  expect(
    campaignWorker(binding, { latest_decision: { state: "running" }, state: "running" }).state
  ).toBe("working");
  expect(campaignWorker(binding, { state: "selected" }).state).toBe("done");
});

it("finds a newly admitted campaign before it has a training job and preserves its run lineage", () => {
  const run = {
    document: { nodes: [{ id: "train", title: "Candidate" }] },
    id: "run",
    nodes: [
      { node: "train", outputs: {}, result: { id: "campaign", trials: [] }, tool: "training" },
    ],
  } as unknown as ExperimentRun;
  expect(campaignBindings(run)).toEqual([
    { id: "campaign", node: "train", run: "run", title: "Candidate" },
  ]);
});

it("keeps requested corrections distinct from verified effects in the selected campaign", () => {
  const binding = { id: "campaign", node: "train", run: "run", title: "Train" };
  const execution = TrainingExecutionFromJSON({
    controls: [
      {
        acknowledged_at: null,
        arguments: { value: 0.0001 },
        created_at: "2026-12-03T12:00:00Z",
        id: "control",
        operation: "set_learning_rate",
        origin: "agent",
        reason: "Comparable loss checks regressed",
        state: "requested",
        verification: { state: "pending" },
      },
    ],
    id: "execution",
    job: "job",
    monitoring: {},
    program: {},
  });
  const entries = campaignEvents(
    binding,
    {
      decisions: [
        {
          id: "waiting",
          result: { action: "wait", rationale: "Wait for the next measurement" },
          state: "completed",
        },
        {
          created_at: "2026-12-03T11:59:00Z",
          id: "decision",
          result: { action: "control", rationale: "Test a lower learning rate" },
          state: "completed",
        },
      ],
    },
    [execution]
  );
  expect(entries).toHaveLength(2);
  expect(entries[0]).toMatchObject({
    actor: "campaign",
    node: "train",
    reason: "Test a lower learning rate",
    run: "run",
  });
  expect(entries[1]).toMatchObject({
    reason: "Comparable loss checks regressed",
    state: "requested",
  });
  expect(entries[1].details?.join(" ")).not.toContain("improved");
});
