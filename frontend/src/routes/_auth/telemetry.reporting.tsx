import { useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { OverviewTab } from "@/components/otel/metrics/overview-tab";
import { SignalBreakdown } from "@/components/otel/signal-breakdown";
import { SignalEventsPanel } from "@/components/otel/signal-events-panel";
import {
  DAY,
  SignalInvestigations,
  useInvestigations,
} from "@/components/otel/signal-investigations";
import { SignalsTimePicker } from "@/components/otel/signals-time-picker";
import { Button } from "@/components/ui/button";
import { ButtonGroup } from "@/components/ui/button-group";
import { Card } from "@/components/ui/card";
import { PageHeader } from "@/components/ui/page-header";
import { PageShell } from "@/components/ui/page-shell";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { errorMessage } from "@/lib/otel-rpc/error";
import type { MetricsSearch } from "@/lib/otel-rpc/page-search";
import { useConsoleProjectId } from "@/lib/otel-rpc/project";
import { servicesQuery, signalInsightsQuery } from "@/lib/otel-rpc/queries";
import { type ReportingSearch, reportingSearchSchema } from "@/lib/schemas";
import { cn } from "@/lib/utils";

export const Route = createFileRoute("/_auth/telemetry/reporting")({
  component: ReportingPage,
  validateSearch: reportingSearchSchema,
});

function ReportingPage() {
  const search = Route.useSearch();
  const navigate = Route.useNavigate();
  const service = search.service ?? "";
  const view = search.view ?? "signals";
  const reduceMotion = useReducedMotion();
  const services = useQuery(servicesQuery());
  const projectId = useConsoleProjectId();
  const scope = `${projectId}:${service}`;
  const [initialNow] = useState(Date.now);
  const sinceMs = BigInt(search.since ?? initialNow - 30 * 86_400_000);
  const selectedType = search.signal ?? null;
  const signalDays = search.signalDays ?? 30;
  function update(patch: Partial<ReportingSearch>) {
    void navigate({
      replace: true,
      resetScroll: false,
      search: (prev) => ({ ...prev, since: Number(sinceMs), ...patch }),
    });
  }
  function updateMetrics(patch: Partial<MetricsSearch>) {
    update({
      ...("model" in patch ? { model: patch.model } : {}),
      ...("service" in patch
        ? { call: undefined, event: undefined, service: patch.service, signal: undefined }
        : {}),
    });
  }
  return (
    <PageShell
      className="w-full max-w-none space-y-4 pb-0"
      header={
        <PageHeader
          actions={
            service || (services.data?.serviceNames.length ?? 0) > 1 ? (
              <Select
                onValueChange={(value) =>
                  updateMetrics({ service: value === "all" ? undefined : value })
                }
                value={service || "all"}
              >
                <SelectTrigger
                  aria-label="Service"
                  className="max-w-[min(45vw,15rem)] text-xs [&>[data-slot=select-value]]:truncate"
                  size="sm"
                >
                  <SelectValue placeholder="All services" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">All services</SelectItem>
                  {services.data?.serviceNames.map((name) => (
                    <SelectItem key={name} value={name}>
                      {name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            ) : undefined
          }
          className="flex-wrap gap-2"
          meta={
            <ButtonGroup aria-label="Reporting view">
              {(["signals", "metrics"] as const).map((option) => (
                <Button
                  aria-controls={view === option ? `reporting-${option}-panel` : undefined}
                  aria-pressed={view === option}
                  className={cn(
                    "text-xs motion-reduce:transition-none",
                    view === option
                      ? "bg-foreground text-background hover:bg-foreground/90"
                      : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
                  )}
                  key={option}
                  onClick={() => update({ view: option === "signals" ? undefined : option })}
                  size="sm"
                  type="button"
                  variant="ghost"
                >
                  {option === "signals" ? "Signals" : "Metrics"}
                </Button>
              ))}
            </ButtonGroup>
          }
          title="Reporting"
          variant="workspace"
        />
      }
    >
      <ReportingSignals
        days={signalDays}
        end={search.signalEnd}
        key={JSON.stringify([
          scope,
          signalDays,
          selectedType,
          search.signalStart,
          search.signalEnd,
        ])}
        onDaysChange={(days) =>
          update({
            call: undefined,
            event: undefined,
            signalDays: days,
            signalEnd: undefined,
            signalStart: undefined,
            since: Math.floor(Date.now() / 86_400_000) * 86_400_000 - (days - 1) * 86_400_000,
          })
        }
        onRangeChange={(start, end) =>
          update({
            call: undefined,
            event: undefined,
            signalEnd: end,
            signalStart: start,
            since: Date.parse(`${start}T00:00:00Z`),
          })
        }
        onSelect={(type) =>
          update({
            call: undefined,
            event: undefined,
            signal: selectedType === type ? undefined : type,
          })
        }
        selectedType={selectedType}
        service={service}
        start={search.signalStart}
      />
      <AnimatePresence initial={false} mode="wait">
        <motion.div
          animate={{ filter: "blur(0px)", opacity: 1 }}
          exit={{ filter: reduceMotion ? "blur(0px)" : "blur(4px)", opacity: 0 }}
          id={`reporting-${view}-panel`}
          initial={{ filter: reduceMotion ? "blur(0px)" : "blur(4px)", opacity: 0 }}
          key={view}
          transition={{ duration: reduceMotion ? 0 : 0.18 }}
        >
          {view === "metrics" ? (
            <section aria-label="Metrics">
              {search.model && (
                <div className="mb-3 flex items-center gap-2 text-xs">
                  <span className="truncate">{search.model}</span>
                  <Button
                    onClick={() => update({ model: undefined })}
                    size="xs"
                    variant="secondary"
                  >
                    Clear model
                  </Button>
                </div>
              )}

              <OverviewTab
                embedded
                search={{ model: search.model, range: "30d", service }}
                timeWindow={{
                  endMs: search.signalEnd
                    ? Date.parse(`${search.signalEnd}T00:00:00Z`) + 86_400_000
                    : initialNow,
                  startMs: Number(sinceMs),
                }}
                update={updateMetrics}
              />
            </section>
          ) : (
            <SignalEventsPanel
              key={`${scope}:${selectedType ?? "all"}`}
              onSelectionChange={update}
              selectedType={selectedType}
              selection={{ ...search, since: Number(sinceMs) }}
              service={service}
              sinceMs={sinceMs}
            />
          )}
        </motion.div>
      </AnimatePresence>
    </PageShell>
  );
}

function ReportingSignals({
  start,
  end,
  onRangeChange,
  days,
  onDaysChange,
  service,
  selectedType,
  onSelect,
}: {
  start?: string;
  end?: string;
  onRangeChange: (start: string, end: string) => void;
  days: 7 | 14 | 30;
  onDaysChange: (days: 7 | 14 | 30) => void;
  service: string;
  selectedType: string | null;
  onSelect: (type: string) => void;
}) {
  const selection = Route.useSearch();
  const project = useConsoleProjectId();
  const until = end ? Date.parse(end) + DAY : (Math.floor(Date.now() / DAY) + 1) * DAY;
  const since = start ? Date.parse(start) : until - days * DAY;
  const scope = {
    project,
    service: service || undefined,
    signal: selectedType ?? undefined,
    since,
    until,
  };
  const report = useInvestigations(scope);
  const [expanded, setExpanded] = useState(false);
  const [day, setDay] = useState<string>();
  const queryDays = start
    ? Math.min(
        365,
        Math.max(1, Math.floor((Date.now() - Date.parse(`${start}T00:00:00Z`)) / 86400000) + 1)
      )
    : days;
  const insights = useQuery(signalInsightsQuery(queryDays, service || undefined));
  const groups = (insights.data?.insights ?? []).map((item) => {
    if (!start || !end) return item;
    const dailyCounts = item.dailyCounts.filter((day) => day.date >= start && day.date <= end);
    return {
      ...item,
      dailyCounts,
      totalCount: dailyCounts.reduce((sum, day) => sum + day.count, 0n),
    };
  });
  return (
    <Card
      aria-label="Signals"
      className="min-w-0 overflow-hidden"
      id="reporting-signals-chart"
      role="region"
    >
      <SignalBreakdown
        activityDays={report.data?.days}
        days={days}
        error={insights.isError ? errorMessage(insights.error) : undefined}
        insights={groups}
        loading={insights.isPending}
        onActivityDay={(date) => {
          setDay(date);
          setExpanded(true);
        }}
        onDaysChange={onDaysChange}
        onRetry={() => void insights.refetch()}
        onSelect={onSelect}
        selectedType={selectedType}
        timePicker={
          <SignalsTimePicker
            days={days}
            end={end}
            onDaysChange={onDaysChange}
            onRangeChange={onRangeChange}
            start={start}
          />
        }
      />
      <SignalInvestigations
        day={day}
        key={day ?? "all"}
        onDayChange={setDay}
        onOpenChange={(value) => {
          setExpanded(value);
          if (!value) setDay(undefined);
        }}
        open={expanded}
        scope={scope}
        selection={selection}
      />
    </Card>
  );
}
