import { useState } from "react";

import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, Link, stripSearchParams } from "@tanstack/react-router";

import { CustomSignalDialog } from "@/components/otel/custom-signal-dialog";
import { SignalChecksSheet } from "@/components/otel/signal-checks-sheet";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { lazyChart } from "@/components/ui/lazy-chart";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { signalClient } from "@/lib/otel-rpc/connect";
import { errorMessage } from "@/lib/otel-rpc/error";
import { formatCost, formatTimeMs, formatTokens, structJson } from "@/lib/otel-rpc/format";
import type {
  SignalCatalogItem,
  SignalEvent,
  SignalEvidence,
  SignalInsight,
} from "@/lib/otel-rpc/gen/v1/signals_pb";
import { parseSignalsSearch, type SignalsSearch } from "@/lib/otel-rpc/page-search";
import { useConsoleProjectId } from "@/lib/otel-rpc/project";
import {
  servicesQuery,
  signalCatalogQuery,
  signalEventsQuery,
  signalInsightsQuery,
} from "@/lib/otel-rpc/queries";

export const Route = createFileRoute("/_auth/telemetry/signals")({
  component: SignalsPage,
  search: {
    middlewares: [stripSearchParams({ days: 30, unseen: false })],
  },
  validateSearch: parseSignalsSearch,
});

const SignalMixChart = lazyChart(
  () =>
    import("@/components/otel/signal-mix-chart").then((module) => ({
      default: module.SignalMixChart,
    })),
  { minHeight: 176 }
);

const WINDOW_OPTIONS = [
  { label: "7 days", value: "7" },
  { label: "14 days", value: "14" },
  { label: "30 days", value: "30" },
  { label: "90 days", value: "90" },
] as const;

