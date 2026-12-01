import { useState } from "react";

import { useInfiniteQuery, useQuery } from "@tanstack/react-query";

import api from "@/client";
import { TerminalResult } from "@/components/ai-components/terminal-result";
import { TestRunResult } from "@/components/ai-components/test-run-result";
import { ScriptCode } from "@/components/datasets/notebook/script-code";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { LoadingState } from "@/components/ui/spinner";
import { useFinetuningJobQuery } from "@/hooks/use-finetuning";
import { errorMessage } from "@/lib/notify";
import { isTerminalFinetuningStatus } from "@/lib/running-jobs";
import type { TrainingMonitoring, TrainingObservation } from "@/openapi";
import type { NodeReceipt } from "./document";
import { trainingWork } from "./node-overview-data";
import { TrainingExecution } from "./training-execution";
import { TrainingRecipe } from "./training-recipe";

export function TrainingEvidence({
  attempts,
  view,
}: {
  attempts: NodeReceipt[];
  view: "output" | "checks" | "history";
}) {
  const [chosen, setChosen] = useState<string>();
  const jobs = attempts.flatMap((receipt) => {
    const work = trainingWork({ ...receipt, current: true });
    return work ? [{ ...work, receipt }] : [];
  });
  const selected = jobs.find((job) => job.receipt.action === chosen) ?? jobs.at(-1);
  return (
    <div className="space-y-3 p-3">
      {jobs.length > 1 && (
        <label className="flex items-center gap-2 text-xs">
          Training attempt
          <select
            aria-label="Training attempt"
            className="h-7 rounded-sm border border-border bg-card px-2"
            onChange={(event) => setChosen(event.target.value)}
            value={selected?.receipt.action}
          >
            {jobs.map((job, index) => (
              <option key={job.receipt.action} value={job.receipt.action}>
                {index + 1} · {job.receipt.state} · r{job.receipt.revision}
              </option>
            ))}
          </select>
        </label>
      )}
      {selected ? (
        <TrainingJobEvidence
          campaign={selected.campaign}
          job={selected.job}
          key={selected.job}
          view={view}
        />
      ) : (
        <p className="text-xs text-muted-foreground">No recorded training job for this node.</p>
      )}
    </div>
  );
}

