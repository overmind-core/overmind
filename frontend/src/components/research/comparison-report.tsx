// Summary hierarchy adapted from AI SDK Agents change-impact; see NOTICE.md.
import { useMemo } from "react";

import type { ColumnDef } from "@tanstack/react-table";

import { MetricBars } from "@/components/evaluations/metric-bars";
import {
  nativeMetricLabel,
  nativePercentageMetrics,
} from "@/components/model-workflows/comparison-metrics";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { DataTable } from "@/components/ui/data-table";
import { Icon } from "@/components/ui/icons";
import { cn } from "@/lib/utils";
import type { NodeReceipt } from "./document";

export interface ComparisonRow {
  input: Record<string, unknown>;
  value: number | null;
  eligible: boolean;
  baseline: boolean;
  reason: string;
}
export interface ComparisonEvidence {
  metric: string;
  direction: string;
  outcome: string;
  baseline: number | null;
  delta: number | null;
  selected: ComparisonRow | null;
  reports: ComparisonRow[];
  coverage: { complete: boolean; measured: number; candidates: number };
  data: string;
  phase: string;
  protocol: string;
  fingerprint: string;
  policy: Record<string, unknown>;
}
const outcomes: Record<string, string> = {
  baseline_best: "Baseline remains best",
  candidate_selected: "Candidate selected",
  insufficient_evidence: "Insufficient comparable evidence",
  no_qualifier: "No candidate meets the criteria",
  tie: "Candidates tied",
};
export function comparisonEvidence(receipt?: NodeReceipt): ComparisonEvidence | undefined {
  const value = receipt?.outputs.scores;
  return value && typeof value.outcome === "string" && Array.isArray(value.reports)
    ? (value as unknown as ComparisonEvidence)
    : undefined;
}
export function comparisonMetric(path: string) {
  const parts = path.replaceAll("/", ".").split(".");
  const name = parts.at(-1) === "mean" ? parts.at(-2)! : parts.at(-1)!;
  const percentage = nativePercentageMetrics.has(name);
  return {
    format: (value: number | null | undefined, delta = false) => {
      if (value == null || !Number.isFinite(value)) return "Unavailable";
      const prefix = delta && value > 0 ? "+" : "";
      return `${prefix}${percentage ? (value * 100).toFixed(1) : Number(value.toPrecision(4))}${percentage ? (delta ? " pp" : "%") : ""}`;
    },
    label: nativeMetricLabel(name),
    percentage,
  };
}
function label(row: ComparisonRow, index: number) {
  if (row.baseline) return "Baseline";
  const model = row.input.model;
  if (typeof model === "string") return model;
  if (model && typeof model === "object") {
    const value = model as Record<string, unknown>;
    if (typeof value.name === "string") return value.name;
    if (typeof value.model === "string") return value.model;
    if (typeof value.job === "string") return `Training ${value.job.slice(0, 8)}`;
  }
  return `Candidate ${index + 1}`;
}
export function ComparisonReport({
  evidence,
  onInspect,
  expanded = false,
}: {
  evidence: ComparisonEvidence;
  onInspect?: () => void;
  expanded?: boolean;
}) {
  const metric = comparisonMetric(evidence.metric);
  const rows = useMemo(
    () =>
      evidence.reports
        .map((row, index) => ({ ...row, key: String(index), name: label(row, index) }))
        .sort((a, b) => {
          if (a.value == null) return b.value == null ? 0 : 1;
          if (b.value == null) return -1;
          return (a.value - b.value) * (evidence.direction === "minimize" ? 1 : -1);
        }),
    [evidence]
  );
  const score = evidence.selected?.value;
  const improvement =
    evidence.delta == null
      ? undefined
      : evidence.delta * (evidence.direction === "minimize" ? -1 : 1);
  const columns = useMemo<ColumnDef<(typeof rows)[number]>[]>(
    () => [
      { accessorKey: "name", header: "Candidate" },
      {
        accessorKey: "value",
        cell: ({ row }) => metric.format(row.original.value),
        header: metric.label,
      },
      {
        cell: ({ row }) =>
          metric.format(
            row.original.value != null && evidence.baseline != null
              ? row.original.value - evidence.baseline
              : null,
            true
          ),
        header: "From baseline",
        id: "delta",
      },
      {
        cell: ({ row }) => (row.original.eligible ? "Eligible" : row.original.reason),
        header: "Criteria",
        id: "eligibility",
      },
    ],
    [metric.label, metric.format, evidence.baseline]
  );
  return (
    <Card className="flex w-full min-w-0 flex-col gap-3 rounded-md p-3">
      <div className="flex h-6 items-center gap-2 animate-in fade-in-0 slide-in-from-bottom-2 duration-300 motion-reduce:animate-none">
        <span className="flex size-6 items-center justify-center rounded-md bg-cat-6/10 text-cat-6">
          <Icon.diff className="size-3.5" />
        </span>
        <h3 className="min-w-0 flex-1 truncate text-xs font-medium">Comparison</h3>
        {onInspect && (
          <Button
            aria-label="Inspect comparison"
            onClick={onInspect}
            size="icon-xs"
            variant="ghost"
          >
            <Icon.expand />
          </Button>
        )}
      </div>
      <div aria-live="polite" className="space-y-1">
        <p className="text-xs font-medium">{outcomes[evidence.outcome] ?? evidence.outcome}</p>
        {score != null && (
          <div className="flex flex-wrap items-baseline gap-2">
            <span className="text-2xl tabular-nums">{metric.format(score)}</span>
            <span className="text-xs text-muted-foreground">{metric.label}</span>
          </div>
        )}
        {evidence.baseline != null && (
          <p className="text-xs text-muted-foreground">
            Baseline {metric.format(evidence.baseline)}
            {score != null && evidence.delta != null && (
              <>
                {" "}
                ·{" "}
                <span
                  className={cn(
                    improvement && improvement > 0
                      ? "text-success"
                      : improvement && improvement < 0
                        ? "text-warning"
                        : "text-muted-foreground"
                  )}
                >
                  {metric.format(evidence.delta, true)}
                </span>
              </>
            )}
          </p>
        )}
        <p className="text-xs text-muted-foreground">
          {evidence.coverage.measured} of {evidence.coverage.candidates} reported candidates
          measured · {evidence.coverage.complete ? "Complete coverage" : "Incomplete coverage"}
        </p>
      </div>
      <MetricBars
        benchmark="Comparable candidates"
        description={evidence.direction === "minimize" ? "Lower is better" : "Higher is better"}
        embedded
        emptyHint="No comparable measurements."
        percentage={metric.percentage}
        rows={rows
          .filter((row) => row.value != null)
          .slice(0, expanded ? rows.length : 4)
          .map((row, index) => ({
            colorIndex: row.baseline ? 4 : index,
            key: row.key,
            name: row.name,
            value: row.value!,
          }))}
        title={metric.label}
        valueFormatter={metric.format}
      />
      {!expanded && rows.length > 4 && (
        <Button onClick={onInspect} size="xs" variant="secondary">
          Inspect all {rows.length} candidates
        </Button>
      )}
      {expanded && (
        <>
          <DataTable
            columns={columns}
            data={{ count: rows.length, results: rows }}
            hidePagination
            onPageChange={() => {}}
            onPageSizeChange={() => {}}
            page={1}
            pageSize={rows.length || 1}
          />
          <details className="text-xs">
            <summary className="cursor-pointer text-muted-foreground">
              Data, protocol and selection policy
            </summary>
            <pre className="mt-2 overflow-auto whitespace-pre-wrap break-all">
              {JSON.stringify(
                {
                  data: evidence.data,
                  fingerprint: evidence.fingerprint,
                  phase: evidence.phase,
                  policy: evidence.policy,
                  protocol: evidence.protocol,
                },
                null,
                2
              )}
            </pre>
          </details>
        </>
      )}
    </Card>
  );
}
