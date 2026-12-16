// Adapted from https://www.aisdkagents.com/ai-components/run-log.
import { type CSSProperties, useEffect, useId, useMemo, useRef, useState } from "react";

import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import type { ColumnDef } from "@tanstack/react-table";

import { ModelProviderChip } from "@/components/model-provider-chip";
import { InspectorSection } from "@/components/traces/inspector-section";
import { TracePayload } from "@/components/traces/SpanDetailView";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { DataTable } from "@/components/ui/data-table";
import { Icon } from "@/components/ui/icons";
import { ResizeHandle } from "@/components/ui/resize-handle";
import { Skeleton } from "@/components/ui/skeleton";
import { useTraceDetail } from "@/hooks/use-traces";
import { errorMessage } from "@/lib/otel-rpc/error";
import { formatCost, formatDuration, formatTokens, structJson } from "@/lib/otel-rpc/format";
import type { SignalEvent, SignalEvidence } from "@/lib/otel-rpc/gen/v1/signals_pb";
import { useConsoleProjectId } from "@/lib/otel-rpc/project";
import { signalEventsQuery, signalInsightsQuery } from "@/lib/otel-rpc/queries";
import type { ReportingSearch } from "@/lib/schemas";
import { cn } from "@/lib/utils";

function listTime(ms: bigint) {
  const value = Number(ms);
  if (!Number.isFinite(value) || value <= 0) return "—";
  return new Intl.DateTimeFormat(undefined, {
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    month: "short",
  }).format(value);
}

function valueText(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "number")
    return Number.isInteger(value) ? value.toLocaleString() : String(value);
  if (typeof value === "string" || typeof value === "boolean") return String(value);
  if (typeof value === "object" && !Array.isArray(value)) {
    return Object.entries(value)
      .map(([key, item]) => `${key}: ${valueText(item)}`)
      .join(" · ");
  }
  return JSON.stringify(value);
}

function fieldLabel(value: string) {
  return value.replaceAll("_", " ").replace(/^./, (first) => first.toUpperCase());
}

