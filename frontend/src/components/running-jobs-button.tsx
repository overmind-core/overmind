// Adapted from https://www.aisdkagents.com/ai-components/notification-center
import { Fragment, useState } from "react";

import { useNavigate, useSearch } from "@tanstack/react-router";

import { ActivityFeedRow } from "@/components/activity-feed";
import { ActivityAssetChip, ActivityTaskChip } from "@/components/activity-links";
import { JobNotificationBadge } from "@/components/job-notification-badge";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { DateTime } from "@/components/ui/datetime";
import { Icon } from "@/components/ui/icons";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { SidebarMenuButton } from "@/components/ui/sidebar";
import { LoadingState } from "@/components/ui/spinner";
import { useActivity, useMarkActivitySeen } from "@/hooks/use-activity";
import { navigateToJob, useRunningJobs } from "@/hooks/use-running-jobs";
import { displayJobStatus, type RunningJobItem } from "@/lib/running-jobs";
import { cn } from "@/lib/utils";

function kindLabel(kind: RunningJobItem["kind"]): string {
  if (kind === "finetuning") return "Fine-tuning";
  if (kind === "optimizer") return "Optimiser";
  return "Eval";
}

function JobRow({
  job,
  onSelect,
  subtle,
}: {
  job: RunningJobItem;
  onSelect: (job: RunningJobItem) => void;
  subtle?: boolean;
}) {
  return (
    <div
      className={cn(
        "flex w-full items-center gap-2 px-3 py-2.5 text-left transition-colors hover:bg-accent/50 focus-visible:bg-accent/50 focus-visible:outline-none",
        subtle && "opacity-90"
      )}
    >
      <div className="min-w-0 flex-1">
        <div className="text-xs leading-6 text-muted-foreground">
          <button
            aria-label={`Open ${kindLabel(job.kind)} job ${job.title}`}
            className="font-medium text-foreground hover:underline"
            onClick={() => onSelect(job)}
            type="button"
          >
            {job.title}
          </button>
          : <JobTaskLink job={job} /> is {displayJobStatus(job.status).replaceAll("_", " ")}.
        </div>
        <span className="text-xs text-muted-foreground">
          <DateTime value={job.startedAt} />
        </span>
      </div>
    </div>
  );
}

function JobTaskLink({ job }: { job: RunningJobItem }) {
  const { projectId } = useSearch({ from: "/_auth" });
  if (!projectId) return null;
  return (
    <span>
      <ActivityTaskChip
        id={job.id}
        kind={
          job.kind === "finetuning"
            ? "finetune_job"
            : job.kind === "eval"
              ? "eval_run"
              : "optimizer_experiment"
        }
        projectId={projectId}
      />
      {job.datasetId && (
        <>
          {" "}
          for{" "}
          <ActivityAssetChip
            asset={{ id: job.datasetId, kind: "dataset", label: job.datasetName || "Dataset" }}
            projectId={projectId}
          />
        </>
      )}
      {job.capabilityId && (
        <>
          {" "}
          in{" "}
          <ActivityAssetChip
            asset={{
              id: job.capabilityId,
              kind: "capability",
              label: job.capabilityName || "Capability",
            }}
            projectId={projectId}
          />
        </>
      )}
    </span>
  );
}

