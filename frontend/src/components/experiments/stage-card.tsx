import { useState } from "react";

import { Link } from "@tanstack/react-router";

import { ModelProviderChip } from "@/components/model-provider-chip";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { formatDuration } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import type { ExperimentStep, PinnedDataset, StageKind } from "@/openapi";
import {
  asScores,
  binding,
  type FlowDocument,
  type FlowNode,
  modelName,
  portLabel,
  STAGE_COLORS,
  STAGE_ICONS,
  STATUS_TEXT,
  type StageStatus,
  stageStatus,
} from "./flow";
import { LiveTrainingRecord } from "./live-training";

/** The settings a stage shows on its card: set, plain values. */
function facts(node: FlowNode, kind: StageKind | undefined) {
  const schema = (kind?.settings?.properties ?? {}) as Record<string, { title?: string }>;
  return Object.entries(node.settings).flatMap(([key, value]) => {
    if (value === null || value === "" || typeof value === "object") return [];
    if (["cell", "base_model", "finetune", "experiment"].includes(key)) return [];
    return [[schema[key]?.title ?? key.replaceAll("_", " "), String(value)] as const];
  });
}

function StatusText({
  status,
  step,
  inRun,
}: {
  status: StageStatus;
  step?: ExperimentStep;
  inRun: boolean;
}) {
  const took =
    status === "done" && step?.reusedFrom
      ? "Reused"
      : status === "done" && step?.startedAt && step.endedAt
        ? formatDuration(new Date(step.endedAt).getTime() - new Date(step.startedAt).getTime())
        : null;
  return (
    <span
      className={cn(
        "inline-flex h-6 flex-none items-center gap-1 text-xs leading-none text-muted-foreground tabular-nums",
        status === "error" && "font-medium text-destructive"
      )}
    >
      {status === "running" && <Spinner size="sm" />}
      {took ?? (status === "idle" && inRun ? "Not run" : STATUS_TEXT[status])}
    </span>
  );
}

/** Your system waits for outputs: the command that sends them, run where its code lives. */
function SystemCommand({ stepId }: { stepId: string }) {
  const command = `overmind run --step ${stepId} --entry module:function`;
  return (
    <div className="space-y-1">
      <p className="text-muted-foreground">Waiting for your system. Run where its code lives:</p>
      <div className="flex items-start gap-1 rounded-sm bg-background p-1.5">
        <code className="min-w-0 flex-1 font-mono break-all">{command}</code>
        <Button
          aria-label="Copy command"
          onClick={() => void navigator.clipboard?.writeText(command).catch(() => undefined)}
          size="icon-xs"
          variant="ghost"
        >
          <Icon.copy />
        </Button>
      </div>
    </div>
  );
}

export function StageIcon({ node, kind }: { node: FlowNode; kind?: StageKind }) {
  const Glyph = STAGE_ICONS[node.kind] ?? Icon.code;
  return (
    <span className="inline-flex size-6 flex-none items-center justify-center rounded-md bg-muted [&_svg]:size-3.5">
      <Glyph className={STAGE_COLORS[kind?.group ?? ""] ?? "text-muted-foreground"} />
    </span>
  );
}

