// Adapted from AI SDK Agents tool-call-card; see NOTICE.md.

import { useState } from "react";

import { Link } from "@tanstack/react-router";

import { ToolMark } from "@/components/tool-mark";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import type { AgentAction } from "@/openapi";
import { ChangeImpact } from "./change-impact";
import { FileDiff } from "./file-diff";

function StatusMark({ state }: { state: string }) {
  if (state === "succeeded")
    return (
      <span className="inline-flex size-5 shrink-0 items-center justify-center rounded-sm bg-success/10 text-success">
        <Icon.success aria-hidden className="size-3" />
      </span>
    );
  if (state === "failed")
    return (
      <span className="inline-flex size-5 shrink-0 items-center justify-center rounded-sm bg-destructive/10 text-destructive">
        <Icon.failed aria-hidden className="size-3" />
      </span>
    );
  if (state === "blocked" || state === "waiting")
    return (
      <span className="inline-flex size-5 shrink-0 items-center justify-center rounded-sm bg-warning/10 text-warning">
        <Icon.warning aria-hidden className="size-3" />
      </span>
    );
  return (
    <span className="inline-flex size-5 shrink-0 items-center justify-center rounded-sm bg-info/10 text-info">
      <Spinner size="sm" />
    </span>
  );
}

function firstSentence(text: string, maxLen = 100): string {
  const clean = text.replace(/\s+/g, " ").trim();
  if (!clean) return "";
  const match = clean.match(/^(.+?[.!?])(?:\s|$)/);
  const sentence = match ? match[1] : clean;
  return sentence.length <= maxLen ? sentence : `${sentence.slice(0, maxLen - 1).trimEnd()}…`;
}

function formatOperation(operation: string): string {
  const spaced = operation.replaceAll("_", " ").trim();
  if (!spaced) return "Tool";
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}

export function summarizeToolResult(action: AgentAction): string {
  const res = action.result;
  if (!res || typeof res !== "object") {
    if (action.state === "failed") return "Failed";
    if (action.state === "running") return "Running";
    return "";
  }
  const r = res as Record<string, unknown>;
  if (typeof r.error === "string" && r.error.trim()) return firstSentence(r.error);
  if (typeof r.summary === "string" && r.summary.trim()) return firstSentence(r.summary);
  if (typeof r.message === "string" && r.message.trim()) return firstSentence(r.message);
  if (typeof r.reason === "string" && r.reason.trim()) return r.reason.replaceAll("_", " ");
  if (typeof r.scope === "string" && r.scope.trim()) return firstSentence(r.scope);
  const plan = r.plan;
  if (plan && typeof plan === "object" && typeof (plan as { title?: unknown }).title === "string") {
    return firstSentence((plan as { title: string }).title);
  }
  if (typeof r.total === "number") return `${r.total}`;
  if (typeof r.count === "number") return `${r.count}`;
  if (typeof r.rows === "number") return `${r.rows} rows`;
  if (Array.isArray(r.items)) return `${r.items.length} items`;
  if (Array.isArray(r.models)) return `${r.models.length} models`;
  if (Array.isArray(r.comparisons)) return `${r.comparisons.length} comparisons`;
  if (Array.isArray(r.results)) return `${r.results.length} results`;
  if (Array.isArray(r.records)) return `${r.records.length} records`;
  return "";
}

function textPair(payload: unknown): { before: string; after: string; file: string } | null {
  if (!payload || typeof payload !== "object") return null;
  const record = payload as Record<string, unknown>;
  const before = typeof record.before === "string" ? record.before : "";
  const after = typeof record.after === "string" ? record.after : "";
  if (!before.trim() || !after.trim() || before === after) return null;
  return { after, before, file: typeof record.file === "string" ? record.file : "data" };
}

