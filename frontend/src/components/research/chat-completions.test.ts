// covers: console-logic
import { expect, it } from "vitest";

import { experimentCompletions } from "./chat-completions";
import type { ExperimentRecord, ExperimentRun } from "./document";

it("suggests evaluation only after the training node completes in the current run", () => {
  const record = {
    document: { nodes: [{ id: "train", kind: "train", title: "Survival model" }] },
    name: "Survival",
  } as ExperimentRecord;
  const run = {
    nodes: [{ completed_at: "2026-11-24", current: true, node: "train", state: "completed" }],
    state: "completed",
  } as ExperimentRun;
  expect(experimentCompletions(record, run)).toEqual([
    "Evaluate “Survival model” against the baseline on the same held-out data.",
  ]);
  expect(experimentCompletions(record)).toEqual([
    "Review this experiment plan and suggest the next step.",
  ]);
  expect(experimentCompletions(record, { ...run, state: "running" })).toEqual([
    "Summarize progress and flag anything that needs my input.",
  ]);
  expect(
    experimentCompletions(record, { ...run, nodes: [{ ...run.nodes[0], state: "failed" }] })
  ).toEqual(["Summarize the experiment outcome and suggest the next step."]);
  expect(
    experimentCompletions(record, { ...run, nodes: [{ ...run.nodes[0], current: false }] })
  ).toEqual(["Summarize the experiment outcome and suggest the next step."]);
});