export function StageCard({
  node,
  dataset,
  flow,
  catalog,
  step,
  tries,
  inRun,
  selected,
  locked,
  onSelect,
  onSettings,
  onResults,
}: {
  node: FlowNode;
  /** The dataset of the version a Data stage pins. */
  dataset?: PinnedDataset;
  flow: FlowDocument;
  catalog: Map<string, StageKind>;
  step?: ExperimentStep;
  tries: number;
  /** A run is shown: a stage without an attempt did not run. */
  inRun: boolean;
  selected: boolean;
  locked: boolean;
  onSelect: (id: string) => void;
  onSettings: () => void;
  onResults: () => void;
}) {
  const kind = catalog.get(node.kind);
  const status = stageStatus(step);
  const title = (id: string) => flow.nodes.find((item) => item.id === id)?.title ?? id;
  const inputs = Object.entries(node.inputs).flatMap(([port, refs]) =>
    refs.map((ref) => ({ node: binding(ref).node, output: binding(ref).port, port }))
  );
  const models = inputs.filter((input) => input.port === "model");
  const others = inputs.filter((input) => input.port !== "model");
  const shown = facts(node, kind);
  const outputs = Object.entries((step?.outputs ?? {}) as Record<string, unknown>);
  const splitRoles = node.kind === "split" ? outputs : [];
  const ownModel = (node.settings.base_model ?? node.settings.finetune) as string | undefined;
  return (
    <div
      aria-busy={status === "running" || undefined}
      aria-label={`${node.title}, ${kind?.label ?? node.kind}, ${STATUS_TEXT[status].toLowerCase()}`}
      className={cn(
        "relative flex w-[340px] max-w-full flex-col rounded-md border border-border bg-card p-2.5 text-card-foreground outline-2 outline-offset-1 outline-transparent transition-[outline-color] duration-200",
        selected && "outline-ring",
        (status === "skipped" || status === "stopped") && "opacity-60"
      )}
      data-status={status}
      role="group"
    >
      <div className="flex min-w-0 items-start gap-2">
        <button
          aria-pressed={selected}
          className="flex min-w-0 flex-1 cursor-pointer items-start gap-2 rounded-md text-left outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
          onClick={() => onSelect(node.id)}
          type="button"
        >
          <StageIcon kind={kind} node={node} />
          <span className="flex min-w-0 flex-1 flex-col gap-0.5 pt-1">
            <span className="truncate text-xs leading-4 font-medium" title={node.title}>
              {node.title}
            </span>
            <span className="truncate text-xs leading-4 text-muted-foreground">
              {kind?.label ?? node.kind}
            </span>
          </span>
        </button>
        <StatusText inRun={inRun} status={status} step={step} />
      </div>
      <div className="nodrag nopan pt-2">
        <div className="flex min-w-0 flex-col gap-3 rounded-md bg-muted px-2 py-1.5 text-xs leading-4">
          {(models.length > 0 || ownModel) && (
            <div className="space-y-1">
              {ownModel && (
                <ModelProviderChip
                  className="h-auto max-w-full justify-start border-0 bg-transparent p-0"
                  model={ownModel}
                />
              )}
              {models.map((model) => (
                <button
                  className="flex w-full min-w-0 items-center gap-2 rounded-sm py-1 text-left outline-none hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring/50"
                  key={`${model.node}.${model.port}`}
                  onClick={() => onSelect(model.node)}
                  type="button"
                >
                  <Icon.model className="size-3 shrink-0 text-muted-foreground" />
                  <span className="min-w-0 flex-1 truncate">{title(model.node)}</span>
                  <span className="shrink-0 text-muted-foreground">{portLabel(model.port)}</span>
                </button>
              ))}
            </div>
          )}
          {others.length > 0 && (
            <dl aria-label="Connected inputs" className="space-y-1">
              {others.map((input) => (
                <div
                  className="grid grid-cols-[76px_minmax(0,1fr)] items-center gap-2"
                  key={`${input.port}:${input.node}.${input.port}`}
                >
                  <dt className="text-muted-foreground">
                    {input.port === "data" && node.kind === "train"
                      ? "Training"
                      : portLabel(input.port)}
                  </dt>
                  <dd className="min-w-0">
                    <button
                      aria-label={`Show ${portLabel(input.port).toLowerCase()} input: ${title(input.node)}`}
                      className="flex h-6 w-full min-w-0 items-center gap-1.5 rounded-sm px-1 text-left outline-none hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring/50"
                      onClick={() => onSelect(input.node)}
                      type="button"
                    >
                      <Icon.link className="size-3 shrink-0 text-muted-foreground" />
                      <span className="truncate">{title(input.node)}</span>
                    </button>
                  </dd>
                </div>
              ))}
            </dl>
          )}
          {shown.length > 0 && (
            <dl className="space-y-1">
              {shown.map(([label, value]) => (
                <div className="flex items-baseline justify-between gap-3" key={label}>
                  <dt className="text-muted-foreground">{label}</dt>
                  <dd className="truncate text-right tabular-nums" title={value}>
                    {value}
                  </dd>
                </div>
              ))}
            </dl>
          )}
          {splitRoles.length > 0 && (
            <dl aria-label="Partition outputs" className="space-y-1 rounded-md bg-background p-2">
              {splitRoles.map(([role, value]) => {
                const rows = (value as { rows?: number } | null)?.rows;
                return (
                  <div className="flex min-h-6 items-center justify-between gap-2" key={role}>
                    <dt className="flex items-center gap-1.5">
                      <Icon.dataset className="size-3 text-cat-1" />
                      {role === "final" ? "Final holdout" : portLabel(role)}
                    </dt>
                    <dd className="flex items-center gap-1 text-muted-foreground">
                      {typeof rows === "number" ? `${rows.toLocaleString()} rows` : "Retained"}
                      {role === "final" && <Icon.lock aria-label="Sealed" className="size-3" />}
                    </dd>
                  </div>
                );
              })}
            </dl>
          )}
          {dataset && (
            <p className="flex min-w-0 items-center gap-1.5">
              <Icon.dataset className="size-3 shrink-0 text-cat-2" />
              <span className="min-w-0 flex-1 truncate">{dataset.name}</span>
              <span className="shrink-0 text-muted-foreground tabular-nums">
                {dataset.rows.toLocaleString()} rows
              </span>
            </p>
          )}
          {!models.length && !others.length && !shown.length && !ownModel && !dataset && (
            <p className="text-muted-foreground">{kind?.description}</p>
          )}
          {(step?.receipts as { kind: string }[] | undefined)?.some(
            (receipt) => receipt.kind === "system_outputs"
          ) &&
            step && <SystemCommand stepId={step.id} />}
          {node.notes && <Notes text={node.notes} />}
          {step?.error && (
            <p
              className={cn(
                "line-clamp-2",
                status === "error" ? "text-destructive" : "text-muted-foreground"
              )}
              title={step.error}
            >
              {step.error}
            </p>
          )}
          <div className="flex items-center justify-between gap-1">
            <Button onClick={onSettings} size="xs" variant="secondary">
              <Icon.settings />
              {locked ? "View settings" : "Settings"}
            </Button>
            {step && (outputs.length > 0 || step.receipts?.length > 0 || step.error) && (
              <Button onClick={onResults} size="xs" variant="secondary">
                {node.kind === "train"
                  ? "Model output"
                  : ["evaluate", "qualify", "compare"].includes(node.kind)
                    ? "Results"
                    : "Outputs"}
                <Icon.chevronRight />
              </Button>
            )}
          </div>
          {(step?.reusedFrom || tries > 1) && (
            <p className="text-muted-foreground">
              {[step?.reusedFrom && "Reused result", tries > 1 && `${tries} attempts`]
                .filter(Boolean)
                .join(" · ")}
            </p>
          )}
        </div>
      </div>
    </div>
  );
}

