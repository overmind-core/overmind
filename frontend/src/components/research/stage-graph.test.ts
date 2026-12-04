// covers: console-logic
import { expect, it } from "vitest";

import { fromEditorBlock, toEditorBlock } from "./canvas-document";
import type { ExperimentBlock, ExperimentDocument, NodeReceipt } from "./document";
import { stageGraph, stageMembers, stageRun } from "./stage-graph";

const block = (id: string, kind: ExperimentBlock["kind"]): ExperimentBlock => ({
  config: { model: id },
  id,
  kind,
  notes: "",
  operation: null,
  position: { x: 0, y: 0 },
  title: id,
});
const document: ExperimentDocument = {
  edges: [
    { input: "data", output: "data", source: "data", target: "prediction-a" },
    { input: "data", output: "data", source: "data", target: "prediction-b" },
    { input: "predictions", output: "predictions", source: "prediction-a", target: "score-a" },
    { input: "predictions", output: "predictions", source: "prediction-b", target: "score-b" },
    { input: "scores", output: "scores", source: "score-a", target: "compare" },
    { input: "baseline", output: "scores", source: "score-b", target: "compare" },
    { input: "scores", output: "scores", source: "compare", target: "deploy" },
  ],
  nodes: [
    block("data", "data"),
    block("train", "train"),
    block("prediction-a", "predict"),
    block("prediction-b", "predict"),
    block("score-a", "evaluate"),
    block("score-b", "evaluate"),
    block("compare", "compare"),
    block("deploy", "publish"),
  ],
};
it("groups peer evaluations while retaining their exact execution connections", () => {
  const snapshot = structuredClone(document);
  const view = stageGraph(document);
  expect(view.steps.filter((step) => ["score-a", "score-b"].includes(step.id))).toHaveLength(1);
  expect(
    view.edges.filter((edge) => edge.source === "data" && edge.target.startsWith("prediction"))
  ).toHaveLength(2);
  expect(stageMembers(document, "score-a").map((node) => node.id)).toEqual(["score-a", "score-b"]);
  expect(
    view.edges
      .filter((edge) => edge.target === "compare")
      .map((edge) => [edge.source, edge.sourcePort, edge.targetPort])
  ).toEqual([
    ["score-a", "score-a:scores", "scores"],
    ["score-a", "score-b:scores", "baseline"],
  ]);
  expect(document).toEqual(snapshot);
  const edit = toEditorBlock(document.nodes[2]);
  edit.parameters = '{"temperature":0.1}';
  const next = {
    ...document,
    nodes: document.nodes.map((node) => (node.id === edit.id ? fromEditorBlock(edit) : node)),
  };
  expect(next.nodes[3]).toEqual(snapshot.nodes[3]);
  expect(next.edges).toEqual(snapshot.edges);
  expect(stageGraph(next).steps.map((step) => step.id)).toEqual(view.steps.map((step) => step.id));
});
it("does not group evaluations across an intervening training or decision step", () => {
  const flow: ExperimentDocument = {
    edges: [
      { input: "data", output: "scores", source: "before", target: "training" },
      { input: "model", output: "model", source: "training", target: "after" },
    ],
    nodes: [block("before", "evaluate"), block("training", "train"), block("after", "evaluate")],
  };
  expect(stageGraph(flow).steps.map((step) => step.id)).toEqual(["before", "training", "after"]);
});
it("keeps the holdout input distinct inside the benchmark node", () => {
  const flow: ExperimentDocument = {
    edges: [
      { input: "data", output: "development", source: "split", target: "benchmark" },
      { input: "data", output: "final", source: "split", target: "qualification" },
    ],
    nodes: [
      block("split", "split"),
      block("benchmark", "evaluate"),
      block("qualification", "qualify"),
    ],
  };
  const graph = stageGraph(flow);
  expect(graph.steps.map((step) => step.id)).toEqual(["split", "benchmark"]);
  expect(graph.edges.map((edge) => [edge.sourcePort, edge.target, edge.targetPort])).toEqual([
    ["development", "benchmark", "data:split:development"],
    ["final", "benchmark", "data:split:final"],
  ]);
});
it("keeps a connected training program visible and inspectable", () => {
  const view = stageGraph({
    edges: [{ input: "program", output: "program", source: "code", target: "fit" }],
    nodes: [block("code", "program"), block("fit", "train")],
  });
  expect(view.steps.map((step) => step.id)).toEqual(["code", "fit"]);
  expect(view.edges).toEqual([
    {
      id: "code:program->fit:program",
      source: "code",
      sourcePort: "program",
      target: "fit",
      targetPort: "program",
    },
  ]);
});
it("does not present a stage as complete using stale or partial evidence", () => {
  const nodes = document.nodes.filter((node) => node.kind === "evaluate");
  const receipt = (node: string, current: boolean, state: string): NodeReceipt => ({
    action: node,
    arguments: {},
    completed_at: null,
    current,
    identity: node,
    node,
    outputs: {},
    result: {},
    revision: 1,
    started_at: null,
    state,
    tool: "training",
  });
  expect(
    stageRun(nodes, [receipt("score-a", true, "completed"), receipt("score-b", false, "completed")])
  ).toBeUndefined();
  expect(
    stageRun(nodes, [receipt("score-a", true, "completed"), receipt("score-b", true, "running")])
  ).toEqual({ status: "running" });
  for (const state of ["accepted", "awaiting_output"]) {
    expect(
      stageRun(nodes, [receipt("score-a", true, "completed"), receipt("score-b", true, state)])
    ).toMatchObject({ status: "running" });
  }
  expect(stageRun(nodes, [receipt("score-a", true, "pending")])).toEqual({
    label: "Waiting",
    status: "idle",
  });
  expect(
    stageRun(nodes, [receipt("score-a", true, "completed"), receipt("score-b", true, "completed")])
  ).toEqual({ status: "done" });
});

it("shows only consumed datasets, with preparation lineage hidden and consumer ports intact", () => {
  const flow: ExperimentDocument = {
    edges: [
      { input: "data", output: "data", source: "source", target: "prepare" },
      { input: "data", output: "data", source: "prepare", target: "check" },
      { input: "data", output: "data", source: "check", target: "split" },
      { input: "data", output: "train", source: "split", target: "train" },
      { input: "development", output: "development", source: "split", target: "train" },
      { input: "data", output: "final", source: "split", target: "eval" },
    ],
    nodes: [
      block("source", "data"),
      block("prepare", "transform"),
      block("check", "check_data"),
      block("split", "split"),
      block("train", "train"),
      block("eval", "evaluate"),
      block("unused", "data"),
    ],
  };
  const graph = stageGraph(flow);
  expect(graph.steps.map((step) => step.id)).toEqual(["split", "train", "eval"]);
  expect(
    graph.edges.map((edge) => [edge.source, edge.sourcePort, edge.target, edge.targetPort])
  ).toEqual([
    ["split", "train", "train", "data"],
    ["split", "development", "train", "development"],
    ["split", "final", "eval", "data"],
  ]);
  expect(flow.nodes).toHaveLength(7);
});
