// Adapted from the AI SDK Agents Task Thread and Actor Byline previews. See NOTICE.md.
import { useState } from "react";

import { useInfiniteQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";

import api from "@/client";
import { AgentIdentityIcon } from "@/components/research/agent-icon";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { LoadingState } from "@/components/ui/spinner";
import { humanizeKey } from "@/lib/label-case";
import { errorMessage } from "@/lib/notify";
import { cn } from "@/lib/utils";
import type { AgentBoardEntry as Entry, PaginatedAgentBoardEntryList } from "@/openapi";
import { StatusSquare } from "./agent-run-tree";
import { Markdown } from "./markdown";

const tones = [
  "bg-cat-1/15 text-cat-1",
  "bg-cat-2/15 text-cat-2",
  "bg-cat-3/15 text-cat-3",
  "bg-cat-4/15 text-cat-4",
  "bg-cat-5/15 text-cat-5",
  "bg-cat-6/15 text-cat-6",
];
const labels: Record<string, string> = {
  admitted: "Started work",
  blocked: "Blocked",
  decision_answered: "Received an answer",
  delegated: "Delegated work",
  dependency_needed: "Requested a dependency",
  feedback_received: "Received feedback",
  input_handled: "Processed input",
  input_received: "Received input",
  plan_updated: "Updated the plan",
  recovered: "Resumed work",
};

function Timestamp({ entry }: { entry: Entry }) {
  const date = entry.createdAt;
  return (
    <time
      className="shrink-0 text-xs tabular-nums text-muted-foreground"
      dateTime={date.toISOString()}
      title={date.toLocaleString()}
    >
      {date.toLocaleTimeString([], { hour: "2-digit", hour12: false, minute: "2-digit" })}
    </time>
  );
}

function OwnerChip({ entry }: { entry: Entry }) {
  const [failed, setFailed] = useState(false);
  const initials = entry.owner
    .split(/\s+/)
    .slice(0, 2)
    .map((word) => word[0])
    .join("")
    .toUpperCase();
  return (
    <span
      aria-hidden
      className="absolute -right-1 -bottom-1 grid size-4 place-items-center overflow-hidden rounded-sm border-2 border-card bg-foreground text-xs leading-none text-background"
      title={entry.owner}
    >
      {entry.systemOwned ? (
        <img alt="" className="size-full" src="/favicon.png" />
      ) : entry.ownerAvatar && !failed ? (
        <img
          alt=""
          className="size-full object-cover"
          onError={() => setFailed(true)}
          referrerPolicy="no-referrer"
          src={entry.ownerAvatar}
        />
      ) : (
        <span className="scale-75">{initials}</span>
      )}
    </span>
  );
}

function ActorByline({ entry }: { entry: Entry }) {
  return (
    <header className="flex min-w-0 items-center gap-2">
      <span
        className={cn(
          "relative mr-1 grid size-6 shrink-0 place-items-center rounded-sm",
          entry.agent
            ? tones[Number.parseInt(entry.agent.slice(0, 6), 16) % tones.length]
            : "bg-wash-raised"
        )}
      >
        {entry.agent ? (
          <AgentIdentityIcon className="size-4" name={entry.icon} />
        ) : (
          <img alt="" className="size-4" src="/favicon.png" />
        )}
        {entry.agent && <OwnerChip entry={entry} />}
      </span>
      <span className="truncate font-medium" title={entry.name}>
        {entry.name}
      </span>
      {entry.agent && (
        <span className="truncate text-muted-foreground" title={entry.owner}>
          via {entry.owner}
        </span>
      )}
      <Timestamp entry={entry} />
    </header>
  );
}

function isStep(entry: Entry) {
  return (
    !entry.message &&
    !["finished", "cancelled", "blocked", "admitted", "delegated"].includes(entry.kind)
  );
}

function stepTitle(entry: Entry) {
  return entry.operation
    ? humanizeKey(entry.operation)
    : (labels[entry.kind] ?? humanizeKey(entry.kind));
}

function ActivitySteps({ entries }: { entries: Entry[] }) {
  const calls = entries.filter((e) => e.kind === "action").length;
  const failed = entries.filter((e) => e.state === "failed").length;
  return (
    <details className="group/calls text-muted-foreground">
      <summary className="flex cursor-pointer list-none items-center gap-2 hover:text-foreground [&::-webkit-details-marker]:hidden">
        <Icon.chevronRight className="-ml-7 mr-1 size-4 transition-transform group-open/calls:rotate-90" />
        {entries.length === 1
          ? stepTitle(entries[0])
          : calls === entries.length
            ? `${calls} tool calls`
            : `${entries.length} steps`}
        {failed > 0 && <span className="text-xs text-warning">{failed} failed</span>}
      </summary>
      <ol className="mt-2 space-y-2 border-l border-border/70 pl-3">
        {entries.map((e) => (
          <li className="flex items-baseline gap-2 text-xs" key={e.id}>
            <span className="min-w-0 flex-1 break-words text-foreground">{stepTitle(e)}</span>
            <span>{humanizeKey(e.state)}</span>
            <Timestamp entry={e} />
          </li>
        ))}
      </ol>
    </details>
  );
}

function Post({ entries }: { entries: Entry[] }) {
  const blocks: Entry[][] = [];
  for (const e of entries) {
    const previous = blocks.at(-1);
    if (previous && isStep(e) && isStep(previous[0])) previous.push(e);
    else blocks.push([e]);
  }
  return (
    <article className="space-y-2">
      <ActorByline entry={entries[0]} />
      <div className="space-y-3 pl-9 leading-relaxed [overflow-wrap:anywhere]">
        {blocks.map((block) => {
          const e = block[0];
          if (isStep(e)) return <ActivitySteps entries={block} key={e.id} />;
          const label =
            e.kind === "finished"
              ? humanizeKey(e.state || e.kind)
              : (labels[e.kind] ?? humanizeKey(e.kind));
          return (
            <div className="space-y-1" key={e.id}>
              <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
                <span>{label}</span>
                {e.id !== entries[0].id && <Timestamp entry={e} />}
              </div>
              {e.message && <Markdown text={e.message} />}
            </div>
          );
        })}
      </div>
    </article>
  );
}

export function BoardThreads({ entries, projectId }: { entries: Entry[]; projectId: string }) {
  // The cursor walks newest first. Keep recent runs first and read each conversation forwards.
  const threads = new Map<string, Entry[]>();
  for (const e of entries) {
    const thread = threads.get(e.run);
    if (thread) thread.push(e);
    else threads.set(e.run, [e]);
  }
  return (
    <>
      {Array.from(threads, ([run, events]) => {
        const latest = events[0];
        const posts: Entry[][] = [];
        for (const e of events.slice().reverse()) {
          const previous = posts.at(-1);
          if (previous?.[0].task === e.task) previous.push(e);
          else posts.push([e]);
        }
        return (
          <section
            className="space-y-5 border-b border-border/70 py-5 first:pt-0 last:border-0"
            key={run}
          >
            <Link
              className="flex items-center gap-2.5 hover:underline"
              search={{ projectId, run }}
              title="Open run"
              to="/bots"
            >
              <StatusSquare state={latest.runState} />
              <h2 className="line-clamp-2 min-w-0 flex-1 break-words font-medium">
                {latest.title}
              </h2>
              <span className="shrink-0 text-xs text-muted-foreground">
                {latest.createdAt.toLocaleDateString(undefined, { day: "numeric", month: "short" })}
              </span>
              <Icon.chevronRight className="size-3.5 shrink-0 text-muted-foreground" />
            </Link>
            {posts.map((group) => (
              <Post entries={group} key={group[0].id} />
            ))}
          </section>
        );
      })}
    </>
  );
}

export function AgentBoard({ projectId }: { projectId: string }) {
  const board = useInfiniteQuery({
    getNextPageParam: (page: PaginatedAgentBoardEntryList) =>
      page.next
        ? (new URL(page.next, window.location.origin).searchParams.get("cursor") ?? undefined)
        : undefined,
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) =>
      api.agentTasks.agentTasksBoardList({ cursor: pageParam, project: projectId }, { signal }),
    queryKey: ["agent-board", projectId],
    refetchInterval: 5000,
  });
  if (board.isPending) return <LoadingState label="Loading agent activity" />;
  const entries = board.data?.pages.flatMap((page) => page.results) ?? [];
  return (
    <div className="min-w-0 text-sm [&>section:first-of-type]:pt-0">
      <h1 className="sr-only">Board</h1>
      {board.isError && (
        <Alert variant="destructive">
          {errorMessage(board.error)}
          <Button onClick={() => void board.refetch()} size="xs" variant="secondary">
            Retry
          </Button>
        </Alert>
      )}
      {board.isSuccess && !entries.length && (
        <EmptyState icon={Icon.agent} title="No agent activity yet" />
      )}
      <BoardThreads entries={entries} projectId={projectId} />
      {board.hasNextPage && (
        <Button
          className="my-4"
          disabled={board.isFetching}
          onClick={() => void board.fetchNextPage()}
          size="sm"
          variant="secondary"
        >
          Older activity
        </Button>
      )}
    </div>
  );
}
