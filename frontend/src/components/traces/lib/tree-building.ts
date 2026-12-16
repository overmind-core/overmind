import type { SpanRow } from "@/hooks/use-traces";

export interface SpanTreeNode {
  id: string;
  span: SpanRow;
  children: SpanTreeNode[];
  parentSource?: "delegation";
}

export function buildSpanTree(spans: SpanRow[]): SpanTreeNode[] {
  if (!spans || spans.length === 0) return [];

  const idMap = new Map<string, SpanTreeNode>();

  for (const span of spans) {
    const id = span.spanId;
    if (!id) continue;
    idMap.set(id, { children: [], id, span });
  }

  const delegations = new Map<string, SpanTreeNode[]>();
  const delegationKey = (span: SpanRow) => {
    const action = span.spanAttributes["research.action.id"];
    const assignment = span.spanAttributes["research.assignment.id"];
    return typeof action === "string" && action && typeof assignment === "string" && assignment
      ? JSON.stringify([span.traceId, assignment, action])
      : null;
  };
  for (const node of idMap.values()) {
    if (
      node.span.name !== "research.action" ||
      node.span.spanAttributes["research.action.tool"] !== "workshop"
    )
      continue;
    const key = delegationKey(node.span);
    if (key) delegations.set(key, [...(delegations.get(key) ?? []), node]);
  }

  const roots: SpanTreeNode[] = [];
  for (const span of spans) {
    const id = span.spanId;
    if (!id) continue;
    const node = idMap.get(id)!;
    let parentId = span.parentSpanId;
    const recordedParent = parentId ? idMap.get(parentId) : undefined;
    // Async Workshop calls were attached to the assignment; the delegation ID
    // records their owning action without guessing ancestry from time overlap.
    if (
      span.name?.startsWith("research.workshop.") &&
      recordedParent?.span.name === "research.assignment"
    ) {
      const key = delegationKey(span);
      const candidates = key ? delegations.get(key) : undefined;
      const delegation = candidates?.length === 1 ? candidates[0] : undefined;
      if (delegation && delegation.span.parentSpanId === parentId && delegation.id !== node.id) {
        parentId = delegation.id;
        node.parentSource = "delegation";
      }
    }
    if (!parentId || !idMap.has(parentId)) {
      roots.push(node);
    } else {
      const parent = idMap.get(parentId)!;
      parent.children.push(node);
    }
  }

  const sortByStart = (nodes: SpanTreeNode[]) => {
    nodes.sort((a, b) => a.span.startTimeUnixNano - b.span.startTimeUnixNano);
    for (const n of nodes) {
      sortByStart(n.children);
    }
  };
  sortByStart(roots);

  return roots;
}

export interface SpanTreeRollup {
  totalTokens: number | null;
  totalCost: number | null;
  hasError: boolean;
}

/**
 * A node's own attribute always wins (the SDK already aggregated when it set the
 * field); children are only summed when the node itself carries no value.
 */
export function rollupSubtree(node: SpanTreeNode): SpanTreeRollup {
  const ownTokens = node.span.totalTokens;
  const ownCost = node.span.totalCost;
  let childTokens = 0;
  let childCost = 0;
  let sawChildToken = false;
  let sawChildCost = false;
  let hasError = node.span.statusCode === 2;

  for (const child of node.children) {
    const rollup = rollupSubtree(child);
    if (rollup.totalTokens != null) {
      childTokens += rollup.totalTokens;
      sawChildToken = true;
    }
    if (rollup.totalCost != null) {
      childCost += rollup.totalCost;
      sawChildCost = true;
    }
    if (rollup.hasError) hasError = true;
  }

  return {
    hasError,
    totalCost: ownCost ?? (sawChildCost ? childCost : null),
    totalTokens: ownTokens ?? (sawChildToken ? childTokens : null),
  };
}

export function collectAllNodeIds(nodes: SpanTreeNode[]): string[] {
  const ids: string[] = [];
  function walk(n: SpanTreeNode) {
    ids.push(n.id);
    n.children.forEach(walk);
  }
  nodes.forEach(walk);
  return ids;
}

export function traceWindow(spans: SpanRow[]) {
  let start = Infinity;
  let end = 0;
  for (const span of spans) {
    if (!Number.isFinite(span.startTimeUnixNano) || span.startTimeUnixNano <= 0) continue;
    start = Math.min(start, span.startTimeUnixNano);
    const duration = Number.isFinite(span.durationNano) ? Math.max(0, span.durationNano) : 0;
    end = Math.max(end, span.startTimeUnixNano + duration);
  }
  return { elapsed: end > start ? end - start : 0, start };
}