function impactMetrics(payload: unknown) {
  if (!payload || typeof payload !== "object") return [];
  const metrics = (payload as Record<string, unknown>).metrics;
  if (!Array.isArray(metrics)) return [];
  return metrics.flatMap((metric, index) => {
    if (!metric || typeof metric !== "object") return [];
    const row = metric as Record<string, unknown>;
    if (typeof row.label !== "string") return [];
    if (typeof row.current !== "string" && typeof row.current !== "number") return [];
    return [
      {
        current: String(row.current),
        id: typeof row.id === "string" ? row.id : `${row.label}-${index}`,
        label: row.label,
        previous:
          typeof row.previous === "string" || typeof row.previous === "number"
            ? String(row.previous)
            : undefined,
      },
    ];
  });
}

function sampleRows(payload: unknown): string[] {
  if (!payload || typeof payload !== "object") return [];
  const record = payload as Record<string, unknown>;
  const rows = Array.isArray(record.rows)
    ? record.rows
    : Array.isArray(record.records)
      ? record.records
      : [];
  return rows.slice(0, 3).flatMap((row) => {
    if (!row || typeof row !== "object") return [];
    const text = Object.entries(row as Record<string, unknown>)
      .slice(0, 6)
      .map(([key, value]) => {
        const shown =
          typeof value === "string" || typeof value === "number" || typeof value === "boolean"
            ? String(value)
            : JSON.stringify(value);
        return `${key}: ${shown.length > 160 ? `${shown.slice(0, 159)}…` : shown}`;
      })
      .join(" · ");
    return text ? [text] : [];
  });
}

function factRows(payload: unknown): { label: string; value: string }[] {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return [];
  const rows: { label: string; value: string }[] = [];
  for (const [key, value] of Object.entries(payload as Record<string, unknown>)) {
    if (value == null) continue;
    if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
      const text = String(value).trim();
      if (!text || text.length > 160) continue;
      rows.push({ label: key.replaceAll("_", " "), value: text });
    } else if (Array.isArray(value)) {
      rows.push({ label: key.replaceAll("_", " "), value: `${value.length}` });
    }
    if (rows.length >= 6) break;
  }
  return rows;
}