function TrainingJobEvidence({
  job,
  campaign,
  view,
}: {
  job: string;
  campaign: string;
  view: "output" | "checks" | "history";
}) {
  const [generation, setGeneration] = useState<string>();
  const jobQuery = useFinetuningJobQuery(job);
  const executions = useQuery({
    queryFn: ({ signal }) => api.trainingExecutions.trainingExecutionsList({ job }, { signal }),
    queryKey: ["training-executions", job],
    refetchInterval: (query) =>
      !isTerminalFinetuningStatus(jobQuery.data?.status ?? "") ||
      query.state.data?.some(
        (item) => !["completed", "succeeded", "failed", "cancelled", "stopped"].includes(item.state)
      )
        ? 5000
        : false,
  });
  const execution =
    executions.data?.find((item) => item.id === generation) ?? executions.data?.at(-1);
  const events = useInfiniteQuery({
    enabled: !!execution && view === "output",
    getNextPageParam: (last: TrainingObservation[]) =>
      last.length === 100 ? last.at(-1)?.sequence : undefined,
    initialPageParam: 0,
    queryFn: ({ pageParam, signal }) =>
      api.trainingExecutions.trainingExecutionsEventsList(
        { after: pageParam, id: execution!.id },
        { signal }
      ),
    queryKey: ["training-execution-events", execution?.id],
    refetchInterval:
      execution &&
      ["completed", "succeeded", "failed", "cancelled", "stopped"].includes(execution.state)
        ? false
        : 5000,
  });
  const checks = useInfiniteQuery({
    enabled: view === "checks",
    getNextPageParam: (last: TrainingMonitoring) => last.nextOffset ?? undefined,
    initialPageParam: 0,
    queryFn: ({ pageParam, signal }) =>
      api.finetuningJobs.finetuningJobsMonitoringRetrieve(
        { id: job, limit: 100, offset: pageParam },
        { signal }
      ),
    queryKey: ["training-monitoring", job],
  });
  const error = jobQuery.error || executions.error || events.error || checks.error;
  const observed = events.data?.pages.flat() ?? [];
  return (
    <div className="space-y-3">
      {error && (
        <Alert variant="destructive">
          {errorMessage(error)}
          <Button
            onClick={() => {
              void executions.refetch();
              void jobQuery.refetch();
              if (view === "output") void events.refetch();
              if (view === "checks") void checks.refetch();
            }}
            size="xs"
            variant="outline"
          >
            Reload evidence
          </Button>
        </Alert>
      )}
      {!execution && executions.isPending && <LoadingState label="Loading training execution" />}
      {!execution && executions.isSuccess && (
        <p className="text-xs text-muted-foreground">
          No retained training execution is available for this job.
        </p>
      )}
      {view === "output" && (
        <section aria-label="Overall training job" className="space-y-2">
          <h3 className="text-xs font-medium">Overall training job</h3>
          <TrainingRecipe campaign={campaign} job={job} />
          <TrainingExecution job={job} onOpenChange={() => {}} open />
        </section>
      )}
      {execution && (
        <>
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <span>Job {job}</span>
            <span>Program {execution.program.fingerprint.slice(0, 12)}</span>
            <select
              aria-label="Training generation"
              className="h-7 rounded-sm border border-border bg-card px-2"
              onChange={(event) => setGeneration(event.target.value)}
              value={execution.id}
            >
              {executions.data?.map((item) => (
                <option key={item.id} value={item.id}>
                  Generation {item.generation} · {item.state}
                </option>
              ))}
            </select>
          </div>
          {view === "output" && (
            <>
              <TerminalResult
                command="Retained training events"
                durationMs={
                  execution.startedAt && execution.completedAt
                    ? execution.completedAt.getTime() - execution.startedAt.getTime()
                    : undefined
                }
                output={observed
                  .map(
                    (event) =>
                      `${event.observedAt.toISOString()} ${event.kind}${event.step == null ? "" : ` · step ${event.step}`}\n${typeof event.payload === "string" ? event.payload : JSON.stringify(event.payload, null, 2)}`
                  )
                  .join("\n")}
                status={
                  ["failed", "error"].includes(execution.state)
                    ? "failed"
                    : execution.state === "cancelled"
                      ? "stopped"
                      : ["completed", "succeeded"].includes(execution.state)
                        ? "success"
                        : "running"
                }
              />
              <p className="text-xs text-muted-foreground">
                {observed.length} events loaded
                {events.hasNextPage ? " · More retained events available" : ""}
              </p>
              {events.hasNextPage && (
                <Button
                  disabled={events.isFetchingNextPage}
                  onClick={() => void events.fetchNextPage()}
                  size="xs"
                  variant="secondary"
                >
                  Load more events
                </Button>
              )}
            </>
          )}
          {view === "history" && (
            <>
              <p className="text-xs text-muted-foreground">
                Runtime and source are pinned to this execution.
              </p>
              <pre className="overflow-auto rounded-sm bg-muted p-2 text-xs">
                {JSON.stringify(execution.program.manifest, null, 2)}
              </pre>
              {Object.entries(execution.program.files).map(([path, source]) => (
                <details key={path}>
                  <summary className="cursor-pointer text-xs">{path}</summary>
                  <ScriptCode source={String(source)} />
                </details>
              ))}
              <p className="text-xs text-muted-foreground">
                Observed cost: {execution.costUsd == null ? "Unavailable" : `$${execution.costUsd}`}
              </p>
            </>
          )}
        </>
      )}
      {view === "checks" && (
        <>
          {checks.isPending ? (
            <LoadingState label="Loading recorded checks" />
          ) : (
            <TestRunResult
              checks={(checks.data?.pages.flatMap((page) => page.checks) ?? []).map((check) => ({
                detail: JSON.stringify(
                  {
                    coverage: check.coverage,
                    error: check.error,
                    facts: check.facts,
                    metrics: check.metrics,
                  },
                  null,
                  2
                ),
                id: check.id,
                name: `${check.key} · step ${check.step}`,
                state: check.state,
              }))}
              title="Training checks"
            />
          )}
          {checks.hasNextPage && (
            <Button
              disabled={checks.isFetchingNextPage}
              onClick={() => void checks.fetchNextPage()}
              size="xs"
              variant="secondary"
            >
              Load more checks
            </Button>
          )}
          {checks.data?.pages[0].limitations.map((text) => (
            <p className="text-xs text-muted-foreground" key={text}>
              {text}
            </p>
          ))}
        </>
      )}
    </div>
  );
}
