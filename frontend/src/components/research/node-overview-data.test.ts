// covers: console-logic
import { expect, it } from "vitest";

import { nodeAsset } from "./asset-reference";
import { toEditorBlock } from "./canvas-document";
import type { ExperimentDocument, NodeReceipt } from "./document";
import { nodeFacts, nodeModels, outputFacts } from "./node-overview-data";
import { experimentReceipts } from "./receipts";

it("shows actual recipe settings and follows the connected model without inventing missing metrics", () => {
  const document: ExperimentDocument = {
    edges: [{ input: "model", output: "model", source: "base", target: "train" }],
    nodes: [
      {
        config: { model: "Qwen/Qwen3.5-0.8B" },
        id: "base",
        kind: "model",
        notes: "",
        operation: null,
        position: { x: 0, y: 0 },
        title: "Base",
      },
      {
        config: { hyperparameters: { batch_size: 8, learning_rate: 0.0002 } },
        id: "train",
        kind: "train",
        notes: "",
        operation: null,
        position: { x: 0, y: 0 },
        title: "Train",
      },
      {
        config: { model: "Another" },
        id: "other",
        kind: "model",
        notes: "",
        operation: null,
        position: { x: 0, y: 0 },
        title: "Other",
      },
    ],
  };
  expect(nodeModels(document, "train")).toEqual(["Qwen/Qwen3.5-0.8B"]);
  document.edges = [];
  document.nodes[1].config.model = { model: "Qwen/Qwen3.5-0.8B" };
  expect(nodeModels(document, "train")).toEqual(["Qwen/Qwen3.5-0.8B"]);
  expect(Object.fromEntries(nodeFacts(toEditorBlock(document.nodes[1])))).toEqual(
    Object.fromEntries([
      ["Learning rate", "0.0002"],
      ["Batch size", "8"],
    ])
  );
  expect(outputFacts()).toEqual([]);
  expect(
    outputFacts({
      current: false,
      outputs: { scores: { kind: "scores", metrics: { accuracy: 0.9 } } },
    } as unknown as NodeReceipt)
  ).toEqual([]);
  expect(
    outputFacts({
      current: true,
      outputs: { scores: { kind: "scores", metrics: { accuracy: 0 } } },
    } as unknown as NodeReceipt)
  ).toEqual([["accuracy", "0"]]);
});
it("retains attempts across runs while only the latest matching configuration supplies current evidence", () => {
  const attempt = (action: string, identity: string) =>
    ({ action, identity, node: "train", state: "completed" }) as NodeReceipt;
  const runs = [
    { nodes: [attempt("new", "v2")] },
    { nodes: [attempt("old", "v1"), attempt("previous", "v2")] },
  ] as Parameters<typeof experimentReceipts>[0];
  const receipts = experimentReceipts(runs, { train: "v2" }, new Set());
  expect(receipts.map((item) => [item.action, item.current])).toEqual([
    ["old", false],
    ["previous", false],
    ["new", true],
  ]);
  expect(
    experimentReceipts(runs, { train: "v2" }, new Set(["train"])).every((item) => !item.current)
  ).toBe(true);
});

it("links only retained assets and keeps model slugs out of deployment routes", () => {
  const node = {
    config: { model: "Qwen/Qwen3.5-0.8B" },
    id: "model",
    kind: "model",
    notes: "",
    operation: null,
    position: { x: 0, y: 0 },
    title: "Base",
  } as ExperimentDocument["nodes"][number];
  const document = { edges: [], nodes: [node] };
  expect(nodeAsset(document, [], "model")).toBeUndefined();
  const receipt = {
    current: true,
    node: "model",
    outputs: { model: { job: "retained-job", kind: "model", model: "Qwen/Qwen3.5-0.8B" } },
  } as unknown as NodeReceipt;
  expect(nodeAsset(document, [receipt], "model")).toEqual({ id: "retained-job", kind: "job" });
  expect(nodeAsset(document, [{ ...receipt, current: false }], "model")).toBeUndefined();
  document.nodes.push({
    ...node,
    config: { cell: "immutable-cell", dataset: "owner" },
    id: "source",
    kind: "data",
  });
  expect(nodeAsset(document, [], "source", "data")).toEqual({
    cellId: "immutable-cell",
    id: "owner",
    kind: "dataset",
  });
});
