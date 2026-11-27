import { useState } from "react"
import { createFileRoute } from "@tanstack/react-router"
import { Activity, BarChart3 } from "lucide-react"

import { ExplorerTab } from "@/components/metrics/explorer-tab"
import { OverviewTab } from "@/components/metrics/overview-tab"

export const Route = createFileRoute("/metrics")({
  component: MetricsPage,
})

type MetricsTab = "overview" | "explorer"

function MetricsPage() {
  const [tab, setTab] = useState<MetricsTab>("overview")

  return (
    <main className="obs-metrics flex h-[calc(100svh-3.5rem)] flex-col bg-background">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border/70 bg-card px-4 py-2.5">
        <div className="flex items-center gap-3">
          <h1 className="text-sm font-semibold tracking-tight text-foreground">Metrics</h1>
          <div className="inline-flex items-center rounded-sm border border-border bg-background p-0.5">
            <button
              type="button"
              onClick={() => setTab("overview")}
              aria-pressed={tab === "overview"}
              className={`inline-flex items-center gap-1.5 rounded-xs px-3 py-1 text-xs font-medium transition-colors ${
                tab === "overview"
                  ? "bg-foreground text-background"
                  : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
              }`}
            >
              <Activity className="size-3.5" />
              Overview (RED &amp; GenAI)
            </button>
            <button
              type="button"
              onClick={() => setTab("explorer")}
              aria-pressed={tab === "explorer"}
              className={`inline-flex items-center gap-1.5 rounded-xs px-3 py-1 text-xs font-medium transition-colors ${
                tab === "explorer"
                  ? "bg-foreground text-background"
                  : "text-muted-foreground hover:bg-wash-subtle hover:text-foreground"
              }`}
            >
              <BarChart3 className="size-3.5" />
              Metrics Explorer
            </button>
          </div>
        </div>
        <span className="hidden text-xs text-muted-foreground md:inline">
          {tab === "overview"
            ? "Span-derived throughput, errors, latency percentiles, tokens & cost"
            : "OTLP gauges, counters, histograms & trace exemplars"}
        </span>
      </div>

      {tab === "overview" ? <OverviewTab /> : <ExplorerTab />}
    </main>
  )
}
