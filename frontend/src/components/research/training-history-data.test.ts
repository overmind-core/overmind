// covers: console-logic
import { expect, it } from "vitest";

import { TrainingAgentFromJSON } from "@/openapi";
import { trainingHistory } from "./training-history-data";

const agent = () =>
  TrainingAgentFromJSON({
    checkpoints: [],
    clip_norm: null,
    controls: [
      {
        arguments: { value: 0.00001 },
        author: "agent",
        created_at: "2026-12-02T12:00:01Z",
        id: "change",
        operation: "set_learning_rate",
        reason: "Two comparable checks regressed",
        state: "requested",
      },
      {
        arguments: {},
        author: "person",
        created_at: "2026-12-02T12:00:02Z",
        id: "manual",
        operation: "stop",
        reason: "Requested from the Training job",
        state: "applied",
      },
    ],
    learning_rate: null,
    limits: null,
    reviews: [
      {
        created_at: "2026-12-02T12:00:00Z",
        decision: "continue",
        id: "review",
        reason: "check",
        state: "completed",
        step: 40,
        summary: "Development loss fell from 1.2 to 0.9",
      },
    ],
    unavailable: null,
  });

it("shows the agent's requested change as requested, not as applied", () => {
  const entries = trainingHistory(agent());
  const change = entries.find((entry) => entry.id === "control:change");
  expect(change).toMatchObject({
    reason: "Two comparable checks regressed",
    state: "requested",
    title: "Change learning rate",
  });
  expect(change?.details.join(" ")).toContain("0.00001");
});

it("lists the agent's reviews and changes in time order, without a person's changes", () => {
  const entries = trainingHistory(agent());
  expect(entries.map((entry) => entry.id)).toEqual(["review:review", "control:change"]);
  expect(entries[0]).toMatchObject({
    reason: "Development loss fell from 1.2 to 0.9",
    title: "Review training at step 40",
  });
  expect(trainingHistory(undefined)).toEqual([]);
});
