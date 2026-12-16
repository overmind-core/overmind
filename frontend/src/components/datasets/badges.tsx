import { Link } from "@tanstack/react-router";

import { Icon } from "@/components/ui/icons";
import type { UsedVersionInfo } from "@/hooks/use-datasets";
import { cn } from "@/lib/utils";

export const SOURCE_KIND_LABEL: Record<string, string> = {
  file: "File",
  llm_calls: "LLM calls",
  pending: "Pending",
  traces: "Traces",
};

/** Back-link from a run, job or experiment to the exact version it read. */
export function UsedVersionChip({
  info,
  datasetName,
  className,
}: {
  info: UsedVersionInfo | null;
  datasetName?: string | null;
  className?: string;
}) {
  if (!info) return null;
  const label = datasetName?.trim() ? `${datasetName.trim()} ${info.version}` : info.version;
  return (
    <Link
      className={cn(
        "platform-chip inline-flex h-6 max-w-full items-center gap-1 rounded-sm border border-border/70 bg-card px-1.5 font-mono text-xs text-foreground hover:bg-accent/60",
        className
      )}
      params={{ datasetId: info.datasetId }}
      search={{ cell: info.id }}
      title={`${info.rows.toLocaleString()} rows · ${info.title}`}
      to="/datasets/$datasetId"
    >
      <Icon.dataset className="size-3 shrink-0 text-muted-foreground" />
      <span className="truncate">{label}</span>
      <Icon.lock className="size-3 shrink-0 text-muted-foreground" />
    </Link>
  );
}
