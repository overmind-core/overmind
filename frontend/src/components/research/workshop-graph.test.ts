// covers: console-logic
import { expect, it } from "vitest";

import { CellFromJSON, type DatasetPreparation } from "@/openapi";
import type { ExperimentDocument, NodeReceipt } from "./document";
import {
  combinePreparations,
  preparationCells,
  workshopCanvasDocument,
  workshopDeckOutput,
  workshopReferences,
  workshopStepCells,
} from "./workshop-graph";

const document: ExperimentDocument = {
  edges: [{ input: "data", output: "data", source: "source", target: "train" }],
  nodes: [
    {
      config: { cell: "source-cell", dataset: "dataset", fingerprint: "pinned" },
      id: "source",
      kind: "data",
      notes: "",
      operation: null,
      position: { x: 100, y: 100 },
      title: "Cases",
    },
    {
      config: { learning_rate: 0.01 },
      id: "train",
      kind: "train",
      notes: "",
      operation: { arguments: { operation: "create" }, tool: "training" },
      position: { x: 600, y: 100 },
      title: "Train",
    },
  ],
};
const preparation: DatasetPreparation = {
  edges: [
    {
      kind: "split" as const,
      source: "source-cell",
      target: "new-training-partition",
      value: "train",
    },
  ],
  nodes: ["source-cell", "new-training-partition"].map((id, i) => ({
    cell: CellFromJSON({ columns: [], id, state: "ok", title: id, transformation: {} }),
    dataset: i ? "partition-dataset" : "dataset",
    datasetName: "Cases",
    intent: "train",
    role: i ? "train" : "",
    trainFormat: "",
  })),
  selected: "source-cell",
};

it("pins the experiment source while admitting current outputs as separate Workshop cells", () => {
  const references = workshopReferences(document, []);
  expect(references).toEqual([{ cell: "source-cell", dataset: "dataset", fingerprint: "pinned" }]);
  combinePreparations([preparation]);
  expect(document.nodes[0].config.cell).toBe("source-cell");
});

it("shows only the dataset cell used by the node, excluding ancestors and later outputs", () => {
  const later = { ...preparation.nodes[1], cell: { ...preparation.nodes[1].cell, id: "later" } };
  const full = {
    ...preparation,
    edges: [
      ...preparation.edges,
      { kind: "split" as const, source: "new-training-partition", target: "later", value: "train" },
    ],
    nodes: [...preparation.nodes, later],
  };
  const group = preparationCells(full, new Set(["new-training-partition"]));
  expect(group.nodes.map((entry) => entry.cell.id)).toEqual(["new-training-partition"]);
  expect(group.edges).toEqual([]);
  expect(
    preparationCells(full, new Set(["source-cell"])).nodes.map((entry) => entry.cell.id)
  ).toEqual(["source-cell"]);
});

it("renders overlapping source and output preparations once with their owning dataset and role", () => {
  const result = combinePreparations([
    preparation,
    { ...preparation, selected: "new-training-partition" },
  ]);
  expect(result.nodes).toHaveLength(2);
  expect(result.edges).toHaveLength(1);
  expect(result.nodes[1]).toMatchObject({ dataset: "partition-dataset", role: "train" });
});

it("surfaces the trainable output over an earlier selected source in a collapsed deck", () => {
  expect(workshopDeckOutput(preparation)?.cell.id).toBe("new-training-partition");
});

it("keeps the exact run input above unrelated trainable cells in its dataset lineage", () => {
  expect(workshopDeckOutput(preparation, ["source-cell"])?.cell.id).toBe("source-cell");
});

it("surfaces the final transformation when no training output exists", () => {
  const transformed = {
    ...preparation,
    nodes: preparation.nodes.map((node) => ({ ...node, role: "" })),
  };
  expect(workshopDeckOutput(transformed)?.cell.id).toBe("new-training-partition");
  expect(workshopDeckOutput({ edges: [], nodes: [], selected: null })).toBeUndefined();
});

