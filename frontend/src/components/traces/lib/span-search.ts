import type { SpanTreeNode } from "./tree-building";

export function spanTypeLabel(type: unknown): string {
  const kind = typeof type === "string" ? type.trim().toLowerCase() : "";
  if (kind === "llm_call" || kind === "llm") return "Model";
  if (kind === "tool_call" || kind === "tool") return "Tool";
  return kind ? kind[0].toUpperCase() + kind.slice(1).replaceAll("_", " ") : "Span";
}

export function searchSpanIds(roots: SpanTreeNode[], search: string): Set<string> | null {
  const query = search.trim().toLowerCase();
  if (!query) return null;
  const types = new Set(["Tool", "Model", "Function", "Workflow", "Span"]);
  const collectTypes = (nodes: SpanTreeNode[]) => {
    for (const { span, children } of nodes) {
      types.add(spanTypeLabel(span.spanType ?? span.spanAttributes["overmind.span.type"]));
      collectTypes(children);
    }
  };
  collectTypes(roots);
  const type = spanTypeLabel(query);
  const typeOnly = types.has(type);
  const ids = new Set<string>();
  const visit = (node: SpanTreeNode): boolean => {
    const childrenMatch = node.children.map(visit).some(Boolean);
    const { span } = node;
    const matches = typeOnly
      ? spanTypeLabel(span.spanType ?? span.spanAttributes["overmind.span.type"]) === type
      : [span.name, span.scopeName, node.id, span.model].some((value) =>
          value?.toLowerCase().includes(query)
        );
    if (matches || (!typeOnly && childrenMatch)) ids.add(node.id);
    return matches || childrenMatch;
  };
  roots.forEach(visit);
  return ids;
}

export function visibleSpanChildren(
  nodes: SpanTreeNode[],
  visible: Set<string> | null
): SpanTreeNode[] {
  if (!visible) return nodes;
  return nodes.flatMap((node) =>
    visible.has(node.id) ? [node] : visibleSpanChildren(node.children, visible)
  );
}
