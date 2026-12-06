import { useCallback } from "react";

import { createFileRoute, stripSearchParams } from "@tanstack/react-router";

import { ExplorerTab } from "@/components/otel/metrics/explorer-tab";
import { OverviewTab } from "@/components/otel/metrics/overview-tab";
import { Icon } from "@/components/ui/icons";
import { PageHeader } from "@/components/ui/page-header";
import { type MetricsSearch, parseMetricsSearch } from "@/lib/otel-rpc/page-search";

export const Route = createFileRoute("/_auth/telemetry/metrics")({
  component: MetricsPage,
  search: {
    middlewares: [
      stripSearchParams({
        agg: "avg",
        chart: "line",
        range: "all",
        view: "overview",
      }),
    ],
  },
  validateSearch: parseMetricsSearch,
});

function MetricsPage() {
  const search = Route.useSearch();
  const navigate = Route.useNavigate();
  const tab = search.view ?? "overview";
  const update = useCallback(
    (patch: Partial<MetricsSearch>) => {
      void navigate({
        replace: true,
        resetScroll: false,
        search: (prev) => ({ ...prev, ...patch }),
      });
    },
    [navigate]
  );

  return (
    <main className="obs-metrics flex h-[calc(100svh-3.5rem)] flex-col bg-background">
      <div className="border-b border-border/70 bg-card px-4 py-2.5">
        <PageHeader
          actions={
            <div className="inline-flex items-center rounded-sm border border-border bg-background p-0.5">
              <button
                aria-pressed={tab === "overview"}
                className={`inline-flex items-center gap-1.5 rounded-xs px-3 py-1 text-xs font-medium transition-colors ${
                  tab === "overview"
                    ? "bg-foreground text-background"
                    : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
                }`}
                onClick={() => update({ view: undefined })}
                type="button"
              >
                <Icon.observability className="size-3.5" />
                Overview (RED &amp; GenAI)
              </button>
              <button
                aria-pressed={tab === "explorer"}
                className={`inline-flex items-center gap-1.5 rounded-xs px-3 py-1 text-xs font-medium transition-colors ${
                  tab === "explorer"
                    ? "bg-foreground text-background"
                    : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
                }`}
                onClick={() => update({ view: "explorer" })}
                type="button"
              >
                <Icon.chartBar className="size-3.5" />
                Metrics Explorer
              </button>
            </div>
          }
          meta={
            tab === "overview"
              ? "Throughput, errors, latency, tokens and cost"
              : "OTLP gauges, counters, histograms and trace exemplars"
          }
          title="Metrics"
          variant="workspace"
        />
      </div>

      {tab === "overview" ? (
        <OverviewTab search={search} update={update} />
      ) : (
        <ExplorerTab search={search} update={update} />
      )}
    </main>
  );
}
