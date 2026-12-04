// covers: console-logic
import { expect, it } from "vitest";

import { TrainingExecutionFromJSON } from "@/openapi";
import { trainingHistory } from "./training-history-data";

const execution = (state: string) =>
  TrainingExecutionFromJSON({
    controls: [
      {
        acknowledged_at: null,
        arguments: { value: 0.00001 },
        created_at: "2026-12-02T12:00:01Z",
        execution: "execution",
        id: "change",
        operation: "set_learning_rate",
        origin: "agent",
        reason: "Two comparable checks regressed",
        state: "requested",
        verification: { state: "pending" },
      },
    ],
    id: "execution",
    job: "job",
    monitoring: { final_assessment: { state } },
    program: {},
    state: "succeeded",
  });

it("uses the unapplied control receipt instead of presenting a completed review as an applied change", () => {
  const entries = trainingHistory("job", [execution("queued")]);
  expect(entries).toHaveLength(1);
  expect(entries[0]).toMatchObject({
    reason: "Two comparable checks regressed",
    state: "requested",
    title: "Change learning rate",
  });
  expect(entries[0].details.join(" ")).toContain("0.00001");
});

it("shows only monitor controls for the displayed job, excluding user and guard actions", () => {
  const current = execution("completed");
  const agentControl = current.controls[0];
  current.controls.push(
    { ...agentControl, id: "manual", origin: "user" },
    { ...agentControl, id: "health", origin: "guard" }
  );
  const other = { ...execution("completed"), job: "another-job" };
  const entries = trainingHistory("job", [current, other]);
  expect(entries.map((entry) => entry.id)).toEqual(["control:change"]);
  expect(entries[0].author).toBe("Overmind monitor agent");
  expect(trainingHistory("job", [other])).toEqual([]);
});