function Notes({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  return (
    <div>
      <button
        aria-expanded={open}
        className="flex h-6 w-full items-center gap-1.5 rounded-sm text-left text-muted-foreground outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/50"
        onClick={() => setOpen(!open)}
        type="button"
      >
        <Icon.chevronDown className={cn("size-3 transition-transform", !open && "-rotate-90")} />
        Notes
      </button>
      {open && <p className="whitespace-pre-wrap pt-1 text-muted-foreground">{text}</p>}
    </div>
  );
}

/** What a stage measured, under its card: scores per candidate, or its training job. */
export function StageReport({
  node,
  step,
  projectId,
  onInspect,
}: {
  node: FlowNode;
  step?: ExperimentStep;
  projectId: string;
  onInspect: () => void;
}) {
  const outputs = (step?.outputs ?? {}) as Record<string, unknown>;
  const scores = asScores(outputs.scores ?? outputs.passed ?? outputs.otherwise);
  const training = node.kind === "train" ? step?.receipts?.[0] : undefined;
  if (!scores && !training) return null;
  const title =
    node.kind === "compare"
      ? "Comparison"
      : node.kind === "map"
        ? "Candidate results"
        : training
          ? "Training run"
          : "Evaluation run";
  const status = stageStatus(step);
  return (
    <section
      aria-label={`${node.title} ${title.toLowerCase()}`}
      className="nodrag nopan nowheel mt-4 w-[340px] rounded-md border border-border bg-card p-2.5 text-xs"
    >
      <header className="flex items-center gap-2">
        <span className="min-w-0 flex-1 truncate font-medium">{title}</span>
        <span className={cn("text-muted-foreground", status === "error" && "text-destructive")}>
          {STATUS_TEXT[status]}
        </span>
        <Button
          aria-label={`Inspect ${title.toLowerCase()}`}
          onClick={onInspect}
          size="icon-xs"
          variant="ghost"
        >
          <Icon.expand />
        </Button>
      </header>
      {training?.id && (
        <LiveTrainingRecord id={training.id} kind={training.kind} projectId={projectId} />
      )}
      {training && training.kind !== "training_campaign" && (
        <p className="pt-2 text-muted-foreground">
          {training.status ?? "Submitted"} ·{" "}
          <Link
            className="text-foreground underline-offset-2 hover:underline"
            search={{ job: training.id, projectId }}
            to="/training"
          >
            Open training run
          </Link>
        </p>
      )}
      {scores && <ScoreBars scores={scores} />}
    </section>
  );
}

const PRIORITY = ["accuracy", "score"];

/** The headline metric of each candidate, as a bar from 0 to the best value. */
export function ScoreBars({
  scores,
  limit = 4,
}: {
  scores: ReturnType<typeof asScores>;
  limit?: number;
}) {
  if (!scores) return null;
  const rows = [
    ...scores.candidates,
    ...(scores.baseline ? [{ ...scores.baseline, label: "Baseline" }] : []),
  ];
  const metric =
    scores.comparison?.metric ??
    PRIORITY.find((name) => rows.some((row) => typeof row.metrics[name] === "number")) ??
    Object.keys(rows[0]?.metrics ?? {}).find((name) => typeof rows[0].metrics[name] === "number");
  if (!rows.length || !metric)
    return <p className="pt-2 text-muted-foreground">No measured scores.</p>;
  const values = rows
    .map((row) => row.metrics[metric])
    .filter((v): v is number => typeof v === "number");
  const top = Math.max(...values, 1e-9);
  const outcome =
    scores.comparison &&
    {
      baseline: "Baseline remains best",
      insufficient_evidence: "Insufficient comparable evidence",
      selected: "Candidate selected",
      tie: "Candidates tied",
    }[scores.comparison.outcome];
  return (
    <div className="space-y-1.5 pt-2">
      {outcome && <p className="font-medium">{outcome}</p>}
      <p className="text-muted-foreground">{metric.replaceAll("_", " ")}</p>
      {rows.slice(0, limit).map((row) => {
        const value = row.metrics[metric];
        return (
          <div
            className="grid grid-cols-[minmax(0,1fr)_96px_48px] items-center gap-2"
            key={row.label}
          >
            <span className="truncate" title={modelName(row.model)}>
              {row.label}
            </span>
            <span className="h-1.5 rounded-xs bg-muted">
              {typeof value === "number" && (
                <span
                  className="block h-full rounded-xs bg-cat-3"
                  style={{ width: `${Math.max(2, (value / top) * 100)}%` }}
                />
              )}
            </span>
            <span className="text-right tabular-nums">
              {typeof value === "number" ? value.toFixed(3) : "—"}
            </span>
          </div>
        );
      })}
      {rows.length > limit && (
        <p className="text-muted-foreground">Inspect all {rows.length} candidates</p>
      )}
    </div>
  );
}
