import { useState } from "react";

import { useInfiniteQuery, useQuery } from "@tanstack/react-query";

import api from "@/client";
import { TerminalResult } from "@/components/ai-components/terminal-result";
import { TestRunResult } from "@/components/ai-components/test-run-result";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { LoadingState } from "@/components/ui/spinner";
import { useFinetuningJobQuery } from "@/hooks/use-finetuning";
import { errorMessage } from "@/lib/notify";
import { isTerminalFinetuningStatus } from "@/lib/running-jobs";
import type { TrainingMonitoring } from "@/openapi";
import type { NodeReceipt } from "./document";
import { trainingWork } from "./node-overview-data";
import { useTrainingCampaign } from "./training-campaign";
import { TrainingExecution } from "./training-execution";
import { trainingHistory } from "./training-history-data";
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
        <CampaignEvidence
          campaign={selected.campaign}
          job={selected.job}
          key={selected.campaign}
          view={view}
        />
      ) : (
        <p className="text-xs text-muted-foreground">No recorded training job for this node.</p>
      )}
    </div>
  );
}

/** One attempt's campaign: pick one of its runs; the kept run, else the newest, by default. */
function CampaignEvidence({
  campaign,
  job,
  view,
}: {
  campaign: string;
  job: string;
  view: "output" | "checks" | "history";
}) {
  const owner = useTrainingCampaign(campaign);
  const [chosen, setChosen] = useState<string>();
  const trials = owner.data?.trials ?? [];
  const shown = chosen ?? owner.data?.selectedJob ?? trials.at(-1)?.job ?? job;
  return (
    <div className="space-y-3">
      {trials.length > 1 && (
        <label className="flex items-center gap-2 text-xs">
          Training run
          <select
            aria-label="Training run"
            className="h-7 rounded-sm border border-border bg-card px-2"
            onChange={(event) => setChosen(event.target.value)}
            value={shown}
          >
            {trials.map((trial) => (
              <option key={trial.job} value={trial.job}>
                Run {trial.index} · {trial.status}
                {owner.data?.selectedJob === trial.job ? " · Kept" : ""}
              </option>
            ))}
          </select>
        </label>
      )}
      {owner.error && (
        <Alert variant="destructive">
          {errorMessage(owner.error)}
          <Button onClick={() => void owner.refetch()} size="xs" variant="outline">
            Reload campaign
          </Button>
        </Alert>
      )}
      <TrainingJobEvidence campaign={campaign} job={shown} key={shown} view={view} />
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
  const jobQuery = useFinetuningJobQuery(job);
  const ended = isTerminalFinetuningStatus(jobQuery.data?.status ?? "");
  const agent = useQuery({
    enabled: view !== "checks",
    queryFn: ({ signal }) =>
      api.finetuningJobs.finetuningJobsTrainingAgentRetrieve({ id: job }, { signal }),
    queryKey: ["training-agent", job],
    refetchInterval: ended ? false : 5000,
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
  const error = jobQuery.error || agent.error || checks.error;
  const history = trainingHistory(agent.data);
  return (
    <div className="space-y-3">
      {error && (
        <Alert variant="destructive">
          {errorMessage(error)}
          <Button
            onClick={() => {
              void jobQuery.refetch();
              if (view !== "checks") void agent.refetch();
              if (view === "checks") void checks.refetch();
            }}
            size="xs"
            variant="outline"
          >
            Reload evidence
          </Button>
        </Alert>
      )}
      {view === "output" && (
        <>
          <section aria-label="Overall training job" className="space-y-2">
            <h3 className="text-xs font-medium">Overall training job</h3>
            <TrainingRecipe campaign={campaign} job={job} />
            <TrainingExecution job={job} onOpenChange={() => {}} open />
          </section>
          {agent.data && (
            <TerminalResult
              command="Training agent"
              output={history
                .map(
                  (entry) =>
                    `${new Date(entry.createdAt).toISOString()} ${entry.title} · ${entry.state}${entry.reason ? `\n${entry.reason}` : ""}${entry.details.length ? `\n${entry.details.join("\n")}` : ""}`
                )
                .join("\n")}
              status={
                jobQuery.data?.status === "failed"
                  ? "failed"
                  : jobQuery.data?.status === "cancelled"
                    ? "stopped"
                    : jobQuery.data?.status === "succeeded"
                      ? "success"
                      : "running"
              }
            />
          )}
          {agent.isPending && <LoadingState label="Loading training agent" />}
        </>
      )}
      {view === "history" && (
        <>
          {agent.isPending ? (
            <LoadingState label="Loading training history" />
          ) : history.length ? (
            <ol className="space-y-3 text-xs">
              {history.map((entry) => (
                <li className="space-y-1" key={entry.id}>
                  <p className="font-medium">
                    {entry.title} · {entry.state}
                  </p>
                  {entry.reason && <p className="text-muted-foreground">{entry.reason}</p>}
                  {entry.details.map((detail) => (
                    <p className="text-muted-foreground" key={detail}>
                      {detail}
                    </p>
                  ))}
                </li>
              ))}
            </ol>
          ) : (
            <p className="text-xs text-muted-foreground">
              The training agent has not reviewed or changed this run.
            </p>
          )}
          <p className="text-xs text-muted-foreground">
            Observed cost:{" "}
            {jobQuery.data?.costUsd == null ? "Unavailable" : `$${jobQuery.data.costUsd}`}
          </p>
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