it("resolves a pinned cell's display dataset without mutating its saved definition", () => {
  const pinned = structuredClone(document);
  delete pinned.nodes[0].config.dataset;
  const references = workshopReferences(pinned, [], [{ cell: "source-cell", dataset: "dataset" }]);
  expect(references).toEqual([{ cell: "source-cell", dataset: "dataset", fingerprint: "pinned" }]);
  expect(pinned.nodes[0].config).not.toHaveProperty("dataset");
});

it("does not substitute upstream rows for pending outputs and resolves exact output ports", () => {
  const flow: ExperimentDocument = {
    edges: [
      { input: "data", output: "data", source: "source", target: "step-0" },
      { input: "data", output: "data", source: "step-0", target: "step-1" },
      { input: "data", output: "data", source: "step-1", target: "step-2" },
      { input: "data", output: "train", source: "step-2", target: "check-train" },
    ],
    nodes: [
      document.nodes[0],
      ...["transform", "check_data", "split"].map((kind, index) => ({
        ...document.nodes[0],
        config: {},
        id: `step-${index}`,
        kind: kind as "transform" | "check_data" | "split",
      })),
      { ...document.nodes[0], config: {}, id: "check-train", kind: "check_data" },
    ],
  };
  expect([...workshopStepCells(flow, [], "step-2")]).toEqual([]);
  const receipt: NodeReceipt = {
    action: "partition",
    arguments: {},
    completed_at: null,
    current: true,
    identity: "split",
    node: "step-2",
    outputs: {
      final: { cell: "holdout-cell", kind: "data" },
      train: { cell: "training-cell", kind: "data" },
    },
    result: {},
    revision: 1,
    started_at: null,
    state: "completed",
    tool: "platform",
  };
  expect([...workshopStepCells(flow, [receipt], "step-2")]).toEqual([
    "holdout-cell",
    "training-cell",
  ]);
  expect([...workshopStepCells(flow, [receipt], "check-train")]).toEqual(["training-cell"]);
  expect([...workshopStepCells(flow, [{ ...receipt, current: false }], "check-train")]).toEqual([]);
  flow.edges[3].output = "development";
  expect([...workshopStepCells(flow, [receipt], "check-train")]).toEqual([]);
  flow.edges[0].source = "step-2";
  expect([...workshopStepCells(flow, [], "step-2")]).toEqual([]);
});

it("keeps training and holdout separate before and after partition outputs exist", () => {
  const split = { ...document.nodes[0], config: {}, id: "split", kind: "split" as const };
  const flow: ExperimentDocument = {
    edges: [
      { input: "data", output: "data", source: "source", target: "split" },
      { input: "data", output: "train", source: "split", target: "train" },
      { input: "data", output: "final", source: "split", target: "benchmark" },
    ],
    nodes: [
      document.nodes[0],
      split,
      document.nodes[1],
      { ...document.nodes[1], id: "benchmark", kind: "evaluate" },
    ],
  };
  const pending = workshopCanvasDocument(flow, []).document;
  const training = pending.nodes.find((node) => node.title === "Training data")!;
  const holdout = pending.nodes.find((node) => node.title === "Final holdout data")!;
  expect(training.id).not.toBe(holdout.id);
  expect([...workshopStepCells(pending, [], training.id)]).toEqual([]);
  expect([...workshopStepCells(pending, [], holdout.id)]).toEqual([]);
  expect(pending.edges.map((edge) => [edge.source, edge.target])).toEqual([
    [training.id, "train"],
    [holdout.id, "benchmark"],
  ]);
  const receipts: NodeReceipt[] = [
    {
      action: "partition",
      arguments: {},
      completed_at: null,
      current: true,
      identity: "split",
      node: "split",
      outputs: {
        final: { cell: "holdout-cell", dataset: "dataset", kind: "data" },
        train: { cell: "training-cell", dataset: "dataset", kind: "data" },
      },
      result: {},
      revision: 1,
      started_at: null,
      state: "completed",
      tool: "platform",
    },
  ];
  const ready = workshopCanvasDocument(flow, receipts).document;
  expect([...workshopStepCells(ready, receipts, training.id)]).toEqual(["training-cell"]);
  expect([...workshopStepCells(ready, receipts, holdout.id)]).toEqual(["holdout-cell"]);
  expect(flow.nodes).toHaveLength(4);
});
