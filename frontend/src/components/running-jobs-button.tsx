// Adapted from https://www.aisdkagents.com/ai-components/notification-center
import { Fragment, type ReactNode, useState } from "react";

import { useNavigate, useSearch } from "@tanstack/react-router";
import { format, isToday, isYesterday } from "date-fns";

import { ActivityAssetLink, ActivityTaskLink } from "@/components/activity-links";
import { CodingAgentIcon } from "@/components/coding-agent-icon";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { DateTime } from "@/components/ui/datetime";
import { Icon } from "@/components/ui/icons";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { SidebarMenuButton } from "@/components/ui/sidebar";
import { LoadingState } from "@/components/ui/spinner";
import { useActivity, useActivityHighlights, useMarkActivitySeen } from "@/hooks/use-activity";
import { navigateToJob, useRunningJobs } from "@/hooks/use-running-jobs";
import { displayJobStatus, type RunningJobItem } from "@/lib/running-jobs";
import type { Activity } from "@/openapi";

const linkedTasks = new Set(["dataset_run", "finetune_job", "eval_run", "optimizer_experiment"]);

function dayLabel(date: Date) {
  if (isToday(date)) return "Today";
  if (isYesterday(date)) return "Yesterday";
  return format(date, "d MMM yyyy");
}

function DayHeading({ children }: { children: ReactNode }) {
  return <li className="px-2 pt-2 pb-0.5 text-xs text-muted-foreground">{children}</li>;
}

function NotificationRow({
  mark,
  title,
  detail,
  date,
  unread = false,
}: {
  mark: ReactNode;
  title: ReactNode;
  detail: string;
  date?: Date | string;
  unread?: boolean;
}) {
  return (
    <div className="relative flex min-h-9 items-center gap-2 rounded-sm px-2 py-1 text-xs transition-colors hover:bg-accent focus-within:bg-accent">
      <div className="relative flex size-6 shrink-0 items-center justify-center rounded-sm bg-wash-raised">
        {mark}
      </div>
      <div className="flex min-w-0 flex-1 items-center gap-1.5">
        <div className="min-w-0 max-w-2/3 shrink-0">{title}</div>
        <span className="min-w-0 truncate text-muted-foreground" title={detail}>
          {detail}
        </span>
      </div>
      {date && (
        <DateTime
          className="shrink-0 whitespace-nowrap text-muted-foreground"
          compact
          value={date}
        />
      )}
      <span className="flex size-1.5 shrink-0 items-center justify-center">
        {unread && (
          <span aria-label="Unread" className="size-full rounded-xs bg-foreground" role="img" />
        )}
      </span>
    </div>
  );
}

function ActivityNotification({
  event,
  onRead,
  onOpen,
}: {
  event: Activity;
  onRead: () => void;
  onOpen: () => void;
}) {
  const highlights = useActivityHighlights();
  const asset = event.assets[0];
  const hasLink =
    !!event.project && (!!asset || (!!event.taskId && linkedTasks.has(event.taskKind)));
  const outcome =
    event.status === "completed"
      ? { Glyph: Icon.success, tone: "bg-success text-success-foreground" }
      : event.status === "failed" || event.status === "cancelled"
        ? { Glyph: Icon.failed, tone: "bg-destructive text-destructive-foreground" }
        : { Glyph: Icon.job, tone: "bg-info text-info-foreground" };
  const open = () => {
    onRead();
    onOpen();
  };
  return (
    <li
      className={highlights[`activity:${event.id}`] ? "activity-highlight rounded-sm" : undefined}
    >
      <NotificationRow
        date={event.updatedAt}
        detail={hasLink ? event.action : event.actorName}
        mark={
          <>
            <CodingAgentIcon kind={event.actorKind} />
            <span
              aria-label={event.status}
              className={`absolute -right-0.5 -bottom-0.5 flex size-3.5 items-center justify-center rounded-xs border border-popover ${outcome.tone}`}
              role="img"
            >
              <outcome.Glyph aria-hidden className="size-2.5" />
            </span>
          </>
        }
        title={
          event.project && asset ? (
            <ActivityAssetLink asset={asset} onClick={open} projectId={event.project} />
          ) : hasLink && event.project ? (
            <ActivityTaskLink
              id={event.taskId}
              kind={event.taskKind}
              onClick={open}
              projectId={event.project}
            />
          ) : (
            <button
              className="block max-w-full truncate text-left font-medium text-foreground outline-none after:absolute after:inset-0"
              onClick={onRead}
              type="button"
            >
              {event.action}
            </button>
          )
        }
        unread={!event.seen}
      />
    </li>
  );
}

function JobNotification({ job, onSelect }: { job: RunningJobItem; onSelect: () => void }) {
  const Glyph = { eval: Icon.evaluations, finetuning: Icon.training, optimizer: Icon.optimiser }[
    job.kind
  ];
  return (
    <li>
      <NotificationRow
        date={job.startedAt}
        detail={displayJobStatus(job.status).replaceAll("_", " ")}
        mark={<Glyph className="size-4" />}
        title={
          <button
            className="block max-w-full truncate text-left font-medium text-foreground outline-none after:absolute after:inset-0"
            onClick={onSelect}
            type="button"
          >
            {job.title}
          </button>
        }
      />
    </li>
  );
}

