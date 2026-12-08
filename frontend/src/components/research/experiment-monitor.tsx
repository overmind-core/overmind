import { useInfiniteQuery, useQueries } from "@tanstack/react-query";

import api from "@/client";
import { SwarmRoster } from "@/components/ai-components/swarm-roster";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { LoadingState } from "@/components/ui/spinner";
import type { ExperimentActivity } from "@/openapi";
import { ActivityHistory } from "./activity-history";
import type { ExperimentRecord, ExperimentRun } from "./document";
import {
  campaignBindings,
  campaignEvents,
  campaignWorker,
  flowEvents,
  type MonitorEvent,
  operatorWorkers,
  text,
} from "./monitor-data";
import { record } from "./training-history-data";

export function ExperimentMonitor({
  experiment,
  run,
  revision,
  connectionError,
}: {
  experiment: ExperimentRecord;
  run?: ExperimentRun;
  revision: number;
  connectionError?: unknown;
}) {
  const activity = useInfiniteQuery({
    getNextPageParam: (page: ExperimentActivity) => page.nextBefore ?? undefined,
    initialPageParam: undefined as number | undefined,
    queryFn: ({ pageParam, signal }) =>
      api.researchExperiments.researchExperimentsActivityRetrieve(
        { before: pageParam, id: experiment.id },
        { signal }
      ),
    queryKey: ["experiment-activity", experiment.id],
    refetchInterval: 5000,
  });
  const bindings = campaignBindings(run);
  const campaigns = useQueries({
    queries: bindings.map((binding) => ({
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        api.trainingCampaigns.trainingCampaignsRetrieve({ id: binding.id }, { signal }),
      queryKey: ["training-campaign", binding.id],
      refetchInterval: (query: { state: { data?: { completedAt: Date | null } } }) =>
        query.state.data?.completedAt ? (false as const) : 5000,
    })),
  });
  const jobs = campaigns.flatMap((query, index) =>
    (query.data?.trials ?? []).map((trial) => ({
      campaign: bindings[index].id,
      ended: !!query.data?.completedAt,
      job: trial.job,
    }))
  );
  const runs = useQueries({
    queries: jobs.map(({ job }) => ({
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        api.finetuningJobs.finetuningJobsRetrieve({ id: job }, { signal }),
      queryKey: ["finetuning-job", job],
      staleTime: 30_000,
    })),
  });
  const agents = useQueries({
    queries: jobs.map(({ job, ended }) => ({
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        api.finetuningJobs.finetuningJobsTrainingAgentRetrieve({ id: job }, { signal }),
      queryKey: ["training-agent", job],
      refetchInterval: ended ? (false as const) : 5000,
    })),
  });
  const workers = [
    ...operatorWorkers(activity.data?.pages[0].agents ?? []),
    ...campaigns.flatMap((query, index) =>
      query.data ? [campaignWorker(bindings[index], query.data)] : []
    ),
  ];
  const journal: MonitorEvent[] = (
    activity.data?.pages.flatMap((page) => page.entries) ?? []
  ).flatMap((value) => {
    const entry = record(value);
    if (entry.run && entry.run !== run?.id) return [];
    if (!entry.run && entry.revision != null && entry.revision !== revision) return [];
    return [
      {
        actor: text(entry.operator),
        at: text(entry.at),
        details: [
          !entry.run && entry.revision == null
            ? "Experiment-wide record; no run link recorded."
            : "",
          text(entry.proposal),
        ].filter(Boolean),
        id: `operator:${entry.id}`,
        node: text(entry.node) || text(entry.stage),
        reason: text(entry.summary),
        run: text(entry.run),
        state: text(entry.state),
        title:
          entry.entry === "action"
            ? `${text(entry.operation).replaceAll("_", " ")}${entry.revision != null ? ` · v${entry.revision}` : ""}`
            : entry.kind === "suggestion"
              ? "Suggested correction"
              : entry.kind === "failure"
                ? "Investigate failure"
                : entry.run
                  ? "Operator observation"
                  : "Experiment observation",
      },
    ];
  });
  const entries = [
    ...journal,
    ...flowEvents(experiment, run),
    ...campaigns.flatMap((query, index) =>
      query.data
        ? campaignEvents(
            bindings[index],
            query.data,
            jobs.flatMap((job, jobIndex) =>
              job.campaign === bindings[index].id
                ? [
                    {
                      agent: agents[jobIndex].data,
                      createdAt: runs[jobIndex].data?.createdAt,
                      job: job.job,
                    },
                  ]
                : []
            )
          )
        : []
    ),
  ];
  const unique = [...new Map(entries.map((entry) => [entry.id, entry])).values()];
  const failed =
    activity.isError || [...campaigns, ...runs, ...agents].some((query) => query.isError);
  return (
    <div
      aria-label="Experiment monitoring"
      className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-4 py-4"
    >
      <div className="space-y-6">
        {connectionError != null && (
          <Alert variant="warning">
            Connection interrupted. Showing the last received experiment state.
          </Alert>
        )}
        {activity.isPending ? (
          <LoadingState label="Loading agents" />
        ) : (
          <SwarmRoster
            workers={workers.map((worker) => ({
              ...worker,
              history: (
                <ActivityHistory
                  entries={unique
                    .filter((entry) => entry.actor === (worker.historyActor ?? worker.id))
                    .sort((a, b) => new Date(b.at).getTime() - new Date(a.at).getTime())}
                />
              ),
            }))}
          />
        )}
        {failed && (
          <Alert variant="warning">
            Some monitoring records could not be loaded.
            <Button
              onClick={() => {
                void activity.refetch();
                for (const query of [...campaigns, ...runs, ...agents]) void query.refetch();
              }}
              size="xs"
              variant="secondary"
            >
              Retry
            </Button>
          </Alert>
        )}
        {activity.hasNextPage && (
          <Button
            disabled={activity.isFetchingNextPage}
            onClick={() => void activity.fetchNextPage()}
            size="xs"
            variant="secondary"
          >
            {activity.isFetchingNextPage
              ? "Loading earlier activity…"
              : "Load earlier operator activity"}
          </Button>
        )}
      </div>
    </div>
  );
}
