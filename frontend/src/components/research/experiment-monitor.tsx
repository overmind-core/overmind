import { useInfiniteQuery, useQueries } from "@tanstack/react-query";

import api from "@/client";
import { CommitHistory } from "@/components/ai-components/commit-history";
import { SwarmRoster } from "@/components/ai-components/swarm-roster";
import { Alert } from "@/components/ui/alert";
import { badgeVariants } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { LoadingState } from "@/components/ui/spinner";
import type { ExperimentActivity } from "@/openapi";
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

function InlineEvidence({ text }: { text: string }) {
  const parts = [...text.matchAll(/\b\d+\.\d+\b|\b\d+(?:,\d{3})* (?:steps|examples|rows)\b/g)];
  let end = 0;
  return (
    <>
      {parts.map((match) => {
        const prefix = text.slice(end, match.index);
        end = match.index + match[0].length;
        return (
          <span key={match.index}>
            {prefix}
            <span
              className={badgeVariants({
                className: "inline-flex align-baseline",
                variant: "neutral",
              })}
            >
              {match[0]}
            </span>
          </span>
        );
      })}
      {text.slice(end)}
    </>
  );
}

function ActivityHistory({ entries }: { entries: MonitorEvent[] }) {
  return (
    <CommitHistory
      branch="Activity"
      className="border-0 bg-transparent p-0"
      classNames={{ header: "hidden" }}
      commits={entries.map((entry) => ({
        commits: [
          {
            content: (
              <div
                className="space-y-2 rounded-md bg-muted p-3 text-xs leading-relaxed"
                data-slot="experiment-activity-detail"
              >
                <p className="break-words leading-6">
                  <InlineEvidence text={entry.reason || "No explanation recorded."} />
                  {entry.evidence?.length ? (
                    <>
                      {" "}
                      Recorded:{" "}
                      {entry.evidence.map((item) => (
                        <span key={item}>
                          {" "}
                          <span
                            className={badgeVariants({
                              className: "inline-flex max-w-full whitespace-normal align-baseline",
                              variant: "neutral",
                            })}
                          >
                            {item}
                          </span>
                        </span>
                      ))}
                      .
                    </>
                  ) : null}
                </p>
                {entry.details?.map((detail) => (
                  <p className="whitespace-pre-wrap break-words" key={detail}>
                    {detail}
                  </p>
                ))}
              </div>
            ),
            id: `${entry.id}:reason`,
            title: "",
          },
        ],
        id: entry.id,
        tag: entry.state ? { label: entry.state, tone: "neutral" as const } : undefined,
        timestamp: entry.at,
        title: entry.node
          ? [
              `${entry.title.replace(/ on .+$/, "")} on `,
              {
                label: entry.title.split(" on ").slice(1).join(" on ") || entry.node,
                path: entry.node,
                type: "file" as const,
              },
            ]
          : entry.title,
      }))}
      emptyMessage="No recorded activity."
    />
  );
}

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
