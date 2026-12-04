import { useInfiniteQuery, useQueries } from "@tanstack/react-query";

import api from "@/client";
import { SwarmRoster } from "@/components/ai-components/swarm-roster";
import { Alert } from "@/components/ui/alert";
import { Badge, badgeVariants } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { DateTime } from "@/components/ui/datetime";
import { LoadingState } from "@/components/ui/spinner";
import type { ExperimentActivity } from "@/openapi";
import type { ExperimentRecord, ExperimentRun } from "./document";
import {
  campaignBindings,
  campaignEvents,
  campaignWorker,
  flowEvents,
  type MonitorEvent,
  objects,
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
  if (!entries.length)
    return <p className="text-xs text-muted-foreground">No recorded activity.</p>;
  return (
    <ol className="space-y-1">
      {entries.map((entry) => (
        <li key={entry.id}>
          <Collapsible>
            <CollapsibleTrigger asChild>
              <button
                className="flex w-full items-start gap-2 rounded-sm p-2 text-left text-xs hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                type="button"
              >
                <span className="min-w-0 flex-1 break-words">{entry.title}</span>
                {entry.node && !entry.title.includes(` on ${entry.node}`) && (
                  <Badge variant="neutral">{entry.node}</Badge>
                )}
                {entry.state && <Badge variant="neutral">{entry.state}</Badge>}
                <DateTime className="shrink-0 text-muted-foreground" compact value={entry.at} />
              </button>
            </CollapsibleTrigger>
            <CollapsibleContent
              className="space-y-2 rounded-md bg-muted p-3 text-xs leading-relaxed"
              data-slot="experiment-activity-detail"
            >
              <DateTime exact value={entry.at} />
              <p className="whitespace-pre-wrap break-words leading-6">
                <InlineEvidence text={entry.reason || "No explanation recorded."} />
              </p>
              {entry.details?.map((detail) => (
                <p className="whitespace-pre-wrap break-words" key={detail}>
                  {detail}
                </p>
              ))}
              {entry.evidence?.map((item) => (
                <Badge className="max-w-full whitespace-normal" key={item} variant="neutral">
                  {item}
                </Badge>
              ))}
            </CollapsibleContent>
          </Collapsible>
        </li>
      ))}
    </ol>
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
      refetchInterval: 5000,
    })),
  });
  const jobs = campaigns.flatMap((query, index) =>
    objects(query.data?.record.trials).flatMap((trial) =>
      text(trial.job) ? [{ campaign: bindings[index].id, job: text(trial.job) }] : []
    )
  );
  const executions = useQueries({
    queries: jobs.map(({ job }) => ({
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        api.trainingExecutions.trainingExecutionsList({ job }, { signal }),
      queryKey: ["training-executions", job],
      refetchInterval: 5000,
    })),
  });
  const workers = [
    ...operatorWorkers(activity.data?.pages[0].agents ?? []),
    ...campaigns.flatMap((query, index) =>
      query.data ? [campaignWorker(bindings[index], query.data.record)] : []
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
            query.data.record,
            executions.flatMap((execution, jobIndex) =>
              jobs[jobIndex].campaign === bindings[index].id ? (execution.data ?? []) : []
            )
          )
        : []
    ),
  ];
  const unique = [...new Map(entries.map((entry) => [entry.id, entry])).values()];
  const failed =
    activity.isError || campaigns.some((q) => q.isError) || executions.some((q) => q.isError);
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
                for (const query of [...campaigns, ...executions]) void query.refetch();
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
