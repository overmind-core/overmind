// covers: console-logic
import { expect, it } from "vitest";

import { nodeAsset } from "./asset-reference";
import { toEditorBlock } from "./canvas-document";
import type { ExperimentDocument, NodeReceipt } from "./document";
import {
  modelCandidates,
  nodeFacts,
  nodeModels,
  outputFacts,
  trainingWork,
} from "./node-overview-data";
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

it("binds an unnamed benchmark checkpoint once and keeps its foundation baseline distinct", () => {
  const document: ExperimentDocument = {
    edges: [{ input: "model", output: "model", source: "train", target: "benchmark" }],
    nodes: [
      {
        config: { model: "meta-llama/Llama-3.2-1B-Instruct" },
        id: "train",
        kind: "train",
        notes: "",
        operation: null,
        position: { x: 0, y: 0 },
        title: "Fine-tune",
      },
      {
        config: {
          baseline: "base",
          participants: [
            { key: "tuned", kind: "trained", name: "Tuned candidate" },
            {
              key: "base",
              kind: "foundation",
              model: "meta-llama/Llama-3.2-1B-Instruct",
              name: "Base",
            },
          ],
        },
        id: "benchmark",
        kind: "evaluate",
        notes: "",
        operation: { arguments: { operation: "run", participants: [] }, tool: "benchmark" },
        position: { x: 0, y: 0 },
        title: "Benchmark",
      },
    ],
  };
  const candidates = modelCandidates(document, "benchmark");
  expect(candidates).toHaveLength(2);
  expect(candidates[0]).toMatchObject({
    kind: "trained",
    model: "meta-llama/Llama-3.2-1B-Instruct",
    nodeId: "train",
  });
  expect(candidates[1]).toMatchObject({ baseline: true, kind: "foundation", nodeId: "benchmark" });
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

it("reads the in-progress training job from the campaign receipt before a model output exists", () => {
  const receipt: NodeReceipt = {
    action: "action",
    arguments: {},
    completed_at: null,
    current: true,
    identity: "identity",
    node: "train",
    outputs: {},
    result: {},
    revision: 1,
    started_at: null,
    state: "waiting",
    tool: "training",
  };
  expect(
    trainingWork({
      ...receipt,
      outputs: {},
      result: { id: "campaign", trials: [{ job: "job-1" }, { job: "job-2" }] },
      state: "waiting",
    })
  ).toEqual({ campaign: "campaign", job: "job-1" });
  expect(
    trainingWork({
      ...receipt,
      outputs: { model: { campaign: "selected", job: "retained", kind: "model" } },
      result: { id: "campaign", trials: [{ job: "job-1" }] },
      state: "completed",
    })
  ).toEqual({ campaign: "selected", job: "retained" });
});