export function RunningJobsButton() {
  const { projectId } = useSearch({ from: "/_auth" });
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const activity = useActivity(projectId);
  const markSeen = useMarkActivitySeen();
  const firstPage = activity.data?.pages[0];
  const activityRows = [
    ...new Map(
      (activity.data?.pages.flatMap((page) => page.results) ?? []).map((event) => [event.id, event])
    ).values(),
  ].sort((a, b) => b.updatedAt.getTime() - a.updatedAt.getTime());
  const unread = firstPage?.unseenCount ?? 0;
  const { running, unseenCompletions, clearUnseenCompletions, isLoading } =
    useRunningJobs(projectId);
  const [finishedInPanel, setFinishedInPanel] = useState<RunningJobItem[]>([]);
  const recordedTasks = new Set(activityRows.map((event) => event.taskId));
  const liveJobs = running.filter((job) => !recordedTasks.has(job.id));
  const finishedJobs = finishedInPanel.filter((job) => !recordedTasks.has(job.id));

  const handleOpenChange = (next: boolean) => {
    setOpen(next);
    setFinishedInPanel(next ? unseenCompletions : []);
    if (next) clearUnseenCompletions();
  };

  const handleSelect = (job: RunningJobItem) => {
    handleOpenChange(false);
    if (projectId) navigateToJob(navigate, job, projectId);
  };

  return (
    <Popover onOpenChange={handleOpenChange} open={open}>
      <PopoverTrigger asChild>
        <SidebarMenuButton
          aria-label={unread > 0 ? `Notifications, ${unread} unread` : "Notifications"}
          className="relative overflow-visible text-muted-foreground"
          tooltip="Notifications"
        >
          <Icon.bell className="!size-[17px]" />
          <span className="sidebar-label group-data-[collapsible=icon]:hidden">Notifications</span>
          {unread > 0 && (
            <span
              aria-hidden
              className="pointer-events-none ml-auto inline-flex h-4 min-w-4 items-center justify-center bg-foreground px-0.5 text-xs font-semibold leading-none text-background tabular-nums group-data-[collapsible=icon]:absolute group-data-[collapsible=icon]:-top-1.5 group-data-[collapsible=icon]:-right-1 group-data-[collapsible=icon]:h-3"
              style={{ borderRadius: 999 }}
            >
              {unread > 9 ? "9+" : unread}
            </span>
          )}
        </SidebarMenuButton>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        aria-label="Notifications"
        className="w-88 max-w-[calc(100vw-2rem)] overflow-hidden p-0 motion-reduce:animate-none"
        side="right"
        sideOffset={6}
      >
        <div className="flex items-center justify-between gap-2 px-3 py-1.5">
          <p className="text-xs font-medium text-foreground">Notifications</p>
          <button
            className="h-6 rounded-sm px-1 text-xs text-muted-foreground hover:text-foreground focus-visible:outline-ring disabled:opacity-50"
            disabled={markSeen.isPending || unread === 0}
            onClick={() => {
              if (firstPage)
                markSeen.mutate({
                  all: true,
                  ids: [],
                  project: projectId,
                  through: firstPage.observedAt,
                });
            }}
            type="button"
          >
            Mark all read
          </button>
        </div>
        {activity.error && !activity.isFetchNextPageError && (
          <Alert variant="destructive">Couldn’t load notifications.</Alert>
        )}
        {markSeen.error && <Alert variant="destructive">Couldn’t mark notifications read.</Alert>}
        <div
          className="max-h-[min(440px,65vh)] overflow-y-auto overscroll-contain px-1.5 pb-1.5"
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
          <ul>
            {liveJobs.length > 0 && <DayHeading>Running</DayHeading>}
            {liveJobs.map((job) => (
              <JobNotification job={job} key={job.key} onSelect={() => handleSelect(job)} />
            ))}
            {finishedJobs.length > 0 && <DayHeading>Just finished</DayHeading>}
            {finishedJobs.map((job) => (
              <JobNotification job={job} key={job.key} onSelect={() => handleSelect(job)} />
            ))}
            {activityRows.map((event, index) => (
              <Fragment key={event.id}>
                {event.updatedAt.toDateString() !==
                  activityRows[index - 1]?.updatedAt.toDateString() && (
                  <DayHeading>{dayLabel(event.updatedAt)}</DayHeading>
                )}
                <ActivityNotification
                  event={event}
                  onOpen={() => handleOpenChange(false)}
                  onRead={() => {
                    if (!event.seen && firstPage)
                      markSeen.mutate({
                        ids: [event.id],
                        project: projectId,
                        through: firstPage.observedAt,
                      });
                  }}
                />
              </Fragment>
            ))}
          </ul>
          {(activity.isLoading || isLoading || activity.isFetchingNextPage) && (
            <LoadingState label="Loading notifications" />
          )}
          {!activity.error &&
            !activity.isLoading &&
            !isLoading &&
            liveJobs.length + finishedJobs.length + activityRows.length === 0 && (
              <div className="flex flex-col items-center gap-2 px-3 py-8 text-center text-xs text-muted-foreground">
                <Icon.bell className="size-4" />
                No notifications
              </div>
            )}
          {activity.hasNextPage && !activity.isFetchingNextPage && (
            <Button
              className="m-2"
              onClick={() => void activity.fetchNextPage()}
              size="xs"
              variant="secondary"
            >
              {activity.isFetchNextPageError
                ? "Retry loading notifications"
                : "Load earlier notifications"}
            </Button>
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
}
