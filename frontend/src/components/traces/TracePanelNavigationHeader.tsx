import { useMemo } from "react";

import { getRouteApi, Link } from "@tanstack/react-router";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { count, formatCost, formatDuration, formatNumber } from "@/lib/formatters";
import { useTraceData } from "./contexts/TraceDataContext";
import { traceWindow } from "./lib/tree-building";

const traceRouteApi = getRouteApi("/_auth/observability/$traceId");

export function TracePanelNavigationHeader() {
  const { spans, traceStatus, usage } = useTraceData();
  const navigate = traceRouteApi.useNavigate();
  const { traceId } = traceRouteApi.useParams();
  const { detailExpanded, session, view, reportingReturn } = traceRouteApi.useSearch();
  const { elapsed } = useMemo(() => traceWindow(spans), [spans]);
  const modelCalls = spans.filter((span) => span.spanType === "llm_call").length;
  const toolCalls = spans.filter((span) => span.spanType === "tool_call").length;
  const backToRun = view === "sessions" && !!session;
  const closeLabel = reportingReturn
    ? "Back to reporting"
    : backToRun
      ? "Back to run"
      : "Close trace";
  const backLink = reportingReturn ? (
    <Link
      aria-label="Back to reporting"
      resetScroll={false}
      search={reportingReturn}
      to="/telemetry/reporting"
    >
      <Icon.back />
    </Link>
  ) : (
    <Link
      aria-label={closeLabel}
      resetScroll={false}
      search={(prev) => ({ ...prev, detailExpanded: false })}
      to=".."
    >
      {backToRun ? <Icon.back /> : <Icon.close />}
    </Link>
  );
  return (
    <header className="flex shrink-0 items-center gap-2 border-b border-border/70 bg-card px-3 py-2">
      <Tooltip>
        <TooltipTrigger asChild>
          <Button asChild size="icon-sm" variant="ghost">
            {backLink}
          </Button>
        </TooltipTrigger>
        <TooltipContent>{closeLabel}</TooltipContent>
      </Tooltip>
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-4 gap-y-2">
        <div className="flex min-w-0 items-center gap-2">
          <span className="flex size-6 shrink-0 items-center justify-center rounded-sm bg-info/15 text-info">
            <Icon.listBox aria-hidden className="size-4" />
          </span>
          <span
            className="max-w-32 truncate font-mono text-xs text-muted-foreground"
            title={traceId}
          >
            {traceId}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-1.5 tabular-nums">
          {elapsed > 0 && (
            <Badge aria-label="Trace duration" className="gap-1.5" size="chip" variant="secondary">
              <Icon.history aria-hidden className="size-3.5 text-muted-foreground" />
              {formatDuration(elapsed / 1_000_000)}
            </Badge>
          )}
          {usage?.totalTokens != null && (
            <Badge size="chip" variant="secondary">
              {formatNumber(usage.totalTokens)} tokens
            </Badge>
          )}
          {modelCalls > 0 && (
            <Badge className="gap-1.5" size="chip" variant="secondary">
              <Icon.model aria-hidden className="size-3.5 text-cat-1" />
              {count(modelCalls, "model call")}
            </Badge>
          )}
          {toolCalls > 0 && (
            <Badge className="gap-1.5" size="chip" variant="secondary">
              <Icon.tool aria-hidden className="size-3.5 text-cat-2" />
              {count(toolCalls, "tool call")}
            </Badge>
          )}
          {usage?.totalCost != null && (
            <Badge aria-label="Total cost" className="gap-1.5" size="chip" variant="secondary">
              <Icon.cost aria-hidden className="size-3.5 text-muted-foreground" />
              {formatCost(usage.totalCost)}
            </Badge>
          )}
          {traceStatus === "live" && (
            <Badge size="chip" variant="info">
              Live
            </Badge>
          )}
          {traceStatus === "interrupted" && (
            <Badge size="chip" variant="warning">
              Interrupted
            </Badge>
          )}
        </div>
      </div>
      <div className="flex shrink-0 items-center gap-1">
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              aria-label={detailExpanded ? "Exit full screen" : "Full screen"}
              onClick={() =>
                navigate({ search: (prev) => ({ ...prev, detailExpanded: !prev.detailExpanded }) })
              }
              size="icon-sm"
              variant="ghost"
            >
              <Icon.aspectRatio />
            </Button>
          </TooltipTrigger>
          <TooltipContent>{detailExpanded ? "Exit full screen" : "Full screen"}</TooltipContent>
        </Tooltip>
      </div>
    </header>
  );
}