export function SignalEventsPanel({
  selection,
  onSelectionChange,
  service,
  selectedType,
  sinceMs,
}: {
  selection: ReportingSearch;
  onSelectionChange: (patch: Partial<ReportingSearch>) => void;
  service: string;
  selectedType: string | null;
  sinceMs: bigint;
}) {
  const panelId = useId();
  const container = useRef<HTMLDivElement>(null);
  const panel = useRef<HTMLElement>(null);
  const [panelWidth, setPanelWidth] = useState(432);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(10);
  const [maximumWidth, setMaximumWidth] = useState(800);
  useEffect(() => {
    const element = container.current;
    if (!element) return;
    const measure = () => {
      if (element.clientWidth) setMaximumWidth(Math.max(320, element.clientWidth - 304));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const width = Math.min(panelWidth, maximumWidth);
  const selectedId = selection.event;
  const setSelectedId = (event: string) => onSelectionChange({ call: undefined, event });
  const tableContainer = useRef<HTMLDivElement>(null);
  const insights = useQuery(signalInsightsQuery(selection.signalDays ?? 30, service || undefined));
  const query = useInfiniteQuery(
    signalEventsQuery({
      serviceName: service || undefined,
      signalType: selectedType || undefined,
      sinceMs,
      untilMs: selection.signalEnd
        ? BigInt(Date.parse(`${selection.signalEnd}T00:00:00Z`) + 86400000)
        : undefined,
    })
  );
  const titleByType = useMemo(
    () =>
      new Map(
        (insights.data?.insights ?? []).map((insight) => [insight.signalType, insight.title])
      ),
    [insights.data]
  );
  const loadedEvents = useMemo(
    () => query.data?.pages.flatMap((page) => page.events) ?? [],
    [query.data]
  );
  const sortKey = selection.eventSort ?? "occurred";
  const direction = selection.eventDirection ?? "desc";
  const events = useMemo(
    () =>
      [...loadedEvents].sort((a, b) => {
        const severity: Record<string, number> = { high: 2, low: 0, medium: 1 };
        const comparison =
          sortKey === "occurred"
            ? Number(a.occurredAtMs - b.occurredAtMs)
            : sortKey === "severity"
              ? (severity[a.severity] ?? -1) - (severity[b.severity] ?? -1)
              : sortKey === "signal"
                ? (titleByType.get(a.signalType) ?? a.signalType).localeCompare(
                    titleByType.get(b.signalType) ?? b.signalType
                  )
                : a.message.localeCompare(b.message);
        return direction === "asc" ? comparison : -comparison;
      }),
    [loadedEvents, sortKey, direction, titleByType]
  );
  const pageEvents = events.slice((page - 1) * pageSize, page * pageSize);
  const requestedEvent = events.find((event) => event.id === selectedId);
  const selectedEvent = pageEvents.find((event) => event.id === selectedId) ?? pageEvents[0];
  useEffect(() => {
    if (selectedId && requestedEvent)
      setPage(Math.floor(events.indexOf(requestedEvent) / pageSize) + 1);
  }, [selectedId, requestedEvent, events, pageSize]);
  useEffect(() => {
    if (
      selectedId &&
      !requestedEvent &&
      query.hasNextPage &&
      !query.isFetchingNextPage &&
      !query.isError
    )
      void query.fetchNextPage();
  }, [
    selectedId,
    requestedEvent,
    query.hasNextPage,
    query.isFetchingNextPage,
    query.isError,
    query.fetchNextPage,
  ]);
  const selectedIndex = pageEvents.findIndex((event) => event.id === selectedEvent?.id);
  useEffect(() => {
    if (selectedId && selectedEvent)
      tableContainer.current
        ?.querySelector('[aria-current="true"]')
        ?.scrollIntoView({ block: "nearest" });
  }, [selectedId, selectedEvent]);
  function step(offset: number) {
    const next = pageEvents[selectedIndex + offset];
    if (next) {
      setSelectedId(next.id);
    }
  }
  const showService = !service && new Set(events.map((event) => event.serviceName)).size > 1;
  const totalCount = selection.signalEnd
    ? events.length + (query.hasNextPage ? pageSize : 0)
    : Number(query.data?.pages[0]?.totalCount ?? events.length);
  async function changePage(nextPage: number) {
    if (nextPage < 1) return;
    let loaded = events.length;
    let more = query.hasNextPage;
    while (loaded < (nextPage - 1) * pageSize + 1 && more) {
      const result = await query.fetchNextPage();
      loaded = result.data?.pages.flatMap((part) => part.events).length ?? loaded;
      more = Boolean(result.hasNextPage);
    }
    if (loaded < (nextPage - 1) * pageSize + 1) return;
    setPage(nextPage);
    onSelectionChange({ call: undefined, event: undefined });
  }

  const columns = useMemo<ColumnDef<SignalEvent, unknown>[]>(
    () => [
      {
        accessorKey: "message",
        cell: ({ row }) => (
          <div>
            <span>{row.original.message}</span>
            {showService && (
              <div className="text-xs text-muted-foreground">
                {row.original.serviceName || "Unknown service"}
              </div>
            )}
          </div>
        ),
        header: "Event",
        id: "event",
        meta: { orderingField: "event" },
        size: 360,
      },
      {
        accessorFn: (event) => titleByType.get(event.signalType) ?? event.signalType,
        header: "Signal",
        id: "signal",
        meta: { orderingField: "signal" },
        size: 180,
      },
      {
        cell: ({ row }) => (
          <Badge
            size="chip"
            variant={
              row.original.severity === "high"
                ? "error"
                : row.original.severity === "medium"
                  ? "warning"
                  : "neutral"
            }
          >
            {fieldLabel(row.original.severity)}
          </Badge>
        ),
        header: "Severity",
        id: "severity",
        meta: { orderingField: "severity" },
        size: 90,
      },
      {
        cell: ({ row }) => (
          <span className="tabular-nums text-muted-foreground">
            {listTime(row.original.occurredAtMs)}
          </span>
        ),
        header: "Occurred",
        id: "occurred",
        meta: { orderingField: "occurred" },
        size: 140,
      },
    ],
    [showService, titleByType]
  );

  return (
    <Card
      aria-label="Signal events"
      className="@container/run-log flex min-w-0 flex-col gap-2 overflow-hidden p-3"
      ref={container}
      role="region"
    >
      {query.isPending ? (
        <div className="grid gap-2 p-4">
          {Array.from({ length: 5 }, (_, index) => (
            <Skeleton className="h-14" key={index} />
          ))}
        </div>
      ) : query.isError ? (
        <div className="flex items-center gap-3 p-4 text-sm" role="alert">
          <span className="text-destructive">{errorMessage(query.error)}</span>
          <Button onClick={() => void query.refetch()} size="xs" variant="secondary">
            Retry
          </Button>
        </div>
      ) : (
        <div className={cn("flex min-w-0", selectedEvent && "h-[34rem]")}>
          <div
            className={cn(
              "@container/event-list -ml-3 min-w-0 flex-1 flex-col gap-2",
              selectedEvent ? "hidden @2xl/run-log:flex" : "flex"
            )}
          >
            <div
              className={cn("min-h-0 flex flex-col", selectedEvent ? "flex-1" : "h-[26rem]")}
              ref={tableContainer}
            >
              <DataTable
                columns={columns}
                data={{ count: totalCount, results: pageEvents }}
                embedded
                getRowId={(event) => event.id}
                isLoading={query.isFetchingNextPage}
                isRowActive={(event) => event.id === selectedEvent?.id}
                onOrderingChange={(ordering) => {
                  const key = ordering?.replace(/^-/, "") as ReportingSearch["eventSort"];
                  onSelectionChange({
                    event: selection.event ?? selectedEvent?.id,
                    eventDirection: ordering
                      ? ordering.startsWith("-")
                        ? "desc"
                        : "asc"
                      : undefined,
                    eventSort: key,
                  });
                }}
                onPageChange={(next) => void changePage(next)}
                onPageSizeChange={(size) => {
                  setPageSize(size);
                  setPage(1);
                  onSelectionChange({ call: undefined, event: undefined });
                }}
                onRowClick={(event) => setSelectedId(event.id)}
                ordering={`${direction === "desc" ? "-" : ""}${sortKey}`}
                page={page}
                pageSize={pageSize}
              />
            </div>
          </div>
          {selectedEvent && (
            <>
              <div className="ml-0 mr-2 -my-3 hidden @2xl/run-log:flex">
                <ResizeHandle
                  controls={panelId}
                  getDragSize={() => panel.current?.clientWidth ?? width}
                  label="Event details width"
                  max={maximumWidth}
                  min={320}
                  onReset={() => setPanelWidth(432)}
                  onResize={setPanelWidth}
                  reverse
                  value={width}
                />
              </div>
              <aside
                className="flex w-full min-w-0 animate-in flex-col gap-2 fade-in-0 duration-200 motion-reduce:animate-none @2xl/run-log:w-[var(--event-panel-width)] @2xl/run-log:flex-none"
                id={panelId}
                ref={panel}
                style={{ "--event-panel-width": `${width}px` } as CSSProperties}
              >
                <div className="flex min-h-6 shrink-0 items-center gap-0.5">
                  <span className="min-w-0 flex-1 pl-0.5 text-xs text-muted-foreground tabular-nums">
                    {(page - 1) * pageSize + selectedIndex + 1} of {totalCount}
                  </span>
                  <Button
                    aria-label="Previous event"
                    disabled={selectedIndex <= 0}
                    onClick={() => step(-1)}
                    size="icon-xs"
                    variant="ghost"
                  >
                    <Icon.chevronUp />
                  </Button>
                  <Button
                    aria-label="Next event"
                    disabled={selectedIndex >= pageEvents.length - 1}
                    onClick={() => step(1)}
                    size="icon-xs"
                    variant="ghost"
                  >
                    <Icon.chevronDown />
                  </Button>
                </div>
                <div
                  className="-mr-1.5 min-h-0 flex-1 overflow-x-hidden overflow-y-auto pr-1.5"
                  key={selectedEvent.id}
                >
                  <EventDetails
                    event={selectedEvent}
                    onSelectionChange={onSelectionChange}
                    selection={{ ...selection, event: selectedEvent.id }}
                    title={titleByType.get(selectedEvent.signalType) ?? selectedEvent.signalType}
                  />
                </div>
              </aside>
            </>
          )}
        </div>
      )}
    </Card>
  );
}

function signalHeadline(event: SignalEvent) {
  const fields: Record<string, [string, string, (value: number) => string]> = {
    errors: ["error_span_count", "failed spans", valueText],
    excessive_llm_calls: ["llm_call_count", "model calls", valueText],
    high_cost: ["total_cost_usd", "measured cost", formatCost],
    high_tokens: [
      "total_tokens",
      "tokens used",
      (value) => formatTokens(BigInt(Math.round(value))),
    ],
    low_score: ["lowest_score", "lowest score", (value) => value.toFixed(2)],
    slow_trace: ["duration_ms", "wall-clock duration", evidenceDuration],
    tool_errors: ["tool_error_count", "failed tool calls", valueText],
    tool_loop: ["max_tool_calls", "calls to the same tool", valueText],
  };
  const field = fields[event.signalType];
  if (!field) return null;
  const value = structJson(event.details?.measurements)[field[0]];
  return typeof value === "number" && Number.isFinite(value)
    ? { label: field[1], value: field[2](value) }
    : null;
}

function EventDetails({
  event,
  title,
  selection,
  onSelectionChange,
}: {
  event: SignalEvent;
  title: string;
  selection: ReportingSearch;
  onSelectionChange: (patch: Partial<ReportingSearch>) => void;
}) {
  const projectId = useConsoleProjectId();
  const details = event.details;
  const evidence = details?.evidence ?? [];
  const selectedCall =
    evidence.find((item) => `${item.traceId}:${item.spanId}` === selection.call) ??
    evidence.find((item) => item.status === "error") ??
    evidence.reduce<SignalEvidence | undefined>(
      (best, item) => (!best || item.durationMs > best.durationMs ? item : best),
      undefined
    );
  const traceId = selectedCall?.traceId || event.traceId || details?.traceIds[0];
  const headline = signalHeadline(event);
  const errorEvent = event.signalType === "errors" || event.signalType === "tool_errors";
  const failedCall = details?.evidence.find((item) => item.status === "error");
  return (
    <div aria-label="Event details" className="min-w-0" role="region">
      <div className="flex min-w-0 flex-col gap-3">
        <div className="flex min-w-0 flex-col gap-2">
          <div className="flex h-6 min-w-0 items-center gap-2">
            <span className="flex size-6 shrink-0 items-center justify-center rounded-md bg-info/10">
              <Icon.chart className="size-3.5 text-info" />
            </span>
            <h3 className="min-w-0 flex-1 truncate text-[13px] font-medium leading-tight tracking-[-0.01em]">
              {title}
            </h3>
            {traceId && (
              <Button asChild className="shrink-0" size="xs" variant="secondary">
                <Link
                  params={{ traceId }}
                  search={{
                    projectId,
                    reportingReturn: {
                      ...selection,
                      call: selectedCall
                        ? `${selectedCall.traceId}:${selectedCall.spanId}`
                        : undefined,
                      projectId,
                    },
                    spanId: selectedCall?.spanId,
                  }}
                  to="/observability/$traceId"
                >
                  View trace
                  <Icon.forward className="size-3" />
                </Link>
              </Button>
            )}
          </div>
          {headline && (
            <div className="flex flex-wrap items-baseline gap-x-1.5 gap-y-1 pt-1">
              <span className="text-2xl font-medium leading-none tabular-nums">
                {headline.value}
              </span>
              <span className="text-[13px] leading-none text-muted-foreground">
                {headline.label}
              </span>
            </div>
          )}
          <p className="text-[13px] leading-[18px] text-muted-foreground">
            {errorEvent && failedCall ? (
              <>
                <span className="font-medium text-foreground">
                  {failedCall.tool || failedCall.name}
                </span>{" "}
                failed after {evidenceDuration(failedCall.durationMs)}.
              </>
            ) : (
              event.message
            )}
          </p>
        </div>
        {details && details.evidence.length > 0 && (
          <EvidenceInspector
            errorEvent={errorEvent}
            evidence={details.evidence}
            onSelectCall={(call) =>
              onSelectionChange({ call: `${call.traceId}:${call.spanId}`, event: event.id })
            }
            primaryTraceId={traceId}
            selectedCall={selectedCall}
            truncated={details.evidenceTruncated}
          />
        )}
      </div>
    </div>
  );
}

// Trace viewer selection/detail geometry; receipt meters compare durations without inventing a shared clock.
function evidenceDuration(ms: number) {
  return Number.isFinite(ms) && ms >= 0 ? formatDuration(BigInt(Math.round(ms * 1e6))) : "—";
}

function EvidenceInspector({
  selectedCall,
  onSelectCall,
  evidence,
  truncated,
  errorEvent,
  primaryTraceId,
}: {
  selectedCall: SignalEvidence | undefined;
  onSelectCall: (call: SignalEvidence) => void;
  evidence: SignalEvidence[];
  truncated: boolean;
  errorEvent: boolean;
  primaryTraceId?: string;
}) {
  const setPicked = (index: number) => onSelectCall(evidence[index]!);
  const [expanded, setExpanded] = useState(false);
  const [body, setBody] = useState("error");
  const refs = useRef<Map<number, HTMLButtonElement>>(new Map());
  const selectedIndex = Math.max(0, evidence.indexOf(selectedCall!));
  const selected = evidence[selectedIndex]!;
  const largest = Math.max(0, ...evidence.map((item) => item.durationMs));
  const visible = expanded
    ? evidence.map((_, index) => index)
    : [0, 1, selectedIndex > 2 ? selectedIndex : 2]
        .filter((index) => index < evidence.length)
        .sort((a, b) => a - b);
  return (
    <InspectorSection
      badge={
        <span className="text-muted-foreground tabular-nums">
          {evidence.length}
          {truncated ? "+" : ""}
        </span>
      }
      label="Related calls"
    >
      <div className="flex min-w-0 flex-col gap-3">
        {evidence.length > 1 && (
          <>
            <div className="flex justify-between text-xs text-muted-foreground">
              <span>Call</span>
              <span>Duration</span>
            </div>
            <ul className="m-0 flex list-none flex-col gap-px p-0">
              {visible.map((index) => {
                const item = evidence[index]!;
                return (
                  <li key={`${item.traceId}:${item.spanId}`}>
                    <button
                      aria-label={`Inspect ${item.reason || item.name}`}
                      aria-pressed={index === selectedIndex}
                      className={cn(
                        "flex h-7 w-full min-w-0 items-center gap-2 rounded-md border-0 px-1.5 text-left text-[13px] leading-4 transition-colors duration-150 ease-out focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring motion-reduce:transition-none",
                        index === selectedIndex ? "bg-wash-raised" : "hover:bg-wash-subtle"
                      )}
                      onClick={() => setPicked(index)}
                      onKeyDown={(event) => {
                        const position = visible.indexOf(index);
                        const next =
                          event.key === "Home"
                            ? visible[0]
                            : event.key === "End"
                              ? visible.at(-1)
                              : event.key === "ArrowDown"
                                ? visible[position + 1]
                                : event.key === "ArrowUp"
                                  ? visible[position - 1]
                                  : undefined;
                        if (next === undefined) return;
                        event.preventDefault();
                        setPicked(next);
                        refs.current.get(next)?.focus();
                      }}
                      ref={(element) => {
                        if (element) refs.current.set(index, element);
                        else refs.current.delete(index);
                      }}
                      type="button"
                    >
                      {(!item.model || item.tool) && (
                        <Icon.tool
                          className={cn(
                            "size-3.5 shrink-0",
                            item.status === "error" ? "text-destructive" : "text-muted-foreground"
                          )}
                        />
                      )}
                      <span className="min-w-0 w-28 shrink-0 truncate">
                        {item.tool ||
                          (item.model ? (
                            <ModelProviderChip compact model={item.model} />
                          ) : (
                            item.name
                          ))}
                      </span>
                      <span
                        aria-hidden="true"
                        className="h-2 min-w-0 flex-1 overflow-hidden rounded-xs bg-wash-subtle"
                      >
                        <span
                          className={cn(
                            "block h-full rounded-xs",
                            item.status === "error"
                              ? "bg-destructive"
                              : item.model && !item.tool
                                ? "bg-info"
                                : "bg-success"
                          )}
                          style={{
                            width: `${largest > 0 ? Math.max(2, (item.durationMs / largest) * 100) : 0}%`,
                          }}
                        />
                      </span>
                      <span
                        className={cn(
                          "w-11 shrink-0 text-right tabular-nums",
                          item.status === "error" && "text-destructive"
                        )}
                      >
                        {evidenceDuration(item.durationMs)}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </>
        )}
        {evidence.length > 3 && (
          <Button
            className="w-fit"
            onClick={() => {
              setExpanded(!expanded);
              if (expanded && selectedIndex > 2) setPicked(0);
            }}
            size="xs"
            variant="ghost"
          >
            {expanded ? "Show fewer" : `Show ${evidence.length - 3} more evidence`}
          </Button>
        )}
        <EvidenceDetail
          body={body}
          errorEvent={errorEvent}
          evidence={selected}
          key={`${selected.traceId}:${selected.spanId}`}
          onBodyChange={setBody}
          primaryTraceId={primaryTraceId}
        />
      </div>
    </InspectorSection>
  );
}

function EvidenceDetail({
  body,
  onBodyChange,
  evidence,
  errorEvent,
  primaryTraceId,
}: {
  body: string;
  onBodyChange: (body: string) => void;
  evidence: SignalEvidence;
  errorEvent: boolean;
  primaryTraceId?: string;
}) {
  const projectId = useConsoleProjectId();
  const failed = evidence.status === "error" || errorEvent;
  const trace = useTraceDetail(evidence.traceId || undefined, projectId);
  const span = trace.data?.transformedSpans.find((span) => span.spanId === evidence.spanId);
  const captured = span?.errorDetails;
  const input = span?.inputs ?? evidence.input;
  const output = span?.outputs ?? evidence.output;
  const fallbackError = {
    context: {},
    records: evidence.statusMessage
      ? [{ message: evidence.statusMessage, source: "Signal evidence", stacktrace: "", type: "" }]
      : [],
    summary:
      evidence.statusMessage ||
      (trace.isFetching ? "Loading captured error details…" : "No error message captured"),
  };
  const error = captured ?? fallbackError;
  const errorMessages = [
    ...new Set(
      error.records
        .map((record) =>
          record.type && !record.message.startsWith(record.type)
            ? `${record.type}: ${record.message}`
            : record.message
        )
        .filter(Boolean)
    ),
  ];
  const errorBody = errorMessages.join("\n\n") || error.summary;
  const errorContext = [
    ...Object.entries(error.context).map(([key, value]) => `${key}: ${value}`),
    ...new Set(error.records.map((record) => record.stacktrace).filter(Boolean)),
  ].join("\n\n");
  const sections = [
    ...(input !== undefined ? [{ id: "input", label: "Input", value: input }] : []),
    ...(output !== undefined ? [{ id: "output", label: "Output", value: output }] : []),
    ...(failed
      ? [
          {
            id: "error",
            label: "Error",
            value: [errorBody, errorContext].filter(Boolean).join("\n\n"),
          },
        ]
      : []),
  ];
  const open = sections.find((section) => section.id === body) ?? sections.at(-1);
  const facts = [
    { label: "Duration", value: evidenceDuration(evidence.durationMs) },
    ...(evidence.tokens !== undefined
      ? [{ label: "Tokens", value: formatTokens(evidence.tokens) }]
      : []),
    ...(evidence.cost !== undefined ? [{ label: "Cost", value: formatCost(evidence.cost) }] : []),
    ...(evidence.model && evidence.tool
      ? [{ label: "Model", value: <ModelProviderChip compact model={evidence.model} /> }]
      : []),
  ];
  return (
    <div
      aria-label="Call details"
      className="flex min-w-0 animate-in flex-col gap-2.5 rounded-md bg-wash-subtle px-3 pt-2 pb-2.5 fade-in-0 duration-150 motion-reduce:animate-none"
      role="region"
    >
      <div className="flex min-h-5.5 min-w-0 items-center gap-1.5">
        {evidence.model && !evidence.tool ? (
          <ModelProviderChip compact model={evidence.model} />
        ) : (
          <>
            <Icon.tool className="size-3.5 shrink-0 text-muted-foreground" />
            <span className="min-w-0 truncate text-[13px] font-medium leading-tight tracking-[-0.01em]">
              {evidence.tool || evidence.name}
            </span>
          </>
        )}
        {failed && <span className="ml-auto text-xs text-destructive">Failed</span>}
      </div>
      <dl className="m-0 flex flex-wrap gap-x-5 gap-y-2">
        {facts.map((fact) => (
          <div className="flex min-w-0 flex-col gap-1" key={fact.label}>
            <dt className="text-[11px] leading-none text-muted-foreground">{fact.label}</dt>
            <dd className="break-words text-[13px] leading-none tabular-nums">{fact.value}</dd>
          </div>
        ))}
      </dl>
      {trace.isError && (
        <div className="flex items-center gap-2 text-xs" role="alert">
          <span className="text-muted-foreground">Could not load full call details.</span>
          <Button onClick={() => void trace.refetch()} size="xs" variant="secondary">
            Retry
          </Button>
        </div>
      )}
      {evidence.reason && !failed && (
        <p className="text-xs leading-5 text-muted-foreground">{evidence.reason}</p>
      )}
      {open ? (
        <div className="flex min-w-0 flex-col gap-1.5 border-t border-border/70 pt-2">
          <div className="flex min-h-6 items-center justify-between gap-2">
            <div
              aria-label="Call payload"
              className="inline-flex items-center gap-0.5 rounded-full bg-wash-raised p-0.5"
              role="group"
            >
              {sections.map((section) => (
                <button
                  aria-pressed={open.id === section.id}
                  className={cn(
                    "h-5 cursor-pointer rounded-full border-0 px-2 text-xs font-medium leading-none transition-colors duration-150 motion-reduce:transition-none focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                    open.id === section.id
                      ? "bg-card text-foreground"
                      : "text-muted-foreground hover:text-foreground"
                  )}
                  key={section.id}
                  onClick={() => {
                    onBodyChange(section.id);
                  }}
                  type="button"
                >
                  {section.label}
                </button>
              ))}
            </div>
          </div>
          <TracePayload
            collapsible
            inline
            key={`${evidence.spanId}:${open.id}`}
            title={open.label}
            value={open.value}
          />
        </div>
      ) : null}
      {evidence.traceId && evidence.traceId !== primaryTraceId && (
        <Link
          className="inline-flex w-fit items-center gap-1 text-xs text-muted-foreground hover:text-foreground hover:underline"
          params={{ traceId: evidence.traceId }}
          search={{ projectId }}
          to="/observability/$traceId"
        >
          View trace
          <Icon.forward className="size-3" />
        </Link>
      )}
    </div>
  );
}
