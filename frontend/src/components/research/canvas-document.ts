import { BLOCKS, type ExperimentBlock, type ExperimentDocument } from "./document";

export interface EditorBlock extends Omit<ExperimentBlock, "config" | "operation"> {
  parameters: string;
  tool: string;
  arguments: string;
}
export function toEditorBlock(block: ExperimentBlock): EditorBlock {
  return {
    ...block,
    arguments: JSON.stringify(block.operation?.arguments ?? {}, null, 2),
    parameters: JSON.stringify(block.config, null, 2),
    tool: block.operation?.tool ?? "",
  };
}
export function fromEditorBlock(block: EditorBlock): ExperimentBlock {
  const config: unknown = JSON.parse(block.parameters);
  const args: unknown = JSON.parse(block.arguments);
  if (
    !config ||
    typeof config !== "object" ||
    Array.isArray(config) ||
    !args ||
    typeof args !== "object" ||
    Array.isArray(args)
  )
    throw new Error(`${block.title}: parameters and arguments must be JSON objects`);
  const { parameters: _, arguments: __, tool, ...rest } = block;
  return {
    ...rest,
    config: config as Record<string, unknown>,
    operation: tool ? { arguments: args as Record<string, unknown>, tool } : null,
  };
}

export function blockPorts(
  node: ExperimentBlock,
  direction: "inputs" | "outputs"
): Record<string, string> {
  if (node.kind === "component") {
    const ports = node.config.ports as Record<string, Record<string, string>> | undefined;
    return ports?.[direction] ?? {};
  }
  return BLOCKS[node.kind][direction === "inputs" ? "inputTypes" : "outputTypes"];
}

export function availableBindings(document: ExperimentDocument, target: string, input: string) {
  const targetNode = document.nodes.find((node) => node.id === target);
  const inputType = targetNode ? blockPorts(targetNode, "inputs")[input] : undefined;
  const downstream = new Set([target]);
  const visit = (id: string) => {
    for (const edge of document.edges.filter((edge) => edge.source === id)) {
      if (!downstream.has(edge.target)) {
        downstream.add(edge.target);
        visit(edge.target);
      }
    }
  };
  visit(target);
  return document.nodes
    .filter((node) => !downstream.has(node.id))
    .flatMap((node) =>
      Object.keys(blockPorts(node, "outputs"))
        .filter((port) => blockPorts(node, "outputs")[port] === inputType)
        .map((output) => ({ label: `${node.title} · ${output}`, output, source: node.id }))
    );
}
