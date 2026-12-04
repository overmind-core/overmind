import { useState } from "react";

import { Link } from "@tanstack/react-router";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { cn } from "@/lib/utils";
import type { ExperimentRun, StageKind } from "@/openapi";
import { asScores, type FlowNode, modelName, portLabel, type Scores } from "./flow";
import { StageIcon } from "./stage-card";

const VIEWS = ["Results", "Checks", "Evidence"] as const;
const LINKS: Record<string, string> = {
  connector_sync: "/integrations",
  dataset_pipeline: "/datasets",
  dataset_run: "/datasets",
  deployment: "/inference",
  eval_run: "/evaluations",
  finetune_job: "/training",
  native_evaluation: "/evaluations",
  training_campaign: "/training",
};

function ScoresTable({ scores }: { scores: Scores }) {
  const rows = [
    ...scores.candidates,
    ...(scores.baseline ? [{ ...scores.baseline, label: "Baseline" }] : []),
  ];
  const metrics = [...new Set(rows.flatMap((row) => Object.keys(row.metrics)))];
  const comparison = scores.comparison;
  return (
    <div className="space-y-3">
      {comparison && (
        <p className="text-sm">
          {
            {
              baseline: "Baseline remains best",
              insufficient_evidence: "Insufficient comparable evidence",
              selected: "Candidate selected",
              tie: "Candidates tied",
            }[comparison.outcome]
          }
          {comparison.gain !== undefined && (
            <span className="text-muted-foreground">
              {" "}
              · {comparison.gain.toFixed(3)} from baseline
            </span>
          )}
          <span className="block text-xs text-muted-foreground">
            {comparison.measured} of {comparison.measured + comparison.unmeasured} candidates
            measured {comparison.metric.replaceAll("_", " ")} ·{" "}
            {comparison.unmeasured ? "Incomplete coverage" : "Complete coverage"}
          </span>
        </p>
      )}
      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead className="text-muted-foreground">
            <tr className="border-b border-border/70">
              <th className="py-1.5 pr-3 text-left font-normal">Candidate</th>
              {metrics.map((metric) => (
                <th className="py-1.5 pr-3 text-right font-normal" key={metric}>
                  {metric.replaceAll("_", " ")}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr className="border-b border-border/40" key={row.label}>
                <td className="py-1.5 pr-3">
                  <span className="block">{row.label}</span>
                  <span className="block text-muted-foreground">{modelName(row.model)}</span>
                </td>
                {metrics.map((metric) => (
                  <td className="py-1.5 pr-3 text-right tabular-nums" key={metric}>
                    {typeof row.metrics[metric] === "number"
                      ? (row.metrics[metric] as number).toFixed(3)
                      : "—"}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function OutputValue({
  port,
  value,
  projectId,
}: {
  port: string;
  value: unknown;
  projectId: string;
}) {
  const scores = asScores(value);
  if (scores) return <ScoresTable scores={scores} />;
  const record = (value ?? {}) as Record<string, unknown>;
  if (typeof record.cell === "string")
    return (
      <p className="flex items-center gap-1.5 text-xs">
        <Icon.dataset className="size-3.5 text-cat-2" />
        {typeof record.dataset === "string" ? (
          <Link
            className="underline-offset-2 hover:underline"
            params={{ datasetId: record.dataset }}
            search={{ cell: record.cell, projectId }}
            to="/datasets/$datasetId"
          >
            {String(record.name ?? "Dataset")}
          </Link>
        ) : (
          <span>Dataset version {record.cell.slice(0, 8)}</span>
        )}
        {typeof record.rows === "number" && (
          <span className="text-muted-foreground">{record.rows.toLocaleString()} rows</span>
        )}
        {port === "final" && <Icon.lock className="size-3 text-muted-foreground" />}
      </p>
    );
  if (typeof record.deployment === "string")
    return (
      <Link
        className="text-xs underline-offset-2 hover:underline"
        params={{ modelId: String(record.model_id ?? record.deployment) }}
        search={{ projectId }}
        to="/inference/$modelId"
      >
        {String(record.model_id ?? record.deployment)}
      </Link>
    );
  if (typeof record.content === "string")
    return (
      <pre className="max-h-64 overflow-auto whitespace-pre-wrap rounded-sm bg-muted p-2 text-xs">
        {record.content}
      </pre>
    );
  return (
    <pre className="max-h-64 overflow-auto rounded-sm bg-muted p-2 font-mono text-xs">
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

/** What a stage did across its attempts: its outputs, the platform records it waited on and
 *  the calls it made, and the raw values it read and wrote. */
export function StageResults({
  node,
  kind,
  run,
  projectId,
  onClose,
}: {
  node: FlowNode;
  kind?: StageKind;
  run?: ExperimentRun;
  projectId: string;
  onClose: () => void;
}) {
  const [view, setView] = useState<(typeof VIEWS)[number]>("Results");
  const steps = (run?.steps ?? [])
    .filter((step) => step.node === node.id)
    .sort((a, b) => b.attempt - a.attempt);
  const latest = steps[0];
  const outputs = Object.entries((latest?.outputs ?? {}) as Record<string, unknown>);
  return (
    <section aria-label={`${node.title} results`} className="flex h-full min-h-0 flex-col bg-card">
      <header className="flex shrink-0 items-center gap-2 border-b border-border/70 px-3 py-2">
        <StageIcon kind={kind} node={node} />
        <h2 className="min-w-0 flex-1 truncate text-sm font-medium">{node.title} · Results</h2>
        <div className="flex items-center gap-1" role="tablist">
          {VIEWS.map((item) => (
            <Button
              aria-selected={view === item}
              key={item}
              onClick={() => setView(item)}
              role="tab"
              size="xs"
              variant={view === item ? "secondary" : "ghost"}
            >
              {item}
            </Button>
          ))}
        </div>
        <Button aria-label="Close results" onClick={onClose} size="icon-xs" variant="ghost">
          <Icon.close />
        </Button>
      </header>
      <div className="min-h-0 flex-1 overflow-y-auto scroll-fade-y p-4">
        {view === "Results" &&
          (outputs.length ? (
            <div className="space-y-4">
              {outputs.map(([port, value]) => (
                <section className="space-y-2" key={port}>
                  <h3 className="text-xs text-muted-foreground">{portLabel(port)}</h3>
                  <OutputValue port={port} projectId={projectId} value={value} />
                </section>
              ))}
            </div>
          ) : (
            <p className="text-xs text-muted-foreground">
              {latest?.error || "No measured results have been retained for this attempt."}
            </p>
          ))}
        {view === "Checks" && (
          <ul className="space-y-3 text-xs">
            {steps.map((step) => (
              <li className="space-y-1.5" key={step.id}>
                <p className="font-medium">
                  Attempt {step.attempt} · {step.state}
                  {step.reusedFrom && " · Reused"}
                </p>
                {step.error && <p className="text-destructive">{step.error}</p>}
                {(step.receipts as { kind: string; id: string; status?: string }[]).map(
                  (receipt) => (
                    <p className="flex items-center gap-2" key={receipt.id}>
                      <Icon.job className="size-3.5 text-muted-foreground" />
                      {LINKS[receipt.kind] ? (
                        <Link
                          className="underline-offset-2 hover:underline"
                          search={{ projectId }}
                          to={LINKS[receipt.kind]}
                        >
                          {receipt.kind.replaceAll("_", " ")} {receipt.id.slice(0, 8)}
                        </Link>
                      ) : (
                        <span>
                          {receipt.kind.replaceAll("_", " ")} {receipt.id.slice(0, 8)}
                        </span>
                      )}
                      <span className="text-muted-foreground">{receipt.status ?? "Submitted"}</span>
                    </p>
                  )
                )}
                {(step.calls as { tool?: string; ok?: boolean; summary?: string }[])
                  .filter((call) => call.tool)
                  .map((call, index) => (
                    <p
                      className="flex items-start gap-2 text-muted-foreground"
                      key={`${call.tool}-${index}`}
                    >
                      {call.ok ? (
                        <Icon.success className="mt-0.5 size-3.5 text-success" />
                      ) : (
                        <Icon.warning className="mt-0.5 size-3.5 text-destructive" />
                      )}
                      <span>
                        <span className="text-foreground">{call.tool?.replaceAll("_", " ")}</span> ·{" "}
                        {call.summary}
                      </span>
                    </p>
                  ))}
              </li>
            ))}
            {!steps.length && <li className="text-muted-foreground">Not run.</li>}
          </ul>
        )}
        {view === "Evidence" && (
          <div className="space-y-2">
            {steps.map((step) => (
              <details className="rounded-sm border border-border/70" key={step.id}>
                <summary className={cn("cursor-pointer px-2 py-1.5 text-xs")}>
                  {node.title} · attempt {step.attempt} · {step.state}
                  {step.reusedFrom && " · Reused"}
                </summary>
                <pre className="max-h-96 overflow-auto p-2 font-mono text-xs">
                  {JSON.stringify({ inputs: step.inputs, outputs: step.outputs }, null, 2)}
                </pre>
              </details>
            ))}
            {run && (
              <details className="rounded-sm border border-border/70">
                <summary className="cursor-pointer px-2 py-1.5 text-xs">Run parameters</summary>
                <pre className="max-h-96 overflow-auto p-2 font-mono text-xs">
                  {JSON.stringify(run.parameters, null, 2)}
                </pre>
              </details>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
