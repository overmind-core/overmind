import { Link, createFileRoute } from "@tanstack/react-router"

import { TracePanel } from "@/components/trace-panel"
import { Button } from "@/components/ui/button"

export const Route = createFileRoute("/$projectId/traces/$traceId")({
  component: TracePage,
})

function TracePage() {
  const { projectId, traceId } = Route.useParams()

  return (
    <main className="flex h-[calc(100svh-3.5rem)] flex-col bg-background">
      <div className="flex items-center justify-between gap-3 border-b border-border/70 bg-card px-4 py-2">
        <Button variant="secondary" size="sm" asChild>
          <Link
            to="/$projectId/traces"
            params={{ projectId }}
            search={true}
          >
            Traces
          </Link>
        </Button>
        <span className="truncate font-mono text-xs text-muted-foreground">{traceId}</span>
      </div>
      <TracePanel traceId={traceId} />
    </main>
  )
}
