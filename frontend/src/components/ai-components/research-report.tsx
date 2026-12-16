// Adapted from AI SDK Agents research-report; see NOTICE.md.

import { useMemo } from "react";

import { Link, useNavigate } from "@tanstack/react-router";

import { extractAgentRunRefs } from "@/components/ai-components/agent-run-refs";
import { StatusSquare } from "@/components/ai-components/agent-run-tree";
import type { ResolveCitation } from "@/components/ai-components/chat-inline-citation";
import { citationForHref, embedInlineRefs } from "@/components/ai-components/inline-refs";
import { Markdown } from "@/components/ai-components/markdown";
import { RefText } from "@/components/ai-components/ref-text";
import { useCopy } from "@/components/ui/block-actions";
import { Icon } from "@/components/ui/icons";
import { formatCost, formatDuration } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import { newWorkspaceTab } from "@/lib/workspace-navigation";
import type { AgentTaskDetail } from "@/openapi";

const STATE_WORD: Record<string, string> = {
  blocked: "Blocked",
  cancelled: "Cancelled",
  failed: "Failed",
  queued: "Queued",
  running: "Running",
  succeeded: "Done",
  waiting: "Waiting",
};

function shortHeadline(raw: string, maxLen = 140): string {
  const clean = raw.replace(/\s+/g, " ").trim();
  if (!clean) return "Agent run";
  const match = clean.match(/^(.+?[.!?])(?:\s|$)/);
  const sentence = match ? match[1] : clean;
  return sentence.length <= maxLen ? sentence : `${sentence.slice(0, maxLen - 1).trimEnd()}…`;
}

function formatDate(value: Date): string {
  return value.toLocaleDateString("en-GB", {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
}

function tabSearch(projectId: string, section: string, extra?: Record<string, string>) {
  return { ...extra, projectId, workspaceTab: newWorkspaceTab(section) };
}

export function ResearchReport({
  root,
  tasks = [],
  durationMs,
  costUsd,
  className,
}: {
  root: AgentTaskDetail;
  tasks?: AgentTaskDetail[];
  durationMs?: number | null;
  costUsd?: number | null;
  className?: string;
}) {
  const navigate = useNavigate();
  const summary = typeof root.result?.summary === "string" ? root.result.summary.trim() : "";
  const title = shortHeadline(root.objective, 140);
  const refs = useMemo(() => extractAgentRunRefs(root, tasks), [root, tasks]);
  const markdown = useMemo(
    () => embedInlineRefs(summary, refs, root.project),
    [refs, root.project, summary]
  );
  const resolveCitation = useMemo<ResolveCitation>(
    () => (href) => citationForHref(href, navigate),
    [navigate]
  );
  const { copied, copy } = useCopy(summary || title);
  const meta: string[] = [formatDate(root.createdAt)];
  if (durationMs != null) meta.push(formatDuration(durationMs));
  if (costUsd != null && costUsd > 0) meta.push(formatCost(costUsd));

  return (
    <article
      className={cn(
        "flex w-full min-w-0 flex-col rounded-md border border-border/70 bg-card text-card-foreground",
        className
      )}
      data-slot="research-report"
    >
      <header
        className="flex min-w-0 flex-wrap items-center justify-between gap-x-4 gap-y-2 px-4 pt-4 pb-0 sm:px-5"
        data-slot="research-report-header"
      >
        <div
          className="flex min-w-0 flex-wrap items-center gap-1.5 text-xs leading-4 text-muted-foreground tabular-nums"
          data-slot="research-report-meta"
        >
          <StatusSquare size="sm" state={root.state} />
          <span
            className={cn(
              root.state === "blocked" && "text-warning",
              root.state === "failed" && "text-destructive",
              root.state === "succeeded" && "text-success"
            )}
          >
            {STATE_WORD[root.state] ?? root.state}
          </span>
          {meta.map((part) => (
            <span className="inline-flex items-center gap-1.5" key={part}>
              <span aria-hidden>·</span>
              <span>{part}</span>
            </span>
          ))}
        </div>

        <div className="flex flex-none items-center gap-3" data-slot="research-report-actions">
          <button
            className="inline-flex cursor-pointer items-center gap-1 rounded-xs border-0 bg-transparent p-0 text-xs font-medium text-muted-foreground transition-colors duration-150 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none"
            onClick={copy}
            type="button"
          >
            {copied ? <Icon.success aria-hidden className="size-3" /> : null}
            {copied ? "Copied" : "Copy"}
          </button>
          {root.traceId ? (
            <Link
              className="inline-flex items-center gap-1 text-xs font-medium text-muted-foreground transition-colors duration-150 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none"
              params={{ traceId: root.traceId }}
              search={tabSearch(root.project, "/observability")}
              to="/observability/$traceId"
            >
              Trace
              <Icon.externalLink aria-hidden className="size-3" />
            </Link>
          ) : null}
        </div>
      </header>

      <div className="px-4 pt-3 pb-5 sm:px-5" data-slot="research-report-title-band">
        <h2 className="m-0 text-base leading-6 font-medium tracking-[-0.01em] text-balance text-foreground">
          <RefText projectId={root.project} refs={refs} text={title} />
        </h2>
      </div>

      {markdown ? (
        <div className="px-4 pb-5 sm:px-5" data-slot="research-report-sections">
          <Markdown resolveCitation={resolveCitation} text={markdown} />
        </div>
      ) : null}
    </article>
  );
}
