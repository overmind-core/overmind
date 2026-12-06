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
import { useTraceDetail } from "@/hooks/use-traces";
import { tracesSearchSchema } from "@/lib/schemas";
import { retainWorkspaceTab } from "@/lib/workspace-navigation";

export const Route = createFileRoute("/_auth/observability/$traceId")({
  component: TraceDetailPage,
  search: { middlewares: [retainWorkspaceTab("/observability")] },
  validateSearch: tracesSearchSchema,
});

function TraceDetailPage() {
  const { traceId } = Route.useParams();
  const search = Route.useSearch();
  const { projectId, session, view } = search;

  const { data: projectsData } = useProjectsList();
  const firstProjectId = projectsData?.projects?.[0]?.projectId;
  const selectedProject = projectId ?? firstProjectId ?? "";

  const { data: traceQueryData, isLoading, error } = useTraceDetail(traceId, selectedProject);
  const spanList = (traceQueryData?.transformedSpans ?? []) as SpanRow[];

  const backLink = search.reportingReturn ? (
    <Link search={search.reportingReturn} to="/telemetry/reporting">
      Back to reporting
    </Link>
  ) : (
    <Link search={{ ...search, detailExpanded: false }} to="/observability">
      {view === "sessions" && session ? "Back to run" : "Back to traces"}
    </Link>
  );
  if (error && !traceQueryData) {
    return (
      <div className="p-6">
        <DetailErrorState
          action={
            <Button asChild size="sm" variant="secondary">
              {backLink}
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
      <TraceSelectionProvider
        initialSpanId={search.spanId}
        key={`${traceId}:${search.spanId ?? ""}`}
      >
        <div className="flex h-full min-h-0 flex-col">
          {/* Rendered while loading too: the panel's only close affordance. */}
          <TracePanelNavigationHeader />
          <div className="min-h-0 flex-1 overflow-y-auto scroll-fade-y overscroll-contain">
            {isLoading ? (
              <TraceLoadingState />
            ) : (
              <>
                {spanList.length > 0 && (
                  <div className="p-3">
                    <TracePanelNavigation />
                  </div>
                )}
                <TracePanelDetail />
              </>
            )}
          </div>
          {!isLoading && spanList.length > 0 && <TraceRunReceipt />}
        </div>
      </TraceSelectionProvider>
    </TraceDataProvider>
  );
}
