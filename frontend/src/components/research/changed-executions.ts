import { hashKey } from "@tanstack/react-query";

import type { ExperimentDocument } from "./document";

function signatures(document: ExperimentDocument) {
  return new Map(
    document.nodes.map((node) => {
      const inputs = document.edges
        .filter((edge) => edge.target === node.id)
        .map((edge) => [edge.input, edge.output, edge.source])
        .sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b)));
      return [node.id, hashKey([node.kind, node.config, node.operation, inputs])];
    })
  );
}

// Saved evidence uses server identities; draft edits also invalidate dependent nodes.
export function changedExecutions(before: ExperimentDocument, after: ExperimentDocument) {
  const previous = signatures(before);
  const changed = new Set(
    [...signatures(after)].filter(([id, value]) => previous.get(id) !== value).map(([id]) => id)
  );
  for (const source of changed)
    for (const edge of after.edges) if (edge.source === source) changed.add(edge.target);
  return changed;
}
