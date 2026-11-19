// covers: console-logic
import { expect, it } from "vitest";

import { changedExecutions } from "./changed-executions";
import type { ExperimentBlock, ExperimentDocument } from "./document";

it("keeps evidence through cosmetic edits but invalidates a changed stage and its dependents", () => {
  const nodes: ExperimentBlock[] = ["source", "prepare", "train", "independent"].map((id) => ({
    config: { seed: 42 },
    id,
    kind: "transform",
    notes: "",
    operation: null,
    position: { x: 0, y: 0 },
    title: id,
  }));
  const before: ExperimentDocument = {
    edges: [
      { input: "data", output: "data", source: "source", target: "prepare" },
      { input: "data", output: "data", source: "prepare", target: "train" },
    ],
    nodes,
  };
  const after = structuredClone(before);
  after.nodes[1].title = "Prepare examples";
  after.nodes[1].notes = "Retain the observed result";
  after.nodes[1].position = { x: 300, y: 200 };
  after.edges.reverse();
  expect(changedExecutions(before, after)).toEqual(new Set());
  after.nodes[1].config.seed = 43;
  expect(changedExecutions(before, after)).toEqual(new Set(["prepare", "train"]));
  after.nodes[1].config.seed = 42;
  after.edges = after.edges.filter((edge) => edge.target !== "prepare");
  expect(changedExecutions(before, after)).toEqual(new Set(["prepare", "train"]));
});
