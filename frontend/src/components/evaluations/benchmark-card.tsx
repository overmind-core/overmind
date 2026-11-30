import { motion, useReducedMotion } from "motion/react";

import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { cn } from "@/lib/utils";
import type { EvalCriterion, EvalRun, EvalSet } from "@/openapi";
import styles from "./eval-components.module.css";
import { asRunSummary } from "./run-comparison";

function measured(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}
const percent = (value: number | null) => (value === null ? "—" : `${(value * 100).toFixed(1)}%`);

export function benchmarkHistory(runs: EvalRun[], setId: string) {
  const completed = runs
    .filter((run) => run.evalSet === setId && run.status === "completed")
    .sort((a, b) => new Date(b.createdAt).getTime() - new Date(a.createdAt).getTime());
  const latest = completed[0];
  // A changed dataset, judge or rubric cannot establish a score change.
  const previous =
    latest &&
    completed
      .slice(1)
      .find(
        (run) =>
          run.dataset === latest.dataset &&
          run.cell === latest.cell &&
          run.capabilityId === latest.capabilityId &&
          run.judgeModel === latest.judgeModel &&
          run.mode === latest.mode &&
          run.sampling === latest.sampling &&
          run.maxItems === latest.maxItems &&
          JSON.stringify(run.matrix) === JSON.stringify(latest.matrix)
      );
  return { latest, previous };
}

function ImpactRow({
  name,
  now,
  before,
}: {
  name: string;
  now: number | null;
  before: number | null;
}) {
  const reduce = useReducedMotion();
  const delta = now !== null && before !== null ? now - before : null;
  const tone =
    delta === null || delta === 0
      ? "text-foreground"
      : delta > 0
        ? "text-success"
        : "text-destructive";
  const position = (value: number) => `${Math.min(1, Math.max(0, value)) * 100}%`;
  return (
    <li className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)_3rem_3rem] items-center gap-2 py-2 text-xs">
      <span className="truncate" title={name}>
        {name}
      </span>
      <span aria-hidden="true" className={cn("relative mx-1 h-px bg-border", tone)}>
        {now !== null && before !== null && (
          <motion.span
            animate={{ scaleX: Math.abs(now - before), x: position(Math.min(now, before)) }}
            className="absolute inset-x-0 h-px origin-left bg-current"
            initial={{ scaleX: 0, x: position(before) }}
            transition={{
              delay: reduce ? 0 : 0.22,
              duration: reduce ? 0 : 0.7,
              ease: [0.645, 0.045, 0.355, 1],
            }}
          />
        )}
        {before !== null && (
          <span
            className={cn(
              styles.dot,
              "absolute top-1/2 size-2 -translate-x-1/2 -translate-y-1/2 bg-muted-foreground"
            )}
            style={{ left: position(before) }}
          />
        )}
        {now !== null && (
          <motion.span
            animate={{ x: position(now) }}
            className="absolute inset-x-0 top-1/2"
            initial={{ x: position(before ?? now) }}
            transition={{
              delay: reduce ? 0 : 0.22,
              duration: reduce ? 0 : 0.7,
              ease: [0.645, 0.045, 0.355, 1],
            }}
          >
            <span
              className={cn(
                styles.dot,
                "absolute size-2.5 -translate-x-1/2 -translate-y-1/2 border border-card bg-current"
              )}
            />
          </motion.span>
        )}
      </span>
      <span className="text-right tabular-nums">{percent(now)}</span>
      <span className={cn("text-right tabular-nums", tone)}>
        {delta === null
          ? "—"
          : delta === 0
            ? "="
            : `${delta > 0 ? "+" : ""}${(delta * 100).toFixed(1)}`}
      </span>
    </li>
  );
}

export function BenchmarkCard({
  set,
  criteria,
  runs,
  loading,
  error,
  onEdit,
}: {
  set: EvalSet;
  criteria: EvalCriterion[];
  runs: EvalRun[];
  loading: boolean;
  error: boolean;
  onEdit: () => void;
}) {
  const { latest, previous } = benchmarkHistory(runs, set.id);
  const now = asRunSummary(latest?.summary);
  const before = asRunSummary(previous?.summary);
  const score = measured(now.score);
  const baseline = measured(before.score);
  const names = latest ? Object.keys(now.metrics ?? {}) : criteria.map((item) => item.name);
  const delta = score !== null && baseline !== null ? score - baseline : null;
  return (
    <Card
      className={cn(
        styles.surface,
        "flex h-80 max-h-80 min-w-0 flex-col gap-3 overflow-hidden p-3"
      )}
    >
      <div className={cn(styles.enter, "flex shrink-0 items-center gap-2")}>
        <span className="rounded-sm bg-muted p-1">
          <Icon.checkbox className="size-4 text-muted-foreground" />
        </span>
        <h3 className="truncate text-sm font-medium" title={set.name}>
          {set.name}
        </h3>
      </div>
      <div
        className={cn(
          styles.enter,
          "flex shrink-0 items-center justify-between gap-2 rounded-sm bg-muted px-2 py-1.5 text-xs"
        )}
      >
        <span className="truncate">{latest?.modelName || latest?.name || "Latest run"}</span>
        <span className="shrink-0 tabular-nums">{percent(score)}</span>
      </div>
      <p
        className={cn(
          "text-xs",
          delta === null || delta === 0
            ? "text-muted-foreground"
            : delta > 0
              ? "text-success"
              : "text-destructive"
        )}
      >
        {loading
          ? "Loading scores…"
          : error
            ? "Scores unavailable"
            : !latest
              ? "No completed runs"
              : delta === null
                ? "No comparable previous run"
                : delta === 0
                  ? "Unchanged from previous run"
                  : `${delta > 0 ? "+" : ""}${(delta * 100).toFixed(1)} points from previous run`}
      </p>
      <div className={cn(styles.enter, "min-h-0 flex-1 overflow-y-auto scroll-fade-y")}>
        <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)_3rem_3rem] gap-2 pb-1 text-xs text-muted-foreground">
          <span>Criteria</span>
          <span className="flex items-center gap-2">
            <span>○ Before</span>
            <span>● Now</span>
          </span>
          <span className="text-right">Score</span>
          <span className="text-right">Δ pp</span>
        </div>
        <ul>
          {names.map((name) => (
            <ImpactRow
              before={measured(before.metrics?.[name]?.mean)}
              key={name}
              name={name}
              now={measured(now.metrics?.[name]?.mean)}
            />
          ))}
        </ul>
      </div>
      <div
        className={cn(
          styles.enter,
          "-mx-3 flex shrink-0 items-center justify-between gap-2 border-t border-border/70 px-3 pt-3"
        )}
      >
        <span className="truncate text-xs text-muted-foreground">
          {latest
            ? `${latest.completedAt ? new Date(latest.completedAt).toLocaleDateString() : "Completed"}${now.scored == null ? "" : ` · ${now.scored} scored`}`
            : `${criteria.length} criteria`}
        </span>
        <Button className={styles.pill} onClick={onEdit} size="xs" variant="secondary">
          Edit
        </Button>
      </div>
    </Card>
  );
}
