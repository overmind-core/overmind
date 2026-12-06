import { useMemo, useState } from "react";

import type { JsonObject, JsonValue } from "@bufbuild/protobuf";
import { useQuery } from "@tanstack/react-query";

import { GenAiBody } from "@/components/otel/genai-body";
import { AttributeSections } from "@/components/otel/span-attributes";
import { SpanNavigator } from "@/components/otel/span-navigator";
import { orderedSpans, spanTypeLabel } from "@/components/otel/span-waterfall";
import { SplitPane } from "@/components/otel/split-pane";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { errorMessage } from "@/lib/otel-rpc/error";
import {
  formatCost,
  formatDuration,
  formatJsonText,
  formatMetricValue,
  formatTime,
  formatTokens,
  listJson,
  severityVariant,
  valueJson,
} from "@/lib/otel-rpc/format";
import type { LogRecord, MetricPoint, Span, SpanEvent } from "@/lib/otel-rpc/gen/v1/trace_pb";
import {
  attributeNumber,
  type Expectation,
  genAiSections,
  parseExpectations,
} from "@/lib/otel-rpc/genai";
import {
  traceEventsQuery,
  traceLogsQuery,
  traceMetricsQuery,
  traceQuery,
} from "@/lib/otel-rpc/queries";
import { type SpanNote, spanNotes } from "@/lib/otel-rpc/span-notes";

type SignalScope = "span" | "trace";
type ScopeChoice = { spanId: string; scope: SignalScope } | null;

const EMPTY_SPANS: Span[] = [];
const EMPTY_EVENTS: SpanEvent[] = [];

