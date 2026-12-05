// covers: console-logic
import { expect, it } from "vitest";

import {
  availableBindings,
  bindInput,
  fromEditorBlock,
  inputBindings,
  toEditorBlock,
} from "./canvas-document";
import type { ExperimentDocument } from "./document";

const document: ExperimentDocument = {
  edges: [{ input: "data", output: "data", source: "source", target: "prepare" }],
  nodes: [
    {
      config: { cell: "exact-cell", fingerprint: "exact-hash" },
      id: "source",
      kind: "data",
      notes: "",
      operation: null,
      position: { x: 10, y: 20 },
      title: "Cases",
    },
    {
      config: { seed: 37 },
      id: "prepare",
      kind: "transform",
      notes: "Preserve groups",
      operation: {
        arguments: { code: "print(inputs['data'])", operation: "python" },
        tool: "workspace",
      },
      position: { x: 480, y: 20 },
      title: "Prepare",
    },
  ],
};
it("retains code and exact connected data identities when a variant is edited", () => {
  const variants = document.nodes.map(toEditorBlock);
  variants[1].parameters = '{"seed":42}';
  const saved = variants.map(fromEditorBlock);
  expect(saved[0]).toEqual(document.nodes[0]);
  expect(saved[1].config).toEqual({ seed: 42 });
  expect(saved[1].operation).toEqual(document.nodes[1].operation);
  expect(saved[1].id).toBe(document.nodes[1].id);
});
it("refuses partially edited configuration rather than silently replacing it", () => {
  const variant = toEditorBlock(document.nodes[1]);
  variant.parameters = '{"seed":';
  expect(() => fromEditorBlock(variant)).toThrow();
  expect(variant.parameters).toBe('{"seed":');
});

it("only offers compatible upstream bindings and prevents feedback cycles", () => {
  const training: ExperimentDocument = {
    edges: [
      ...document.edges,
      { input: "data", output: "data", source: "prepare", target: "train" },
    ],
    nodes: [
      ...document.nodes,
      { ...document.nodes[1], id: "train", kind: "train", title: "Train" },
      { ...document.nodes[0], id: "model", kind: "model", title: "Base model" },
    ],
  };
  expect(availableBindings(training, "train", "model").map((item) => item.source)).toEqual([
    "model",
  ]);
  expect(availableBindings(training, "prepare", "data").map((item) => item.source)).toEqual([
    "source",
  ]);
  expect(availableBindings(training, "source", "data")).toEqual([]);
});

it("only offers checkpoints as benchmark model inputs", () => {
  const source = document.nodes[0];
  const experiment: ExperimentDocument = {
    ...document,
    edges: [],
    nodes: [
      { ...source, config: { model: "catalogue/base" }, id: "base", kind: "model" },
      { ...source, config: { _checkpoint: { job: "trained-job" } }, id: "saved", kind: "model" },
      { ...source, id: "train", kind: "train" },
      {
        ...source,
        id: "benchmark",
        kind: "evaluate",
        operation: { arguments: { operation: "run" }, tool: "benchmark" },
      },
    ],
  };

  expect(
    availableBindings(experiment, "benchmark", "model").map((option) => option.source)
  ).toEqual(["saved", "train"]);
});

it("edits collection bindings individually without dropping other candidates", () => {
  const comparison: ExperimentDocument = {
    edges: ["first", "second"].map((source) => ({
      input: "scores",
      output: "scores",
      source,
      target: "compare",
    })),
    nodes: [
      ...["first", "second", "third"].map((id) => ({
        ...document.nodes[0],
        id,
        kind: "evaluate" as const,
      })),
      { ...document.nodes[1], id: "compare", kind: "compare" },
    ],
  };
  expect(
    inputBindings(comparison, "compare").find((input) => input.port === "scores")?.values
  ).toEqual(["first:scores", "second:scores"]);
  const replaced = bindInput(comparison, "compare", "scores", "third:scores", "first:scores");
  expect(replaced.edges.map((edge) => edge.source)).toEqual(["second", "third"]);
  const removed = bindInput(replaced, "compare", "scores", "", "second:scores");
  expect(removed.edges.map((edge) => edge.source)).toEqual(["third"]);
  const added = bindInput(removed, "compare", "scores", "first:scores");
  expect(added.edges.map((edge) => edge.source)).toEqual(["third", "first"]);
});

it("removes declared outputs with their node while retaining other outputs and parameters in nested recipes", async () => {
  const { removeNode, recipeAt, replaceRecipe } = await import("./canvas-document");
  const recipe: ExperimentDocument = {
    ...document,
    outputs: {
      input: { node: "source", port: "data" },
      prepared: { node: "prepare", port: "data" },
    },
    parameters: { seed: { default: 37, type: "integer" } },
  };
  const parent: ExperimentDocument = {
    edges: [],
    nodes: [{ ...document.nodes[0], config: { recipe }, id: "sub", kind: "map" }],
    outputs: { result: { node: "sub", port: "prepared" } },
  };
  const changed = replaceRecipe(parent, ["sub"], removeNode(recipe, "prepare"));
  const nested = recipeAt(changed, ["sub"])!;
  expect(nested.nodes.map((node) => node.id)).toEqual(["source"]);
  expect(nested.edges).toEqual([]);
  expect(nested.outputs).toEqual({ input: { node: "source", port: "data" } });
  expect(nested.parameters).toEqual(recipe.parameters);
  expect(parent.nodes[0].config.recipe).toEqual(recipe);
  expect(changed.outputs).toEqual(parent.outputs);
});