export function RunningJobsButton() {
  const { projectId } = useSearch({ from: "/_auth" });
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const activity = useActivity(projectId);
  const markSeen = useMarkActivitySeen();
  const activityRows = [
    ...new Map(
      (activity.data?.pages.flatMap((page) => page.results) ?? []).map((event) => [event.id, event])
    ).values(),
  ].sort((a, b) => b.updatedAt.getTime() - a.updatedAt.getTime());
  const unread = activity.data?.pages[0]?.unseenCount ?? 0;
  // Snapshot taken on open, because opening clears the unseen completions.
  const [finishedInPanel, setFinishedInPanel] = useState<RunningJobItem[]>([]);
  const {
    running: runningJobs,
    unseenCompletions: completedJobs,
    clearUnseenCompletions,
    isLoading,
  } = useRunningJobs(projectId);
  const recordedTasks = new Set(activityRows.map((event) => event.taskId));
  const running = runningJobs.filter((job) => !recordedTasks.has(job.id));
  const unseenCompletions = completedJobs.filter((job) => !recordedTasks.has(job.id));

  const badgeCount =
    unread +
    (unseenCompletions.length > 0
      ? unseenCompletions.length
      : running.length > 0
        ? running.length
        : 0);
  const badgeTone = unread > 0 || unseenCompletions.length > 0 ? "success" : "running";
  const label =
    running.length > 0
      ? `${running.length} running job${running.length === 1 ? "" : "s"}`
      : unseenCompletions.length > 0
        ? `${unseenCompletions.length} finished job${unseenCompletions.length === 1 ? "" : "s"}`
        : unread > 0
          ? `${unread} unread notification${unread === 1 ? "" : "s"}`
          : "Notifications";

  const handleOpenChange = (next: boolean) => {
    setOpen(next);
    if (next) {
      setFinishedInPanel(unseenCompletions);
      clearUnseenCompletions();
      return;
    }
    setFinishedInPanel([]);
  };

  const handleSelect = (job: RunningJobItem) => {
    setOpen(false);
    if (!projectId) return;
    navigateToJob(navigate, job, projectId);
  };

  return (
    <Popover onOpenChange={handleOpenChange} open={open}>
      <PopoverTrigger asChild>
        <SidebarMenuButton aria-label={label} className="relative overflow-visible" tooltip={label}>
          <Icon.bell className="!size-[17px]" />
          <span className="sidebar-label group-data-[collapsible=icon]:hidden">Notifications</span>
          <JobNotificationBadge
            className="ml-auto group-data-[collapsible=icon]:absolute group-data-[collapsible=icon]:-right-1 group-data-[collapsible=icon]:-top-1"
            count={badgeCount}
            tone={badgeTone}
          />
        </SidebarMenuButton>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        className="w-88 max-w-[calc(100vw-2rem)] overflow-hidden p-0"
        onClick={(event) => {
          if (event.target instanceof Element && event.target.closest("a")) setOpen(false);
        }}
        side="right"
        sideOffset={6}
      >
        <div className="flex items-center justify-between border-b border-border/70 py-1.5 pl-3 pr-1.5">
          <p className="text-xs font-medium text-foreground">Notifications</p>
          <Button
            disabled={markSeen.isPending || unread === 0}
            onClick={() => {
              for (const page of activity.data?.pages ?? [])
                markSeen.mutate({
                  ids: page.results.filter((row) => !row.seen).map((row) => row.id),
                  project: projectId,
                  through: page.observedAt,
                });
            }}
            size="xs"
            variant="secondary"
          >
            Mark all read
          </Button>
        </div>
        {activity.error && <Alert variant="destructive">Couldn’t load activity.</Alert>}
        {markSeen.error && <Alert variant="destructive">Couldn’t mark activity read.</Alert>}

        {!projectId && activityRows.length === 0 ? (
          <p className="px-3 py-8 text-center text-xs text-muted-foreground">
            Choose a project to see running jobs.
          </p>
        ) : isLoading ? (
          <LoadingState label="Loading jobs" />
        ) : running.length === 0 &&
          finishedInPanel.length === 0 &&
          activityRows.length === 0 &&
          !activity.isLoading &&
          !activity.error ? (
          <div className="flex flex-col items-center gap-2 px-3 py-10 text-center">
            <Icon.bell className="size-4 text-muted-foreground" />
            <p className="text-xs text-muted-foreground">No notifications</p>
          </div>
        ) : (
          <div
            className="max-h-[min(480px,70vh)] overflow-y-auto p-1.5"
            onScroll={(event) => {
              const node = event.currentTarget;
              if (
                node.scrollHeight - node.scrollTop - node.clientHeight < 80 &&
                activity.hasNextPage &&
                !activity.isFetchingNextPage &&
                !activity.isFetchNextPageError
              )
                void activity.fetchNextPage();
            }}
          >
            {activity.isLoading && <LoadingState label="Loading activity" />}
            {activityRows.map((event, index) => (
              <Fragment key={event.id}>
                {(index === 0 ||
                  event.updatedAt.toDateString() !==
                    activityRows[index - 1].updatedAt.toDateString()) && (
                  <p className="px-3 pt-2 pb-1 text-xs text-muted-foreground">
                    {event.updatedAt.toLocaleDateString(undefined, {
                      day: "numeric",
                      month: "short",
                      year: "numeric",
                    })}
                  </p>
                )}
                <div
                  onClick={(e) => {
                    if (e.target instanceof Element && e.target.closest("a") && !event.seen)
                      markSeen.mutate({
                        ids: [event.id],
                        project: projectId,
                        through: event.updatedAt,
                      });
                  }}
                  onKeyDown={(e) => {
                    if (
                      e.key === "Enter" &&
                      e.target instanceof Element &&
                      e.target.closest("a") &&
                      !event.seen
                    )
                      markSeen.mutate({
                        ids: [event.id],
                        project: projectId,
                        through: event.updatedAt,
                      });
                  }}
                >
                  <ActivityFeedRow
                    activity={event}
                    compact
                    connectedAbove={
                      !!event.sequenceKey &&
                      event.sequenceKey === activityRows[index - 1]?.sequenceKey
                    }
                    connectedBelow={
                      !!event.sequenceKey &&
                      event.sequenceKey === activityRows[index + 1]?.sequenceKey
                    }
                  />
                </div>
              </Fragment>
            ))}
            {activity.hasNextPage && (
              <Button
                className="m-3"
                disabled={activity.isFetchingNextPage}
                onClick={() => void activity.fetchNextPage()}
                size="xs"
                variant="secondary"
              >
                Load earlier activity
              </Button>
            )}
            {finishedInPanel.length > 0 && (
              <div className="border-b border-border/70">
                <p className="px-3 py-2 text-xs font-semibold text-muted-foreground">
                  Just finished
                </p>
                {finishedInPanel.map((job) => (
                  <JobRow job={job} key={`done-${job.key}`} onSelect={handleSelect} subtle />
                ))}
              </div>
            )}
            {running.length > 0 ? (
              <div>
                {finishedInPanel.length > 0 && (
                  <p className="px-3 py-2 text-xs font-semibold text-muted-foreground">Running</p>
                )}
                {running.map((job) => (
                  <JobRow job={job} key={job.key} onSelect={handleSelect} />
                ))}
              </div>
            ) : null}
          </div>
        )}
      </PopoverContent>
    </Popover>
  );
}
