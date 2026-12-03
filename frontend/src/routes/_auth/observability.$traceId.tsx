import { createFileRoute, Link } from "@tanstack/react-router";

import { DetailErrorState } from "@/components/route-error";
import { TraceDataProvider } from "@/components/traces/contexts/TraceDataContext";
import { TraceSelectionProvider } from "@/components/traces/contexts/TraceSelectionContext";
import { TraceLoadingState } from "@/components/traces/TraceLoadingState";
import { TracePanelDetail } from "@/components/traces/TracePanelDetail";
import { TracePanelNavigation } from "@/components/traces/TracePanelNavigation";
import { TracePanelNavigationHeader } from "@/components/traces/TracePanelNavigationHeader";
import { TraceRunReceipt } from "@/components/traces/trace-run-receipt";
import { Button } from "@/components/ui/button";
import { useProjectsList } from "@/hooks/use-projects";
import type { SpanRow } from "@/hooks/use-traces";
import { useCollectorTraceDetail } from "@/lib/otel-rpc/observability-traces";
import { tracesSearchSchema } from "@/lib/schemas";

export const Route = createFileRoute("/_auth/observability/$traceId")({
  component: TraceDetailPage,
  validateSearch: tracesSearchSchema,
});

function TraceDetailPage() {
  const { traceId } = Route.useParams();
  const search = Route.useSearch();
  const { projectId } = search;

  const { data: projectsData } = useProjectsList();
  const firstProjectId = projectsData?.projects?.[0]?.projectId;
  const selectedProject = projectId ?? firstProjectId ?? "";

  const {
    data: traceQueryData,
    isLoading,
    error,
  } = useCollectorTraceDetail(traceId, selectedProject);
  const spanList = (traceQueryData?.transformedSpans ?? []) as SpanRow[];

  if (error && !traceQueryData) {
    return (
      <div className="p-6">
        <DetailErrorState
          action={
            <Button asChild size="sm" variant="secondary">
              <Link search={{ ...search, detailExpanded: false }} to="/observability">
                {search.view === "sessions" && search.session ? "Back to run" : "Back to traces"}
              </Link>
            </Button>
          }
          error={error}
          fallback="Couldn't load this trace."
        />
      </div>
    );
  }

  const traceData = {
    isLoading,
    projectId: selectedProject,
    receipt: traceQueryData?.receipt,
    spans: spanList,
    traceId: traceId ?? "",
    traceStatus: traceQueryData?.traceStatus,
    usage: traceQueryData?.usage,
  };

  return (
    <TraceDataProvider value={traceData}>
      <TraceSelectionProvider key={traceId}>
        <div className="flex h-full min-h-0 flex-col">
          {/* Rendered while loading too: the panel's only close affordance. */}
          <TracePanelNavigationHeader />
          {isLoading ? (
            <TraceLoadingState />
          ) : (
            <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain scroll-fade-y">
              {spanList.length > 0 && (
                <div className="p-3">
                  <TracePanelNavigation />
                </div>
              )}
              <TracePanelDetail />
            </div>
          )}
          {!isLoading && spanList.length > 0 && <TraceRunReceipt />}
        </div>
      </TraceSelectionProvider>
    </TraceDataProvider>
  );
}