/** Compact expandable tool row: status · name · summary · optional detail. */
export function ToolCallCard({
  action,
  label,
  projectId,
  traceId,
  defaultOpen = false,
}: {
  action: AgentAction;
  label?: string;
  projectId: string;
  traceId?: string;
  defaultOpen?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const [showRaw, setShowRaw] = useState(false);
  const name = label ?? formatOperation(action.operation);
  const summary = summarizeToolResult(action);
  const facts = factRows(action.result);
  const samples = sampleRows(action.result);
  const diff = textPair(action.result);
  const metrics = impactMetrics(action.result);
  const failed = action.state === "failed";

  return (
    <div className="flex min-w-0 flex-col" data-slot="tool-call">
      <div
        className="grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-center"
        data-slot="tool-call-row"
      >
        <button
          aria-expanded={open}
          className="flex h-7 min-w-0 cursor-pointer items-center gap-2 rounded-sm border-0 bg-transparent py-0 pr-1.5 pl-1 text-left transition-colors duration-150 hover:bg-foreground/6 focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none"
          data-slot="tool-call-trigger"
          onClick={() => setOpen((v) => !v)}
          type="button"
        >
          <StatusMark state={action.state} />
          <ToolMark className="size-3.5 shrink-0" name={action.operation} preferOvermind />
          <span
            className="max-w-[40%] flex-none truncate font-mono text-xs font-medium text-foreground"
            data-slot="tool-call-name"
          >
            {name}
          </span>
          {summary ? (
            <span
              className={cn(
                "min-w-0 flex-1 truncate text-[13px] leading-4",
                failed ? "text-destructive" : "text-muted-foreground"
              )}
              data-slot="tool-call-summary"
            >
              {summary}
            </span>
          ) : (
            <span className="min-w-0 flex-1" />
          )}
          <Icon.chevronDown
            aria-hidden
            className={cn(
              "size-3 shrink-0 text-muted-foreground transition-transform duration-150 motion-reduce:transition-none",
              open ? "rotate-0" : "-rotate-90"
            )}
          />
        </button>
      </div>

      {open && (
        <div className="flex flex-col gap-1.5 pt-1.5 pl-7" data-slot="tool-call-detail">
          <div className="flex items-center gap-2.5">
            {action.result !== undefined && (
              <button
                className="cursor-pointer rounded-xs border-0 bg-transparent p-0 text-[11px] font-medium text-muted-foreground hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none"
                onClick={() => setShowRaw((v) => !v)}
                type="button"
              >
                {showRaw ? "Hide raw" : "Raw"}
              </button>
            )}
            {traceId && (
              <Link
                className="inline-flex items-center gap-1 text-[11px] font-medium text-muted-foreground hover:text-foreground"
                params={{ traceId }}
                rel="noopener noreferrer"
                search={{ projectId }}
                target="_blank"
                to="/observability/$traceId"
              >
                Trace
                <Icon.externalLink aria-hidden className="size-3" />
              </Link>
            )}
          </div>

          {!showRaw && diff && (
            <FileDiff after={diff.after} before={diff.before} embedded file={diff.file} />
          )}
          {!showRaw && metrics.length > 0 && <ChangeImpact metrics={metrics} />}
          {!showRaw && samples.length > 0 && (
            <ul className="m-0 list-none space-y-1 rounded-sm bg-muted px-2 py-2 text-xs dark:bg-background">
              {samples.map((sample) => (
                <li className="break-words" key={sample}>
                  {sample}
                </li>
              ))}
            </ul>
          )}
          {!showRaw && facts.length > 0 && (
            <dl className="m-0 space-y-1 rounded-sm bg-muted px-2 py-2 text-xs dark:bg-background">
              {facts.map((fact) => (
                <div className="flex min-w-0 items-baseline gap-2" key={fact.label}>
                  <dt className="shrink-0 capitalize text-muted-foreground">{fact.label}</dt>
                  <dd className="m-0 min-w-0 break-words text-foreground">{fact.value}</dd>
                </div>
              ))}
            </dl>
          )}

          {!showRaw && facts.length === 0 && (
            <p className="m-0 text-xs text-muted-foreground">
              {failed ? "Tool failed." : "Completed."}
            </p>
          )}

          {showRaw && action.result !== undefined && (
            <pre
              aria-label="Tool result"
              className="m-0 max-h-60 overflow-auto rounded-sm bg-muted px-2 py-2 font-mono text-xs leading-4 wrap-break-word whitespace-pre-wrap text-foreground dark:bg-background"
              data-slot="tool-call-code"
            >
              {JSON.stringify(action.result, null, 2)}
            </pre>
          )}
        </div>
      )}
    </div>
  );
}

/** Groups repeated ops; shows up to `limit` rows, then a disclosure for the rest. */
export function ToolCallList({
  actions,
  projectId,
  traceId,
  limit = 6,
  formatLabel,
  expandId,
}: {
  actions: AgentAction[];
  projectId: string;
  traceId?: string;
  limit?: number;
  formatLabel?: (operation: string) => string;
  expandId?: string;
}) {
  const [showAll, setShowAll] = useState(false);
  if (actions.length === 0) return null;
  const visible = showAll ? actions : actions.slice(0, limit);
  const overflow = actions.length - visible.length;

  return (
    <ul className="m-0 flex list-none flex-col gap-px p-0" data-slot="tool-call-list">
      {visible.map((action) => (
        <li key={action.id}>
          <ToolCallCard
            action={action}
            defaultOpen={action.id === expandId}
            label={formatLabel?.(action.operation)}
            projectId={projectId}
            traceId={traceId}
          />
        </li>
      ))}
      {overflow > 0 && (
        <li>
          <button
            className="inline-flex h-7 cursor-pointer items-center rounded-sm border-0 bg-transparent px-1 text-xs text-muted-foreground tabular-nums transition-colors duration-150 hover:bg-foreground/6 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none"
            onClick={() => setShowAll(true)}
            type="button"
          >
            +{overflow} more
          </button>
        </li>
      )}
    </ul>
  );
}
