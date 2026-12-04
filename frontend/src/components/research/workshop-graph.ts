import type { DatasetPreparation, PreparationNode } from "@/openapi";
import type { BlockKind, ExperimentDocument, NodeReceipt } from "./document";

export const isWorkshopStep = (kind: BlockKind | undefined) =>
  ["data", "transform", "check_data", "split"].includes(kind ?? "");

export function workshopStepCells(
  document: ExperimentDocument,
  receipts: NodeReceipt[],
  id: string
) {
  const resolve = (id: string, port?: string, seen = new Set<string>()): string[] => {
    if (seen.has(id)) return [];
    const next = new Set(seen).add(id);
    const node = document.nodes.find((node) => node.id === id);
    if (!node || !isWorkshopStep(node.kind)) return [];
    const receipt = receipts.filter((item) => item.current && item.node === id).at(-1);
    const outputs = receipt?.outputs ?? {};
    const cells = (port ? [outputs[port]] : Object.values(outputs)).flatMap((output) =>
      output?.kind === "data" && typeof output.cell === "string" ? [output.cell] : []
    );
    if (cells.length || Object.values(outputs).some((output) => output.kind === "data"))
      return cells;
    if (typeof node.config.cell === "string") return [node.config.cell];
    if (node.kind !== "check_data") return [];
    return document.edges
      .filter((edge) => edge.target === id && edge.input === "data")
      .flatMap((edge) => resolve(edge.source, edge.output, next));
  };
  const consumers = document.edges.filter(
    (edge) =>
      edge.source === id &&
      !isWorkshopStep(document.nodes.find((node) => node.id === edge.target)?.kind)
  );
  return new Set(
    consumers.length ? consumers.flatMap((edge) => resolve(id, edge.output)) : resolve(id)
  );
}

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

export function preparationCells(
  preparation: DatasetPreparation,
  cells: Set<string>
): DatasetPreparation {
  return {
    ...preparation,
    edges: preparation.edges.filter((edge) => cells.has(edge.source) && cells.has(edge.target)),
    nodes: preparation.nodes.filter((entry) => cells.has(entry.cell.id)),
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

export function workshopCanvasDocument(document: ExperimentDocument, receipts: NodeReceipt[]) {
  const owners = new Map<string, string>();
  const splitNodes = new Map(
    document.nodes.filter((node) => node.kind === "split").map((node) => [node.id, node])
  );
  const portId = (id: string, port: string) => `dataset:${id}:${port}`;
  const nodes = document.nodes.flatMap((node) => {
    if (!splitNodes.has(node.id)) return [node];
    const ports = [
      ...new Set(
        document.edges.filter((edge) => edge.source === node.id).map((edge) => edge.output)
      ),
    ];
    const receipt = receipts.filter((item) => item.current && item.node === node.id).at(-1);
    return ports.map((port) => {
      const id = portId(node.id, port);
      owners.set(id, node.id);
      const output = receipt?.outputs[port];
      return {
        ...node,
        config: output?.kind === "data" && typeof output.cell === "string" ? { ...output } : {},
        id,
        kind: "data" as const,
        operation: null,
        title:
          { development: "Development data", final: "Final holdout data", train: "Training data" }[
            port
          ] ?? port,
      };
    });
  });
  return {
    document: {
      edges: document.edges
        .filter((edge) => !splitNodes.has(edge.target))
        .map((edge) =>
          splitNodes.has(edge.source)
            ? { ...edge, output: "data", source: portId(edge.source, edge.output) }
            : edge
        ),
      nodes,
    },
    owners,
  };
}
