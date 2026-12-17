// Adapted from AI SDK Agents agent-inbox; see NOTICE.md.

import { useRef, useState } from "react";

import { Link } from "@tanstack/react-router";

import { AgentIdentityIcon } from "@/components/research/agent-icon";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import { writeClipboardText } from "@/lib/clipboard";
import { notify } from "@/lib/notify";
import { cn } from "@/lib/utils";
import type { AgentExecution } from "@/openapi";
import {
  formatRelative,
  isAttention,
  STATE_WORD,
  shortHeadline,
  useInboxClock,
  useInboxRuns,
} from "./inbox-runs";

function InboxStatus({ state }: { state: string }) {
  if (state === "running") return <Spinner className="size-3.5 text-info" size="sm" />;
  const tone: Record<string, string> = {
    blocked: "bg-warning",
    cancelled: "bg-muted-foreground",
    failed: "bg-destructive",
    succeeded: "bg-success",
  };
  return (
    <span
      aria-hidden
      className={cn(
        "inbox-status flex size-3.5 items-center justify-center text-card",
        tone[state] ?? "border border-dashed border-muted-foreground"
      )}
    >
      {state === "succeeded" && <Icon.success className="size-3 stroke-current" />}
      {state === "failed" && <span className="text-sm font-bold leading-none">×</span>}
      {state === "blocked" && <span className="text-xs font-bold">!</span>}
      {state === "cancelled" && <span className="h-0.5 w-2 bg-card" />}
    </span>
  );
}

function InboxRow({
  run,
  icon,
  projectId,
  active,
  onSelect,
  now,
}: {
  run: AgentExecution;
  icon?: string;
  projectId: string;
  active: boolean;
  onSelect?: () => void;
  now: number;
}) {
  const link = useRef<HTMLAnchorElement>(null);
  const headline = shortHeadline(run.objective);
  const search = { projectId, run: run.id };
  async function copyLink() {
    if (!link.current) return;
    try {
      await writeClipboardText(link.current.href);
      notify.success("Run link copied");
    } catch (error) {
      notify.error(error, "Couldn’t copy run link");
    }
  }
  return (
    <div className="group/row relative">
      <Link
        aria-current={active ? "page" : undefined}
        className={cn(
          "flex min-w-0 items-center gap-3 rounded-md p-2 transition-colors duration-150 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring motion-reduce:transition-none",
          active
            ? "bg-info/15"
            : "group-hover/row:bg-foreground/4 group-focus-within/row:bg-foreground/4"
        )}
        onClick={onSelect}
        ref={link}
        search={search}
        title={headline}
        to="/bots"
      >
        <span className="flex size-8 shrink-0 items-center justify-center overflow-hidden rounded-sm border border-border/60 bg-sidebar">
          {!icon && run.name === "Overmind" ? (
            <Icon.overmind className="size-4.5 text-warning" />
          ) : (
            <AgentIdentityIcon
              className={cn(
                "size-4.5",
                icon === "dataset" && "text-chart-3",
                icon === "finetuning" && "text-chart-2",
                icon === "observability" && "text-chart-4",
                icon === "eval" && "text-chart-1"
              )}
              name={icon}
            />
          )}
        </span>
        <span className="min-w-0 flex-1 space-y-0.5">
          <span className="block truncate font-medium leading-[17px] text-card-foreground/85">
            {headline}
          </span>
          <span className="block truncate leading-[18px] text-muted-foreground">
            {run.name} · {STATE_WORD[run.state] ?? run.state}
          </span>
        </span>
        <span className="flex shrink-0 flex-col items-center gap-1 group-focus-within/row:opacity-0 [@media(hover:hover)]:group-hover/row:opacity-0">
          <InboxStatus state={run.state} />
          <time
            className="text-xs leading-4 text-muted-foreground tabular-nums"
            dateTime={run.createdAt.toISOString()}
            title={run.createdAt.toLocaleString()}
          >
            {formatRelative(run.createdAt, now)}
          </time>
        </span>
      </Link>
      <div className="pointer-events-none absolute top-1/2 right-2 flex -translate-y-1/2 gap-0.5 rounded-md border border-border/70 bg-card p-0.5 text-muted-foreground opacity-0 transition-opacity duration-150 group-focus-within/row:pointer-events-auto group-focus-within/row:opacity-100 [@media(hover:hover)]:group-hover/row:pointer-events-auto [@media(hover:hover)]:group-hover/row:opacity-100 motion-reduce:transition-none">
        <Button
          aria-label="Copy run link"
          onClick={copyLink}
          size="icon-xs"
          title="Copy run link"
          variant="ghost"
        >
          <Icon.copy className="size-3.5" />
        </Button>
        <Button
          aria-label="Open run in new tab"
          onClick={() => {
            if (link.current) window.open(link.current.href, "_blank", "noopener");
          }}
          size="icon-xs"
          title="Open run in new tab"
          variant="ghost"
        >
          <Icon.externalLink className="size-3.5" />
        </Button>
      </div>
    </div>
  );
}

