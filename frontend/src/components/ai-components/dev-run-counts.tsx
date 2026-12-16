export function devRunCounts(result: unknown): { modelCalls: number; toolCalls: number } | null {
  if (!result || typeof result !== "object") return null;
  const usage = (result as { usage?: unknown }).usage;
  if (!usage || typeof usage !== "object") return null;
  const row = usage as Record<string, unknown>;
  if (typeof row.decision_attempts !== "number" || typeof row.tool_calls !== "number") return null;
  return { modelCalls: row.decision_attempts, toolCalls: row.tool_calls };
}

export function DevRunCounts({ result }: { result: unknown }) {
  const counts = devRunCounts(result);
  if (!counts) return null;
  return (
    <div
      className="pointer-events-none sticky top-0 z-30 flex justify-end px-4 pt-3"
      data-slot="dev-run-counts"
    >
      <p className="m-0 flex items-center gap-3 rounded-sm border border-border/70 bg-card px-2.5 py-1 text-xs text-muted-foreground">
        <span>Model calls {counts.modelCalls}</span>
        <span>Tool calls {counts.toolCalls}</span>
      </p>
    </div>
  );
}
