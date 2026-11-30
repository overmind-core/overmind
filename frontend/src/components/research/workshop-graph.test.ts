// covers: console-logic
import { expect, it } from "vitest";

import { CellFromJSON, type DatasetPreparation } from "@/openapi";
import type { ExperimentDocument } from "./document";
import {
  combinePreparations,
  preparationLineage,
  workshopDeckOutput,
  workshopReferences,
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

it("keeps source and transformation cells connected to a pinned output without pulling later experiments into its group", () => {
  const later = { ...preparation.nodes[1], cell: { ...preparation.nodes[1].cell, id: "later" } };
  const full = {
    ...preparation,
    edges: [
      ...preparation.edges,
      { kind: "split" as const, source: "new-training-partition", target: "later", value: "train" },
    ],
    nodes: [...preparation.nodes, later],
  };
  const group = preparationLineage(full, new Set(["new-training-partition"]));
  expect(group.nodes.map((entry) => entry.cell.id)).toEqual([
    "source-cell",
    "new-training-partition",
  ]);
  expect(group.edges).toEqual(preparation.edges);
  expect(
    preparationLineage(full, new Set(["source-cell"])).nodes.map((entry) => entry.cell.id)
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