export function TracePanel({
  initialSpanId,
  traceId,
}: {
  initialSpanId?: string;
  traceId: string;
}) {
  const trace = useQuery(traceQuery(traceId));
  const traceEvents = useQuery(traceEventsQuery(traceId));
  const traceLogs = useQuery(traceLogsQuery(traceId));
  const traceMetrics = useQuery(traceMetricsQuery(traceId));

  const spans = trace.data?.spans ?? EMPTY_SPANS;
  const apiEvents = traceEvents.data?.events ?? EMPTY_EVENTS;
  const ordered = useMemo(() => orderedSpans(spans), [spans]);
  const slowestId = useMemo(() => slowestSpan(spans)?.spanId, [spans]);
  const spanNameById = useMemo(
    () => new Map(spans.map((span) => [span.spanId, span.name])),
    [spans]
  );
  const allEvents = useMemo(() => mergeTraceEvents(apiEvents, spans), [apiEvents, spans]);
  const eventsBySpanId = useMemo(() => {
    const map = new Map<string, TraceEventItem[]>();
    for (const event of allEvents) {
      const list = map.get(event.spanId);
      if (list) list.push(event);
      else map.set(event.spanId, [event]);
    }
    return map;
  }, [allEvents]);
  const allLogs = traceLogs.data?.logs ?? [];
  const allMetrics = traceMetrics.data?.points ?? [];

  const [pickedId, setPickedId] = useState<string>();
  const [activeTab, setActiveTab] = useState("io");
  const selected =
    spans.find((span) => span.spanId === pickedId) ??
    spans.find((span) => span.spanId === initialSpanId) ??
    spans.find((span) => span.spanId === slowestId) ??
    ordered[0];

  if (trace.isPending) {
    return (
      <div className="grid gap-2 p-4">
        <Skeleton className="h-12 w-full" />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }
  if (trace.isError)
    return <p className="p-6 text-sm text-destructive">{errorMessage(trace.error)}</p>;
  if (!selected)
    return <p className="p-6 text-sm text-muted-foreground">This trace has no spans.</p>;

  const tokens = spanTokens(selected);
  const cost = spanCost(selected);
  const model = spanModel(selected);
  const root = trace.data?.root;
  const sections = genAiSections(selected.attributes);
  const expectations = parseExpectations(selected.attributes);
  const notes = spanNotes(selected.attributes, selected.events);

  const summary = [
    root ? formatDuration(root.durationNs) : undefined,
    `${trace.data?.spanCount ?? spans.length} spans`,
    trace.data?.usage?.totalTokens !== undefined
      ? `${formatTokens(trace.data.usage.totalTokens)} tokens`
      : undefined,
    trace.data?.usage?.totalCost !== undefined ? formatCost(trace.data.usage.totalCost) : undefined,
  ].filter((part): part is string => Boolean(part));

  return (
    <div className="flex h-full min-h-0 flex-col bg-background">
      <div className="flex shrink-0 items-center gap-3 border-b border-border px-4 py-2">
        <h1 className="min-w-0 truncate text-sm font-medium text-foreground">
          {root?.name ?? "Trace"}
        </h1>
        <p className="truncate font-mono text-xs text-muted-foreground">{summary.join("  ·  ")}</p>
      </div>
      <SplitPane
        className="min-h-0 flex-1"
        defaultWidth={380}
        end={
          <div className="flex min-h-0 min-w-0 flex-1 flex-col">
            <div className="border-b border-border px-4 py-3">
              <h2 className="truncate text-sm font-medium text-foreground">
                {selected.name}{" "}
                <span className="font-normal text-muted-foreground">{spanTypeLabel(selected)}</span>
              </h2>
              <p className="mt-1 truncate font-mono text-xs text-muted-foreground">
                {[
                  formatDuration(selected.durationNs),
                  `own ${formatDuration(ownTime(selected, spans))}`,
                  tokens === undefined
                    ? undefined
                    : `${formatTokens(BigInt(Math.round(tokens)))} tok`,
                  cost === undefined ? undefined : formatCost(cost),
                  model,
                ]
                  .filter((part): part is string => Boolean(part))
                  .join("  ·  ")}
              </p>
            </div>
            <Tabs className="min-h-0 flex-1" onValueChange={setActiveTab} value={activeTab}>
              <TabsList className="mx-4 mt-4 max-w-[calc(100%-2rem)] justify-start overflow-x-auto">
                <TabsTrigger value="io">Input / Output</TabsTrigger>
                <TabsTrigger value="attributes">Attributes</TabsTrigger>
                <TabsTrigger value="events">
                  Events{allEvents.length > 0 ? ` (${allEvents.length})` : ""}
                </TabsTrigger>
                <TabsTrigger value="logs">
                  Logs{allLogs.length > 0 ? ` (${allLogs.length})` : ""}
                </TabsTrigger>
                <TabsTrigger value="metrics">
                  Metrics{allMetrics.length > 0 ? ` (${allMetrics.length})` : ""}
                </TabsTrigger>
                <TabsTrigger value="expectations">
                  Expectations{expectations.length > 0 ? ` (${expectations.length})` : ""}
                </TabsTrigger>
                <TabsTrigger value="scores">
                  Scores{notes.scores.length > 0 ? ` (${notes.scores.length})` : ""}
                </TabsTrigger>
                <TabsTrigger value="feedback">
                  Feedback{notes.feedback.length > 0 ? ` (${notes.feedback.length})` : ""}
                </TabsTrigger>
              </TabsList>
              <TabsContent
                className="min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-auto px-4 py-4"
                value="io"
              >
                {sections.length > 0 ? (
                  <GenAiBody sections={sections} />
                ) : (
                  <Empty>No input or output on this span.</Empty>
                )}
              </TabsContent>
              <TabsContent
                className="min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-auto px-4 py-4"
                value="attributes"
              >
                <AttributeSections
                  attributes={selected.attributes}
                  omit={notes.omit}
                  resource={selected.resourceAttributes}
                />
              </TabsContent>
              <TabsContent
                className="min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-auto px-4 py-4"
                value="events"
              >
                <EventsTab
                  error={
                    traceEvents.isError && allEvents.length === 0 ? traceEvents.error : undefined
                  }
                  events={allEvents}
                  isPending={traceEvents.isPending && allEvents.length === 0}
                  selectedSpanId={selected.spanId}
                  spanNameById={spanNameById}
                />
              </TabsContent>
              <TabsContent
                className="min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-auto px-4 py-4"
                value="logs"
              >
                <LogsTab
                  error={traceLogs.isError ? traceLogs.error : undefined}
                  isPending={traceLogs.isPending}
                  logs={allLogs}
                  selectedSpanId={selected.spanId}
                  spanNameById={spanNameById}
                />
              </TabsContent>
              <TabsContent
                className="min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-auto px-4 py-4"
                value="metrics"
              >
                <MetricsTab
                  error={traceMetrics.isError ? traceMetrics.error : undefined}
                  isPending={traceMetrics.isPending}
                  points={allMetrics}
                  selectedSpanId={selected.spanId}
                  spanNameById={spanNameById}
                />
              </TabsContent>
              <TabsContent
                className="min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-auto px-4 py-4"
                value="expectations"
              >
                <ExpectationsList expectations={expectations} />
              </TabsContent>
              <TabsContent
                className="min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-auto px-4 py-4"
                value="scores"
              >
                <Notes empty="No eval scores on this span." notes={notes.scores} />
              </TabsContent>
              <TabsContent
                className="min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-auto px-4 py-4"
                value="feedback"
              >
                <Notes empty="No feedback on this span." notes={notes.feedback} />
              </TabsContent>
            </Tabs>
          </div>
        }
        minWidth={260}
        start={
          <SpanNavigator
            markersBySpanId={eventsBySpanId}
            onMarkerSelect={(spanId) => {
              setPickedId(spanId);
              setActiveTab("events");
            }}
            onSelect={setPickedId}
            selectedId={selected.spanId}
            spans={spans}
          />
        }
      />
    </div>
  );
}

function Empty({ children }: { children: string }) {
  return <p className="text-sm text-muted-foreground">{children}</p>;
}

function resolveScope(
  choice: ScopeChoice,
  selectedSpanId: string,
  spanCount: number,
  traceCount: number
): SignalScope {
  if (choice?.spanId === selectedSpanId) return choice.scope;
  return spanCount > 0 ? "span" : traceCount > 0 ? "trace" : "span";
}

function ScopeToggle({
  scope,
  spanCount,
  traceCount,
  onChange,
}: {
  scope: SignalScope;
  spanCount: number;
  traceCount: number;
  onChange: (scope: SignalScope) => void;
}) {
  return (
    <div className="inline-flex w-fit items-center rounded-md border border-border bg-muted p-0.5 text-xs">
      <button
        aria-pressed={scope === "span"}
        className={`pixel-label rounded-sm px-2.5 py-1 transition-colors duration-150 ${
          scope === "span"
            ? "bg-primary text-primary-foreground"
            : "text-muted-foreground hover:text-foreground"
        }`}
        onClick={() => onChange("span")}
        type="button"
      >
        Selected span ({spanCount})
      </button>
      <button
        aria-pressed={scope === "trace"}
        className={`pixel-label rounded-sm px-2.5 py-1 transition-colors duration-150 ${
          scope === "trace"
            ? "bg-primary text-primary-foreground"
            : "text-muted-foreground hover:text-foreground"
        }`}
        onClick={() => onChange("trace")}
        type="button"
      >
        Entire trace ({traceCount})
      </button>
    </div>
  );
}

function SpanScopeBadge({
  spanId,
  spanName,
  spanNameById,
}: {
  spanId: string | undefined;
  spanName?: string;
  spanNameById: Map<string, string>;
}) {
  if (!spanId) {
    return <Badge variant="neutral">Trace-level</Badge>;
  }
  const label = spanName || spanNameById.get(spanId) || spanId.slice(0, 8);
  return (
    <Badge className="max-w-44 truncate font-mono" title={spanId} variant="neutral">
      {label}
    </Badge>
  );
}

function Notes({ notes, empty }: { notes: SpanNote[]; empty: string }) {
  if (notes.length === 0) return <Empty>{empty}</Empty>;
  return (
    <dl className="divide-y divide-border/70 rounded-md border border-border bg-card">
      {notes.map((note) => (
        <div
          className="grid gap-1 px-3 py-3 sm:grid-cols-[minmax(9rem,14rem)_minmax(0,1fr)] sm:gap-3"
          key={note.key}
        >
          <dt className="truncate font-mono text-xs text-muted-foreground">{note.key}</dt>
          <dd className="min-w-0 font-mono text-xs break-words whitespace-pre-wrap text-foreground">
            {formatNote(note.value)}
          </dd>
        </div>
      ))}
    </dl>
  );
}

type TraceEventItem = {
  spanId: string;
  spanName: string;
  name: string;
  timeNs?: bigint;
  attributes?: JsonObject;
};

function EventsTab({
  events,
  selectedSpanId,
  spanNameById,
  isPending,
  error,
}: {
  events: TraceEventItem[];
  selectedSpanId: string;
  spanNameById: Map<string, string>;
  isPending: boolean;
  error: unknown;
}) {
  const [choice, setChoice] = useState<ScopeChoice>(null);
  if (isPending) return <TabSkeleton />;
  if (error) return <p className="text-sm text-destructive">{errorMessage(error)}</p>;

  const spanItems = events.filter((event) => event.spanId === selectedSpanId);
  const scope = resolveScope(choice, selectedSpanId, spanItems.length, events.length);
  const visible = scope === "span" ? spanItems : events;

  return (
    <div className="grid gap-3">
      <ScopeToggle
        onChange={(next) => setChoice({ scope: next, spanId: selectedSpanId })}
        scope={scope}
        spanCount={spanItems.length}
        traceCount={events.length}
      />
      {visible.length === 0 ? (
        <Empty>{scope === "span" ? "No events on this span." : "No events on this trace."}</Empty>
      ) : (
        <div className="grid gap-3">
          {visible.map((event, index) => (
            <div
              className="grid gap-2 rounded-md border border-border bg-card p-3"
              key={`${event.spanId}-${event.name}-${event.timeNs ?? 0n}-${index}`}
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <span className="font-mono text-xs font-medium text-foreground">
                    {event.name}
                  </span>
                  {scope === "trace" ? (
                    <SpanScopeBadge
                      spanId={event.spanId}
                      spanName={event.spanName}
                      spanNameById={spanNameById}
                    />
                  ) : null}
                </div>
                {event.timeNs ? (
                  <span className="shrink-0 font-mono text-xs text-muted-foreground">
                    {formatTime(event.timeNs)}
                  </span>
                ) : null}
              </div>
              {event.attributes && Object.keys(event.attributes).length > 0 ? (
                <AttributeSections attributes={event.attributes} resource={undefined} />
              ) : null}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function LogsTab({
  logs,
  selectedSpanId,
  spanNameById,
  isPending,
  error,
}: {
  logs: LogRecord[];
  selectedSpanId: string;
  spanNameById: Map<string, string>;
  isPending: boolean;
  error: unknown;
}) {
  const [choice, setChoice] = useState<ScopeChoice>(null);
  if (isPending) return <TabSkeleton />;
  if (error) return <p className="text-sm text-destructive">{errorMessage(error)}</p>;

  const spanItems = logs.filter((log) => log.spanId === selectedSpanId);
  const scope = resolveScope(choice, selectedSpanId, spanItems.length, logs.length);
  const visible = scope === "span" ? spanItems : logs;

  return (
    <div className="grid gap-3">
      <ScopeToggle
        onChange={(next) => setChoice({ scope: next, spanId: selectedSpanId })}
        scope={scope}
        spanCount={spanItems.length}
        traceCount={logs.length}
      />
      {visible.length === 0 ? (
        <Empty>{scope === "span" ? "No logs on this span." : "No logs on this trace."}</Empty>
      ) : (
        <div className="grid gap-3">
          {visible.map((log, index) => {
            const body = formatJsonText(valueJson(log.body));
            return (
              <div
                className="grid gap-2 rounded-md border border-border bg-card p-3"
                key={`${log.timeNs}-${log.spanId ?? ""}-${index}`}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <Badge variant={severityVariant(log.severityNumber)}>
                      {log.severityText || "Log"}
                    </Badge>
                    {scope === "trace" ? (
                      <SpanScopeBadge spanId={log.spanId} spanNameById={spanNameById} />
                    ) : null}
                  </div>
                  <span className="shrink-0 font-mono text-xs text-muted-foreground">
                    {formatTime(log.timeNs)}
                  </span>
                </div>
                <pre className="overflow-auto rounded-sm border border-border/70 bg-code-surface px-2.5 py-2 font-mono text-xs break-words whitespace-pre-wrap text-code-fg">
                  {body || "(empty body)"}
                </pre>
                {log.attributes && Object.keys(log.attributes).length > 0 ? (
                  <AttributeSections attributes={log.attributes} resource={undefined} />
                ) : null}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

function MetricsTab({
  points,
  selectedSpanId,
  spanNameById,
  isPending,
  error,
}: {
  points: MetricPoint[];
  selectedSpanId: string;
  spanNameById: Map<string, string>;
  isPending: boolean;
  error: unknown;
}) {
  const [choice, setChoice] = useState<ScopeChoice>(null);
  if (isPending) return <TabSkeleton />;
  if (error) return <p className="text-sm text-destructive">{errorMessage(error)}</p>;

  const spanItems = points.filter((point) => point.spanId === selectedSpanId);
  const scope = resolveScope(choice, selectedSpanId, spanItems.length, points.length);
  const visible = scope === "span" ? spanItems : points;

  return (
    <div className="grid gap-3">
      <ScopeToggle
        onChange={(next) => setChoice({ scope: next, spanId: selectedSpanId })}
        scope={scope}
        spanCount={spanItems.length}
        traceCount={points.length}
      />
      {visible.length === 0 ? (
        <Empty>{scope === "span" ? "No metrics on this span." : "No metrics on this trace."}</Empty>
      ) : (
        <div className="grid gap-3">
          {visible.map((point, index) => (
            <div
              className="grid gap-2 rounded-md border border-border bg-card p-3"
              key={`${point.metricName}-${point.timeNs}-${point.spanId ?? ""}-${index}`}
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <span className="font-mono text-xs font-medium text-foreground">
                    {point.metricName}
                  </span>
                  <Badge variant="neutral">{point.metricType}</Badge>
                  {point.unit ? <Badge variant="info">{point.unit}</Badge> : null}
                  {scope === "trace" ? (
                    <SpanScopeBadge spanId={point.spanId} spanNameById={spanNameById} />
                  ) : null}
                </div>
                <div className="flex shrink-0 items-baseline gap-3">
                  <span className="font-mono text-xs font-medium text-foreground">
                    {formatMetricValue(point)}
                  </span>
                  <span className="font-mono text-xs text-muted-foreground">
                    {formatTime(point.timeNs)}
                  </span>
                </div>
              </div>
              {point.description ? (
                <p className="text-xs text-muted-foreground">{point.description}</p>
              ) : null}
              {point.attributes && Object.keys(point.attributes).length > 0 ? (
                <AttributeSections attributes={point.attributes} resource={undefined} />
              ) : null}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function TabSkeleton() {
  return (
    <div className="grid gap-2">
      <Skeleton className="h-8 w-52" />
      <Skeleton className="h-20 w-full" />
      <Skeleton className="h-20 w-full" />
    </div>
  );
}

function ExpectationsList({ expectations }: { expectations: Expectation[] }) {
  if (expectations.length === 0) return <Empty>No expectations declared on this span.</Empty>;
  return (
    <div className="grid gap-2">
      {expectations.map((item, index) => (
        <div
          className="grid gap-2 rounded-md border border-border bg-card p-3"
          key={item.id ?? `${item.type}-${index}`}
        >
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="neutral">{item.type}</Badge>
            {item.scope ? (
              <span className="text-xs text-muted-foreground">scope: {item.scope}</span>
            ) : null}
            {item.gate ? <Badge variant="info">Gate</Badge> : null}
            {item.id ? (
              <span className="ml-auto font-mono text-xs text-muted-foreground">{item.id}</span>
            ) : null}
          </div>
          <pre className="overflow-auto rounded-sm border border-border/70 bg-code-surface p-2.5 font-mono text-xs break-words whitespace-pre-wrap text-code-fg">
            {formatNote(item.value)}
          </pre>
        </div>
      ))}
    </div>
  );
}

function formatNote(value: JsonValue): string {
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean")
    return String(value);
  if (value === null) return "null";
  return JSON.stringify(value, null, 2);
}

function mergeTraceEvents(apiEvents: SpanEvent[], spans: Span[]): TraceEventItem[] {
  const apiSpanIds = new Set(apiEvents.map((event) => event.spanId));
  const merged: TraceEventItem[] = apiEvents.map((event) => ({
    attributes: event.attributes,
    name: event.name,
    spanId: event.spanId,
    spanName: event.spanName,
    timeNs: event.timeNs > 0n ? event.timeNs : undefined,
  }));
  for (const span of spans) {
    if (apiSpanIds.has(span.spanId)) continue;
    for (const item of spanEvents(span)) {
      merged.push({
        spanId: span.spanId,
        spanName: span.name,
        ...item,
      });
    }
  }
  merged.sort((left, right) => {
    const a = left.timeNs ?? 0n;
    const b = right.timeNs ?? 0n;
    return a > b ? -1 : a < b ? 1 : 0;
  });
  return merged;
}

function spanEvents(span: Span): { name: string; timeNs?: bigint; attributes?: JsonObject }[] {
  return listJson(span.events).flatMap(
    (item): { name: string; timeNs?: bigint; attributes?: JsonObject }[] => {
      if (!item || typeof item !== "object" || Array.isArray(item)) return [];
      const record = item as Record<string, JsonValue>;
      const name = typeof record.name === "string" ? record.name : "event";
      const rawTime = record.time_unix_nano;
      let timeNs: bigint | undefined;
      if (typeof rawTime === "number" && Number.isFinite(rawTime) && rawTime > 0)
        timeNs = BigInt(Math.trunc(rawTime));
      else if (typeof rawTime === "string" && /^\d+$/.test(rawTime) && rawTime !== "0")
        timeNs = BigInt(rawTime);
      const attributes =
        record.attributes &&
        typeof record.attributes === "object" &&
        !Array.isArray(record.attributes)
          ? (record.attributes as JsonObject)
          : undefined;
      return [{ attributes, name, timeNs }];
    }
  );
}

function spanTokens(span: Span): number | undefined {
  return (
    attributeNumber(span.attributes, [
      "gen_ai.usage.total_tokens",
      "genai.total_tokens",
      "llm.usage.total_tokens",
    ]) ??
    sum(
      attributeNumber(span.attributes, ["gen_ai.usage.input_tokens", "genai.prompt_tokens"]),
      attributeNumber(span.attributes, ["gen_ai.usage.output_tokens", "genai.completion_tokens"])
    )
  );
}

function spanCost(span: Span): number | undefined {
  return attributeNumber(span.attributes, [
    "overmind.cost",
    "gen_ai.usage.cost",
    "genai.cost",
    "response_cost",
    "cost",
  ]);
}

function spanModel(span: Span): string | undefined {
  const value =
    span.attributes?.["gen_ai.response.model"] ??
    span.attributes?.["gen_ai.request.model"] ??
    span.attributes?.["genai.model"];
  return typeof value === "string" && value ? value : undefined;
}

function sum(left: number | undefined, right: number | undefined): number | undefined {
  if (left === undefined && right === undefined) return undefined;
  return (left ?? 0) + (right ?? 0);
}

function ownTime(span: Span, spans: Span[]): bigint {
  const children = spans.filter((item) => item.parentSpanId === span.spanId);
  const spent = children.reduce((total, child) => total + child.durationNs, 0n);
  const own = span.durationNs - spent;
  return own > 0n ? own : 0n;
}

function slowestSpan(spans: Span[]): Span | undefined {
  return spans.reduce<Span | undefined>((slowest, span) => {
    if (!slowest || span.durationNs > slowest.durationNs) return span;
    return slowest;
  }, undefined);
}
