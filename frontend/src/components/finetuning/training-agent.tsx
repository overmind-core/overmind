import { useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import api from "@/client";
import { ScriptCode } from "@/components/datasets/notebook/script-code";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { DateTime } from "@/components/ui/datetime";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SectionCard } from "@/components/ui/section-card";
import { LoadingState } from "@/components/ui/spinner";
import { errorMessage } from "@/lib/notify";
import type { OperationEnum } from "@/openapi";

function object(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function ContextEvidence({ id }: { id: string }) {
  const [open, setOpen] = useState(false);
  const snapshot = useQuery({
    enabled: open,
    queryFn: () => api.contextSnapshots.contextSnapshotsRetrieve({ id }),
    queryKey: ["training-context", id],
    staleTime: Number.POSITIVE_INFINITY,
  });
  const manifest = object(snapshot.data?.manifest);
  const nodes = Array.isArray(manifest.nodes) ? manifest.nodes.map(object) : [];
  return (
    <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer text-xs text-muted-foreground">Retained context</summary>
      {snapshot.isLoading && <LoadingState label="Loading context" />}
      {snapshot.error && (
        <Alert variant="destructive">{errorMessage(snapshot.error, "Couldn't load context")}</Alert>
      )}
      <ul className="mt-3 space-y-2 text-xs">
        {nodes.map((node) => (
          <li className="flex flex-wrap justify-between gap-2" key={String(node.reference)}>
            <span>{String(node.label)}</span>
            <span className="text-muted-foreground">
              {String(node.reference).split(":")[0].replaceAll("_", " ")}
            </span>
          </li>
        ))}
      </ul>
    </details>
  );
}

export function TrainingAgent({ jobId, terminal }: { jobId: string; terminal: boolean }) {
  const client = useQueryClient();
  const [learningRate, setLearningRate] = useState("");
  const runs = useQuery({
    queryFn: () => api.trainingAgentRuns.trainingAgentRunsList({ job: jobId }),
    queryKey: ["training-agent", jobId, terminal],
    refetchInterval: terminal ? false : 5000,
  });
  const executions = useQuery({
    queryFn: () => api.trainingExecutions.trainingExecutionsList({ job: jobId }),
    queryKey: ["training-executions", jobId, terminal],
    refetchInterval: terminal ? false : 5000,
  });
  const execution = executions.data?.at(-1);
  const control = useMutation({
    mutationFn: ({ operation, value }: { operation: OperationEnum; value?: number }) => {
      if (!execution) throw new Error("No training execution is available");
      return api.trainingExecutions.trainingExecutionsControlCreate({
        id: execution.id,
        trainingControlRequestRequest: {
          arguments: value === undefined ? {} : { value },
          expectedRevision: execution.revision,
          operation,
          reason: "Requested from the Training job",
          requestKey: crypto.randomUUID(),
        },
      });
    },
    onSuccess: () => client.invalidateQueries({ queryKey: ["training-executions", jobId] }),
  });
  if (!runs.data?.length && !execution && !runs.error && !executions.error) return null;
  const active = execution?.state === "running";
  const supports = object(execution?.program.manifest).controls;
  const can = (operation: string) =>
    active && Array.isArray(supports) && supports.includes(operation);
  const pending = execution?.controls.some((item) => item.state === "requested");
  const latest = runs.data?.at(-1);
  const state = execution?.state ?? latest?.state;
  const qualification = object(execution?.qualification);
  return (
    <SectionCard
      contentClassName="space-y-4"
      headerEnd={
        <span className="text-xs text-muted-foreground">{state?.replaceAll("_", " ")}</span>
      }
      title="Training agent"
    >
      {(runs.error || executions.error || control.error) && (
        <Alert variant="destructive">
          {errorMessage(
            runs.error || executions.error || control.error,
            "Couldn't update Training activity"
          )}
        </Alert>
      )}
      <ol className="space-y-4">
        {runs.data?.map((run) => {
          const result = object(run.result);
          return (
            <li className="space-y-1" key={run.id}>
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
                <span>
                  {run.reason === "setup"
                    ? "Program authoring"
                    : run.reason === "review"
                      ? "Development review"
                      : run.reason === "repair"
                        ? "Program repair"
                        : "Recovery"}{" "}
                  · {run.state}
                </span>
                <DateTime value={run.createdAt} />
              </div>
              {typeof result.rationale === "string" && (
                <p className="text-sm leading-relaxed">{result.rationale}</p>
              )}
              {run.error && <p className="text-xs text-error">{run.error}</p>}
            </li>
          );
        })}
      </ol>
      {execution && (
        <>
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
            <span>Optimizer qualification: {String(qualification.state ?? "pending")}</span>
            <span>Configuration revision {execution.revision}</span>
          </div>
          <div className="flex flex-wrap gap-2">
            {can("checkpoint") && (
              <Button
                disabled={control.isPending || pending}
                onClick={() => control.mutate({ operation: "checkpoint" })}
                size="sm"
                variant="secondary"
              >
                Save checkpoint
              </Button>
            )}
            {can("evaluate") && (
              <Button
                disabled={control.isPending || pending}
                onClick={() => control.mutate({ operation: "evaluate" })}
                size="sm"
                variant="secondary"
              >
                Check development data
              </Button>
            )}
            {can("finish") && (
              <Button
                disabled={control.isPending || pending}
                onClick={() => control.mutate({ operation: "finish" })}
                size="sm"
                variant="secondary"
              >
                Finish with best checkpoint
              </Button>
            )}
            {!terminal && execution.state !== "stopping" && (
              <Button
                disabled={control.isPending}
                onClick={() => control.mutate({ operation: "stop" })}
                size="sm"
                variant="secondary"
              >
                Stop
              </Button>
            )}
          </div>
          {can("set_learning_rate") && (
            <details>
              <summary className="cursor-pointer text-xs text-muted-foreground">
                Adjust learning rate
              </summary>
              <div className="mt-3 flex flex-wrap items-end gap-2">
                <div className="space-y-1">
                  <Label htmlFor={`learning-rate-${jobId}`}>Learning rate</Label>
                  <Input
                    id={`learning-rate-${jobId}`}
                    min={0}
                    onChange={(event) => setLearningRate(event.target.value)}
                    step="any"
                    type="number"
                    value={learningRate}
                  />
                </div>
                <Button
                  disabled={
                    control.isPending ||
                    pending ||
                    !learningRate ||
                    !Number.isFinite(Number(learningRate)) ||
                    Number(learningRate) <= 0
                  }
                  onClick={() =>
                    control.mutate({ operation: "set_learning_rate", value: Number(learningRate) })
                  }
                  size="sm"
                  variant="secondary"
                >
                  Apply at next step
                </Button>
              </div>
            </details>
          )}
          {execution.controls.length > 0 && (
            <ul className="space-y-3 border-t border-border/70 pt-3 text-xs">
              {execution.controls.map((item) => {
                const verification = object(item.verification);
                return (
                  <li className="space-y-1" key={item.id}>
                    <div className="flex flex-wrap justify-between gap-2">
                      <span>{item.operation.replaceAll("_", " ")}</span>
                      <span className="text-muted-foreground">
                        {item.origin} · {item.state}
                      </span>
                    </div>
                    <p className="text-muted-foreground">{item.reason}</p>
                    {typeof verification.outcome === "string" && (
                      <p>{verification.outcome} on the development sample</p>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
          <details>
            <summary className="cursor-pointer text-xs text-muted-foreground">
              Training program
            </summary>
            <div className="mt-3 space-y-3">
              {Object.entries(object(execution.program.files)).map(([path, source]) => (
                <div key={path}>
                  <p className="mb-2 text-xs text-muted-foreground">{path}</p>
                  <ScriptCode aria-label={path} kind="python" source={String(source)} />
                </div>
              ))}
            </div>
          </details>
          <ContextEvidence id={execution.context} />
        </>
      )}
    </SectionCard>
  );
}