export function AgentInboxPanel({
  projectId,
  selectedRun,
  onSelect,
  icons,
  onAgents,
}: {
  projectId: string;
  selectedRun?: string;
  onSelect?: () => void;
  icons: Map<string, string>;
  onAgents: () => void;
}) {
  const [search, setSearch] = useState<string | null>(null);
  const [page, setPage] = useState(1);
  const now = useInboxClock();
  const runs = useInboxRuns(projectId, page, search ?? "");
  const results = runs.data?.results ?? [];
  const groups = [
    { items: results.filter((run) => isAttention(run.state)), title: "Needs you" },
    { items: results.filter((run) => !isAttention(run.state)), title: "Everything else" },
  ];
  function updateSearch(value: string | null) {
    setPage(1);
    setSearch(value);
  }
  return (
    <nav
      aria-label="Agent inbox"
      className={cn(
        "agent-inbox flex h-full min-h-0 flex-col gap-1 overflow-hidden bg-card p-2 text-card-foreground",
        !onSelect && "workspace-frame transition-colors hover:border-border"
      )}
    >
      <div
        className={cn(
          "flex h-8 shrink-0 items-center gap-2",
          search === null && "px-1",
          onSelect && "pr-12"
        )}
      >
        {search === null ? (
          <>
            <h2 className="min-w-0 flex-1">
              <button
                aria-label="Show agents"
                className="flex cursor-pointer items-center gap-2 rounded-xs font-medium leading-tight hover:text-info focus-visible:ring-2 focus-visible:ring-ring"
                onClick={onAgents}
                title="Show agents"
                type="button"
              >
                <span className="flex size-6 items-center justify-center rounded-xs bg-info/20 text-info">
                  <Icon.inbox className="size-3.5" />
                </span>
                All inboxes
              </button>
            </h2>
            <Button
              aria-label="Search inbox"
              className="text-muted-foreground"
              onClick={() => updateSearch("")}
              size="icon-xs"
              variant="ghost"
            >
              <Icon.search className="size-3.5" />
            </Button>
          </>
        ) : (
          <div className="relative flex w-full items-center text-muted-foreground">
            <Icon.search aria-hidden className="pointer-events-none absolute left-2 size-3.5" />
            <Input
              aria-label="Search inbox"
              autoFocus
              className="rounded-md border-transparent bg-wash-subtle px-8 text-foreground focus-visible:border-border focus-visible:ring-0"
              onChange={(e) => updateSearch(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Escape") {
                  e.stopPropagation();
                  updateSearch(null);
                }
              }}
              placeholder="Search all inboxes"
              value={search}
            />
            <Button
              aria-label="Close inbox search"
              className="absolute right-1"
              onClick={() => updateSearch(null)}
              size="icon-xs"
              variant="ghost"
            >
              <Icon.add aria-hidden className="rotate-45" />
            </Button>
          </div>
        )}
      </div>
      <div
        className="inbox-scroll -mx-1 min-h-0 flex-1 overflow-y-auto overscroll-contain px-1 pb-4"
        key={`${page}-${search ?? ""}`}
      >
        {runs.isPending && <Spinner aria-label="Loading inbox" className="mx-auto my-4" />}
        {runs.isError && (
          <div className="space-y-2 p-2 text-sm text-muted-foreground" role="alert">
            <p>Couldn’t load runs</p>
            <Button onClick={() => void runs.refetch()} size="xs" variant="secondary">
              Retry
            </Button>
          </div>
        )}
        {runs.isSuccess && !results.length && (
          <p className="p-2 text-sm text-muted-foreground">
            {search ? "No matching runs" : "No runs yet"}
          </p>
        )}
        {groups.map(
          ({ title, items }) =>
            items.length > 0 && (
              <section className="pt-1 [&+section]:pt-3" key={title}>
                <h3 className="px-2 pb-1 text-xs leading-4 text-muted-foreground">{title}</h3>
                {items.map((run) => (
                  <InboxRow
                    active={selectedRun === run.id}
                    icon={icons.get(run.name)}
                    key={run.id}
                    now={now}
                    onSelect={onSelect}
                    projectId={projectId}
                    run={run}
                  />
                ))}
              </section>
            )
        )}
        {(page > 1 || runs.data?.next) && (
          <div className="flex items-center justify-between px-3 py-2 text-xs text-muted-foreground">
            <Button
              aria-label="Newer runs"
              disabled={page === 1}
              onClick={() => setPage(page - 1)}
              size="icon-sm"
              variant="ghost"
            >
              <Icon.chevronLeft />
            </Button>
            Page {page}
            <Button
              aria-label="Older runs"
              disabled={!runs.data?.next}
              onClick={() => setPage(page + 1)}
              size="icon-sm"
              variant="ghost"
            >
              <Icon.chevronRight />
            </Button>
          </div>
        )}
      </div>
    </nav>
  );
}
