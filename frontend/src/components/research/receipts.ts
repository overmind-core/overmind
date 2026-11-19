import type { ExperimentRun, NodeReceipt } from "./document";

export function experimentReceipts(
  runs: ExperimentRun[],
  identities: Record<string, string> | undefined,
  changed: Set<string> | null
): NodeReceipt[] {
  const attempts = [...runs].reverse().flatMap((run) => run.nodes);
  const latest = new Map<string, string>();
  for (const receipt of attempts) {
    if (receipt.identity === identities?.[receipt.node]) latest.set(receipt.node, receipt.action);
  }
  return attempts.map((receipt) => ({
    ...receipt,
    current:
      changed !== null && !changed.has(receipt.node) && latest.get(receipt.node) === receipt.action,
  }));
}
