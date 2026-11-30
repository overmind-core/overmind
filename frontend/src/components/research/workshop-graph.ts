import type { DatasetPreparation, PreparationNode } from "@/openapi";
import type { ExperimentDocument, NodeReceipt } from "./document";

export function workshopReferences(
  document: ExperimentDocument,
  receipts: NodeReceipt[],
  sources: { cell: string; dataset: string }[] = []
) {
  const references: Record<string, unknown>[] = document.nodes
    .filter((node) => node.kind === "data")
    .map((node) => ({
      ...sources.find((source) => source.cell === node.config.cell),
      ...node.config,
    }));
  for (const receipt of receipts)
    if (receipt.current)
      for (const output of Object.values(receipt.outputs))
        if (output.kind === "data") references.push(output);
  return references
    .filter(
      (ref): ref is Record<string, unknown> & { dataset: string; cell: string } =>
        typeof ref.dataset === "string" && typeof ref.cell === "string"
    )
    .filter((ref, index, all) => all.findIndex((r) => r.cell === ref.cell) === index);
}

export function combinePreparations(preparations: DatasetPreparation[]): DatasetPreparation {
  const nodes = new Map<string, PreparationNode>();
  const edges = new Map<string, DatasetPreparation["edges"][number]>();
  for (const preparation of preparations) {
    for (const node of preparation.nodes) nodes.set(node.cell.id, node);
    for (const edge of preparation.edges) edges.set(`${edge.source}:${edge.target}`, edge);
  }
  return {
    edges: [...edges.values()],
    nodes: [...nodes.values()],
    selected: preparations[0]?.selected ?? null,
  };
}

export function preparationLineage(
  preparation: DatasetPreparation,
  cells: Set<string>
): DatasetPreparation {
  const retained = new Set(cells);
  let changed = true;
  while (changed) {
    changed = false;
    for (const edge of preparation.edges) {
      if (retained.has(edge.target) && !retained.has(edge.source)) {
        retained.add(edge.source);
        changed = true;
      }
    }
  }
  return {
    ...preparation,
    edges: preparation.edges.filter(
      (edge) => retained.has(edge.source) && retained.has(edge.target)
    ),
    nodes: preparation.nodes.filter((entry) => retained.has(entry.cell.id)),
  };
}

export function workshopDeckOutput(
  preparation: DatasetPreparation,
  referencedCells: string[] = []
) {
  const referenced = referencedCells.flatMap((id) =>
    preparation.nodes.filter((entry) => entry.cell.id === id)
  );
  const selected = preparation.nodes.find((entry) => entry.cell.id === preparation.selected);
  const terminal = preparation.nodes.filter(
    (entry) => !preparation.edges.some((edge) => edge.source === entry.cell.id)
  );
  return (
    referenced.find((entry) => entry.role === "train") ??
    referenced.at(-1) ??
    preparation.nodes.find((entry) => entry.role === "train") ??
    terminal.find((entry) => entry === selected) ??
    terminal.at(-1) ??
    selected ??
    preparation.nodes.at(-1)
  );
}

export function workshopLevels(preparation: DatasetPreparation) {
  const depth = new Map(preparation.nodes.map((entry) => [entry.cell.id, 0]));
  // Bound traversal so malformed cyclic lineage cannot hang the canvas.
  for (let pass = 0; pass < preparation.nodes.length; pass++) {
    let changed = false;
    for (const edge of preparation.edges) {
      const next = (depth.get(edge.source) ?? 0) + 1;
      if (depth.has(edge.target) && next > (depth.get(edge.target) ?? 0)) {
        depth.set(edge.target, next);
        changed = true;
      }
    }
    if (!changed) break;
  }
  return [...new Set(depth.values())]
    .sort((a, b) => a - b)
    .map((level) => preparation.nodes.filter((entry) => depth.get(entry.cell.id) === level));
}