function SignalsPage() {
  const search = Route.useSearch();
  const navigate = Route.useNavigate();
  const queryClient = useQueryClient();
  const service = search.service ?? "";
  const signalType = search.signal ?? "";
  const unseenOnly = search.unseen === true;
  const days = search.days ?? 30;
  const selectedId = search.event ?? null;
  const [runFeedback, setRunFeedback] = useState<string | null>(null);
  const [builderOpen, setBuilderOpen] = useState(false);
  const [editingItem, setEditingItem] = useState<SignalCatalogItem | null>(null);

  function update(patch: Partial<SignalsSearch>) {
    void navigate({
      replace: true,
      resetScroll: false,
      search: (prev) => ({ ...prev, ...patch }),
    });
  }

  const services = useQuery(servicesQuery());
  const catalog = useQuery(signalCatalogQuery(service || undefined));
  const insights = useQuery(signalInsightsQuery(days, service || undefined));
  const eventsQuery = useInfiniteQuery(
    signalEventsQuery({
      serviceName: service || undefined,
      signalType: signalType || undefined,
      unseenOnly,
    })
  );

  const events = eventsQuery.data?.pages.flatMap((page) => page.events) ?? [];
  const totalCount = eventsQuery.data?.pages[0]?.totalCount;
  const unseenCount = eventsQuery.data?.pages[0]?.unseenCount ?? 0n;
  const selectedEvent = events.find((e) => e.id === selectedId) ?? events[0];
  const catalogItems = catalog.data?.items ?? [];
  const catalogByType = new Map(catalogItems.map((item) => [item.signalType, item]));

  async function invalidateSignals() {
    await queryClient.invalidateQueries({ queryKey: ["signals"] });
  }

  const runMutation = useMutation({
    mutationFn: () => signalClient.runSignals({}),
    onSuccess: async (res) => {
      const created = Number(res.createdCount);
      setRunFeedback(created > 0 ? `+${created} new` : "Up to date");
      await invalidateSignals();
      window.setTimeout(() => setRunFeedback(null), 3000);
    },
  });

  const markSeenMutation = useMutation({
    mutationFn: (params: { ids?: string[]; markAll?: boolean }) =>
      signalClient.markSignalsSeen({
        ids: params.ids ?? [],
        markAll: params.markAll ?? false,
        serviceName: params.markAll ? service : "",
        signalType: params.markAll ? signalType : "",
      }),
    onSuccess: invalidateSignals,
  });

  function openCreateDialog() {
    setEditingItem(null);
    setBuilderOpen(true);
  }

  function openEditDialog(item: SignalCatalogItem) {
    setEditingItem(item);
    setBuilderOpen(true);
  }

  const insightList = insights.data?.insights ?? [];

  return (
    <main className="flex h-[calc(100svh-3.5rem)] flex-col bg-background">
      <section className="grid gap-3 border-b border-border/70 bg-card px-4 py-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <div className="flex items-center gap-2">
              <Icon.circle className="size-4 text-muted-foreground" />
              <h1 className="title-card text-foreground">Signals</h1>
            </div>
            {insights.data ? (
              <div className="flex items-center gap-2 text-xs text-muted-foreground">
                <span>{Number(insights.data.totalEvents).toLocaleString()} events</span>
                <span>·</span>
                <span
                  className={insights.data.totalUnseen > 0n ? "font-medium text-foreground" : ""}
                >
                  {Number(insights.data.totalUnseen).toLocaleString()} unseen
                </span>
              </div>
            ) : null}
          </div>

          <div className="flex items-center gap-3">
            <Select
              onValueChange={(value) =>
                update({
                  days: value === "30" ? undefined : (Number(value) as SignalsSearch["days"]),
                })
              }
              value={String(days)}
            >
              <SelectTrigger className="w-28 text-xs" size="sm">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {WINDOW_OPTIONS.map((opt) => (
                  <SelectItem key={opt.value} value={opt.value}>
                    {opt.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        </div>

        {insights.isPending ? (
          <div className="grid gap-3">
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
              {Array.from({ length: 4 }, (_, idx) => (
                <Skeleton className="h-20 w-full" key={idx} />
              ))}
            </div>
            <Skeleton className="h-44 w-full" />
          </div>
        ) : insights.isError ? (
          <p className="text-xs text-destructive">{errorMessage(insights.error)}</p>
        ) : insightList.length > 0 ? (
          <>
            <div className="flex gap-2 overflow-x-auto pb-0.5">
              {insightList.map((insight) => (
                <InsightCard
                  active={signalType === insight.signalType}
                  insight={insight}
                  key={insight.signalType}
                  onSelect={() => {
                    update({
                      event: undefined,
                      signal: signalType === insight.signalType ? undefined : insight.signalType,
                    });
                  }}
                />
              ))}
            </div>
            <SignalMixChart
              insights={insightList}
              onSelect={(next) => {
                update({
                  event: undefined,
                  signal: signalType === next ? undefined : next,
                });
              }}
              selectedType={signalType}
            />
          </>
        ) : (
          <p className="text-xs text-muted-foreground">
            No signals triggered in the last {days} days. Run a check after ingesting traces.
          </p>
        )}
      </section>

      {/* Filter Bar */}
      <div className="flex flex-wrap items-center gap-2 border-b border-border/70 bg-card px-4 py-2.5">
        <Select
          onValueChange={(value) => {
            update({ event: undefined, service: value === "__all__" ? undefined : value });
          }}
          value={service || "__all__"}
        >
          <SelectTrigger className="w-44">
            <SelectValue placeholder="All services" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="__all__">All services</SelectItem>
            {(services.data?.serviceNames ?? []).map((name) => (
              <SelectItem key={name} value={name}>
                {name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>

        <Select
          onValueChange={(value) => {
            update({ event: undefined, signal: value === "__all__" ? undefined : value });
          }}
          value={signalType || "__all__"}
        >
          <SelectTrigger className="w-44">
            <SelectValue placeholder="All signals" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="__all__">All signals</SelectItem>
            {catalogItems.map((item) => (
              <SelectItem key={item.signalType} value={item.signalType}>
                {item.title}
                {item.isCustom ? " (Custom)" : ""}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>

        <Button
          onClick={() => {
            update({ event: undefined, unseen: unseenOnly ? undefined : true });
          }}
          type="button"
          variant={unseenOnly ? "default" : "secondary"}
        >
          Unseen only
          {unseenCount > 0n ? (
            <span className="font-mono text-xs">{Number(unseenCount).toLocaleString()}</span>
          ) : null}
        </Button>

        <div className="ml-auto flex items-center gap-2">
          {runFeedback ? (
            <span className="text-xs text-muted-foreground">{runFeedback}</span>
          ) : null}
          <Button
            disabled={markSeenMutation.isPending || unseenCount === 0n}
            onClick={() => markSeenMutation.mutate({ markAll: true })}
            type="button"
            variant="secondary"
          >
            <Icon.circle />
            Mark all seen
          </Button>
          <Button
            disabled={runMutation.isPending}
            onClick={() => runMutation.mutate()}
            type="button"
            variant="secondary"
          >
            <Icon.circle />
            {runMutation.isPending ? "Checking…" : "Run check"}
          </Button>

          <SignalChecksSheet
            catalogItems={catalogItems}
            onCreateCustom={openCreateDialog}
            onEditCustom={openEditDialog}
            service={service}
          />

          <Button onClick={openCreateDialog} type="button">
            <Icon.add />
            New signal
          </Button>
        </div>
      </div>

      {/* Master-Detail Split */}
      {eventsQuery.isPending ? (
        <div className="grid gap-2 p-4">
          {Array.from({ length: 8 }, (_, idx) => (
            <Skeleton className="h-14 w-full" key={idx} />
          ))}
        </div>
      ) : eventsQuery.isError ? (
        <p className="p-6 text-sm text-destructive">{errorMessage(eventsQuery.error)}</p>
      ) : events.length === 0 ? (
        <div className="flex flex-1 flex-col items-center justify-center gap-3 p-8 text-center">
          <p className="text-sm text-muted-foreground">No signal events match these filters.</p>
          <Button onClick={() => runMutation.mutate()} type="button" variant="secondary">
            <Icon.circle />
            Run check now
          </Button>
        </div>
      ) : (
        <div className="grid min-h-0 flex-1 grid-cols-1 md:grid-cols-[24rem_minmax(0,1fr)]">
          {/* Left: Signal Events List */}
          <aside className="flex max-h-[38vh] min-h-0 flex-col border-b border-border/70 bg-card md:max-h-none md:border-r md:border-b-0">
            <ul className="min-h-0 flex-1 overflow-y-auto">
              {events.map((event) => {
                const active = selectedEvent?.id === event.id;
                const unseen = event.seenAtMs === undefined;
                const traceCount = Math.max(1, event.details?.traceIds.length ?? 0);
                const item = catalogByType.get(event.signalType);
                const title = item?.title ?? event.signalType;
                return (
                  <li key={event.id}>
                    <button
                      aria-current={active ? "true" : undefined}
                      className={`grid w-full gap-1.5 border-b border-border/70 border-l-2 px-3 py-2.5 text-left transition-colors duration-150 ${
                        active
                          ? "border-l-foreground bg-wash-raised"
                          : "border-l-transparent hover:bg-wash-subtle"
                      }`}
                      onClick={() => update({ event: event.id })}
                      type="button"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex min-w-0 items-center gap-1.5">
                          <span
                            className={`size-2 shrink-0 rounded-xs ${
                              unseen ? "bg-info" : "border border-border bg-transparent"
                            }`}
                            title={unseen ? "Unseen" : "Seen"}
                          />
                          <span className="truncate text-xs font-semibold text-foreground">
                            {title}
                          </span>
                          {item?.isCustom ? <Badge variant="info">Custom</Badge> : null}
                          <SeverityBadge severity={event.severity} />
                        </div>
                        <span className="shrink-0 font-mono text-xs text-muted-foreground">
                          {formatTimeMs(event.occurredAtMs)}
                        </span>
                      </div>
                      <p className="line-clamp-2 text-xs text-foreground/90">{event.message}</p>
                      <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
                        <span className="truncate">{event.serviceName || "unknown"}</span>
                        <span className="shrink-0 font-mono">
                          {traceCount} {traceCount === 1 ? "trace" : "traces"}
                        </span>
                      </div>
                    </button>
                  </li>
                );
              })}
            </ul>
            <div className="flex items-center justify-between gap-2 border-t border-border/70 bg-card px-4 py-2 text-xs text-muted-foreground">
              <span>
                {events.length.toLocaleString()}
                {totalCount !== undefined ? ` of ${Number(totalCount).toLocaleString()}` : ""}
              </span>
              {eventsQuery.hasNextPage ? (
                <Button
                  disabled={eventsQuery.isFetchingNextPage}
                  onClick={() => void eventsQuery.fetchNextPage()}
                  size="xs"
                  type="button"
                  variant="secondary"
                >
                  {eventsQuery.isFetchingNextPage ? "Loading…" : "Load more"}
                </Button>
              ) : null}
            </div>
          </aside>

          {/* Right: Signal Detail Panel */}
          {selectedEvent ? (
            <SignalDetailPanel
              catalogItem={catalogByType.get(selectedEvent.signalType)}
              event={selectedEvent}
              markingSeen={markSeenMutation.isPending}
              onEditCustom={openEditDialog}
              onMarkSeen={() => markSeenMutation.mutate({ ids: [selectedEvent.id] })}
            />
          ) : null}
        </div>
      )}

      <CustomSignalDialog
        editingItem={editingItem}
        onOpenChange={setBuilderOpen}
        open={builderOpen}
        services={services.data?.serviceNames ?? []}
      />
    </main>
  );
}

function InsightCard({
  insight,
  active,
  onSelect,
}: {
  insight: SignalInsight;
  active: boolean;
  onSelect: () => void;
}) {
  return (
    <button
      className={`grid min-w-52 shrink-0 gap-1.5 rounded-md border px-3 py-2 text-left transition-colors duration-150 ${
        active
          ? "border-foreground bg-wash-raised"
          : "border-border bg-background hover:border-muted-foreground/60 hover:bg-wash-subtle"
      }`}
      onClick={onSelect}
      type="button"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-1.5">
          <span className="truncate text-xs font-semibold text-foreground">{insight.title}</span>
          {insight.isCustom ? <Badge variant="info">Custom</Badge> : null}
        </div>
        <StatusPill status={insight.status} />
      </div>
      <div className="flex items-baseline justify-between gap-2">
        <div className="flex items-baseline gap-1.5">
          <span className="font-mono text-lg leading-none font-semibold text-foreground">
            {Number(insight.totalCount).toLocaleString()}
          </span>
          {insight.unseenCount > 0n ? (
            <span className="text-xs text-muted-foreground">
              ({Number(insight.unseenCount)} new)
            </span>
          ) : null}
        </div>
        <SeverityBadge severity={insight.severity} />
      </div>
      <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
        <span>
          {Number(insight.affectedTraces).toLocaleString()}{" "}
          {insight.affectedTraces === 1n ? "trace" : "traces"}
        </span>
        <span className="truncate font-mono">{insight.signalType}</span>
      </div>
    </button>
  );
}

function SignalDetailPanel({
  event,
  catalogItem,
  markingSeen,
  onMarkSeen,
  onEditCustom,
}: {
  event: SignalEvent;
  catalogItem?: SignalCatalogItem;
  markingSeen: boolean;
  onMarkSeen: () => void;
  onEditCustom: (item: SignalCatalogItem) => void;
}) {
  const projectId = useConsoleProjectId();
  const details = event.details;
  const measurements = Object.entries(structJson(details?.measurements));
  const parameters = Object.entries(structJson(details?.parameters));
  const unseen = event.seenAtMs === undefined;

  return (
    <div className="min-h-0 overflow-y-auto p-5">
      <div className="mx-auto grid max-w-4xl gap-5">
        {/* Header */}
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border/70 pb-4">
          <div className="grid gap-1.5">
            <div className="flex flex-wrap items-center gap-2">
              <SeverityBadge severity={event.severity} />
              {catalogItem?.isCustom ? <Badge variant="info">Custom</Badge> : null}
              <span className="font-mono text-xs text-muted-foreground">{event.signalType}</span>
              {unseen ? (
                <Badge variant="info">Unseen</Badge>
              ) : (
                <Badge variant="neutral">Seen</Badge>
              )}
            </div>
            <h2 className="title-card text-foreground">{event.message}</h2>
            <p className="text-xs text-muted-foreground">
              {event.serviceName || "unknown service"} · {formatTimeMs(event.occurredAtMs)}
              {details ? ` · ${details.spans} span${details.spans === 1 ? "" : "s"}` : ""}
              {event.conversationId ? ` · conversation ${event.conversationId}` : ""}
            </p>
          </div>
          <div className="flex items-center gap-2">
            {catalogItem?.isCustom ? (
              <Button
                onClick={() => onEditCustom(catalogItem)}
                size="sm"
                type="button"
                variant="secondary"
              >
                <Icon.edit />
                Edit rule
              </Button>
            ) : null}
            {unseen ? (
              <Button
                disabled={markingSeen}
                onClick={onMarkSeen}
                size="sm"
                type="button"
                variant="secondary"
              >
                <Icon.success />
                Mark seen
              </Button>
            ) : null}
            {event.traceId ? (
              <Button asChild size="sm" variant="default">
                <Link
                  params={{ traceId: event.traceId }}
                  search={{ projectId }}
                  to="/observability/$traceId"
                >
                  View trace
                  <Icon.circle />
                </Link>
              </Button>
            ) : null}
          </div>
        </div>

        {/* Why & Remedy */}
        {details?.why ? (
          <section className="grid gap-1.5 rounded-md border border-border bg-card p-3.5">
            <h3 className="pixel-label text-xs text-muted-foreground">Why it fired</h3>
            <p className="text-sm leading-relaxed text-foreground">{details.why}</p>
            {catalogItem?.remedy ? (
              <p className="mt-1 text-xs text-muted-foreground">
                <span className="font-medium text-foreground">Remedy:</span> {catalogItem.remedy}
              </p>
            ) : null}
          </section>
        ) : null}

        {/* Measurements & Thresholds */}
        {measurements.length > 0 || parameters.length > 0 ? (
          <section className="grid gap-2">
            <h3 className="pixel-label text-xs text-muted-foreground">Measurements & thresholds</h3>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
              {measurements.map(([key, value]) => (
                <div className="rounded-md border border-border bg-card px-3 py-2" key={`m-${key}`}>
                  <div className="truncate font-mono text-xs text-muted-foreground">{key}</div>
                  <div className="mt-0.5 truncate font-mono text-sm font-semibold text-foreground">
                    {formatMetricJson(value)}
                  </div>
                </div>
              ))}
              {parameters.map(([key, value]) => (
                <div
                  className="rounded-md border border-dashed border-border bg-background px-3 py-2"
                  key={`p-${key}`}
                >
                  <div className="truncate font-mono text-xs text-muted-foreground">
                    threshold · {key}
                  </div>
                  <div className="mt-0.5 truncate font-mono text-sm text-foreground">
                    {formatMetricJson(value)}
                  </div>
                </div>
              ))}
            </div>
          </section>
        ) : null}

        {/* Evidence Cards */}
        {details && details.evidence.length > 0 ? (
          <section className="grid gap-2.5">
            <div className="flex items-center justify-between gap-2">
              <h3 className="pixel-label text-xs text-muted-foreground">
                Evidence ({details.evidence.length}
                {details.evidenceTruncated ? "+" : ""})
              </h3>
              {details.evidenceTruncated ? (
                <span className="text-xs text-muted-foreground">
                  Showing first 10 matching spans
                </span>
              ) : null}
            </div>
            <div className="grid gap-2.5">
              {details.evidence.map((ev) => (
                <EvidenceCard evidence={ev} key={`${ev.traceId}-${ev.spanId}`} />
              ))}
            </div>
          </section>
        ) : null}

        {/* Recommended Actions */}
        {details && details.recommendedActions.length > 0 ? (
          <section className="grid gap-2">
            <h3 className="pixel-label text-xs text-muted-foreground">Recommended actions</h3>
            <ul className="grid gap-1.5">
              {details.recommendedActions.map((action, idx) => (
                <li
                  className="flex items-center justify-between gap-2 rounded-md border border-border bg-card px-3 py-2 text-xs text-foreground"
                  key={`${action.kind}-${idx}`}
                >
                  <span>{action.label}</span>
                  <span className="font-mono text-xs text-muted-foreground">{action.kind}</span>
                </li>
              ))}
            </ul>
          </section>
        ) : null}
      </div>
    </div>
  );
}

function EvidenceCard({ evidence }: { evidence: SignalEvidence }) {
  const projectId = useConsoleProjectId();
  const statusVariant =
    evidence.status === "error" ? "error" : evidence.status === "ok" ? "success" : "neutral";
  const statusLabel =
    evidence.status === "error" ? "Error" : evidence.status === "ok" ? "OK" : evidence.status;

  return (
    <div className="grid gap-2 rounded-md border border-border bg-card p-3.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-mono text-xs font-semibold text-foreground">{evidence.name}</span>
          <Badge variant={statusVariant}>{statusLabel}</Badge>
          {evidence.spanType ? <Badge variant="neutral">{evidence.spanType}</Badge> : null}
          {evidence.model ? (
            <span className="font-mono text-xs text-muted-foreground">{evidence.model}</span>
          ) : null}
          {evidence.tool ? (
            <span className="font-mono text-xs text-muted-foreground">tool:{evidence.tool}</span>
          ) : null}
        </div>
        <Button asChild size="xs" variant="secondary">
          <Link
            params={{ traceId: evidence.traceId }}
            search={{ projectId }}
            to="/observability/$traceId"
          >
            Open trace
            <Icon.circle />
          </Link>
        </Button>
      </div>

      <div className="flex flex-wrap items-center gap-3 font-mono text-xs text-muted-foreground">
        <span>{evidence.durationMs.toFixed(1)} ms</span>
        {evidence.tokens !== undefined ? <span>{formatTokens(evidence.tokens)} tok</span> : null}
        {evidence.cost !== undefined ? <span>{formatCost(evidence.cost)}</span> : null}
        <span className="truncate">span {evidence.spanId.slice(0, 12)}</span>
      </div>

      {evidence.reason ? (
        <p className="rounded-sm border border-border/70 bg-wash-subtle px-2.5 py-1.5 text-xs text-foreground">
          {evidence.reason}
        </p>
      ) : null}

      {evidence.statusMessage && evidence.statusMessage !== evidence.reason ? (
        <p className="font-mono text-xs text-destructive">{evidence.statusMessage}</p>
      ) : null}

      {evidence.input ? (
        <div className="grid gap-1">
          <span className="pixel-label text-xs text-muted-foreground">Input</span>
          <pre className="max-h-32 overflow-auto rounded-sm border border-border/70 bg-code-surface p-2.5 font-mono text-xs break-words whitespace-pre-wrap text-code-fg">
            {evidence.input}
          </pre>
        </div>
      ) : null}

      {evidence.output ? (
        <div className="grid gap-1">
          <span className="pixel-label text-xs text-muted-foreground">Output</span>
          <pre className="max-h-32 overflow-auto rounded-sm border border-border/70 bg-code-surface p-2.5 font-mono text-xs break-words whitespace-pre-wrap text-code-fg">
            {evidence.output}
          </pre>
        </div>
      ) : null}
    </div>
  );
}

function SeverityBadge({ severity }: { severity: string }) {
  if (severity === "high") {
    return <Badge variant="error">High</Badge>;
  }
  if (severity === "medium") {
    return <Badge variant="warning">Medium</Badge>;
  }
  return <Badge variant="neutral">Low</Badge>;
}

function StatusPill({ status }: { status: string }) {
  if (status === "new") return <Badge variant="info">New</Badge>;
  if (status === "rising") return <Badge variant="error">Rising</Badge>;
  if (status === "falling") return <Badge variant="success">Falling</Badge>;
  const label = status ? status.charAt(0).toUpperCase() + status.slice(1) : "Ongoing";
  return <Badge variant="neutral">{label}</Badge>;
}

function formatMetricJson(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "number") {
    return Number.isInteger(value) ? value.toLocaleString() : Number(value.toFixed(4)).toString();
  }
  if (typeof value === "string" || typeof value === "boolean") return String(value);
  return JSON.stringify(value);
}
