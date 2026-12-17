import { useQuery } from "@tanstack/react-query";
import { createFileRoute, redirect } from "@tanstack/react-router";

import apiClient from "@/client";
import { CreateRunDialog } from "@/components/evaluations/create-run-dialog";
import { EvalLibrary } from "@/components/evaluations/eval-library";
import { EvalSetDetailDialog } from "@/components/evaluations/eval-set-detail-dialog";
import { RunsTable } from "@/components/evaluations/runs-table";
import { ProjectRequiredEmptyState } from "@/components/project-required-empty-state";
import { Alert } from "@/components/ui/alert";
import { Icon } from "@/components/ui/icons";
import { PageHeader } from "@/components/ui/page-header";
import { PageShell } from "@/components/ui/page-shell";
import { LoadingState } from "@/components/ui/spinner";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { featureFlags } from "@/lib/feature-flags";
import { type EvaluationsSearch, evaluationsSearchSchema } from "@/lib/schemas";
import { retainWorkspaceTab } from "@/lib/workspace-navigation";

export const Route = createFileRoute("/_auth/evaluations/")({
  beforeLoad: () => {
    if (!featureFlags.evaluations) throw redirect({ replace: true, to: "/" });
  },
  component: EvaluationsPage,
  search: { middlewares: [retainWorkspaceTab("/evaluations")] },
  validateSearch: evaluationsSearchSchema,
});

function EvaluationsPage() {
  const search = Route.useSearch();
  const { projectId, view, page, page_size: pageSize } = search;
  const navigate = Route.useNavigate();

  const patchSearch = (updates: Partial<EvaluationsSearch>) =>
    navigate({
      replace: true,
      resetScroll: false,
      search: (prev) => ({ ...prev, ...updates }),
    });

  if (!projectId) {
    return (
      <PageShell
        header={
          <PageHeader
            description="Score capabilities against datasets and graders."
            icon={
              <Icon.evaluations
                aria-hidden
                className="size-6 shrink-0 [image-rendering:pixelated] invert"
              />
            }
            title="Evaluations"
            variant="workspace"
          />
        }
        variant="full"
      >
        <ProjectRequiredEmptyState />
      </PageShell>
    );
  }

  const activeView = view ?? "runs";
  const setView = (next: string) =>
    navigate({
      replace: true,
      resetScroll: false,
      search: (prev) => ({ ...prev, view: next as "sets" | "runs" | "online" }),
    });

  const viewToggle = (
    <Tabs
      className="ml-auto w-auto max-w-full shrink-0 overflow-x-auto"
      onValueChange={setView}
      value={activeView}
    >
      <TabsList className="h-8 p-0.5 max-sm:[&>button]:px-2 max-sm:[&>button]:text-xs [&>button]:h-7 [&>button]:py-0">
        <TabsTrigger value="runs">Runs</TabsTrigger>
        <TabsTrigger value="sets">Offline benchmarks</TabsTrigger>
        <TabsTrigger value="online">Online evaluations</TabsTrigger>
      </TabsList>
    </Tabs>
  );

  return (
    <PageShell header={null} variant="full">
      <div className="flex min-h-0 flex-1 flex-col">
        {search.evalSet && (
          <ReferencedEvalSet
            id={search.evalSet}
            onClose={() => void patchSearch({ evalSet: undefined })}
            projectId={projectId}
          />
        )}
        {(activeView === "sets" || activeView === "online") && (
          <EvalLibrary
            key={`${projectId}-${activeView}`}
            online={activeView === "online"}
            projectId={projectId}
            toolbarEnd={viewToggle}
          />
        )}
        {activeView === "runs" && (
          <RunsTable
            action={<CreateRunDialog key={projectId} projectId={projectId} />}
            filters={search}
            key={projectId}
            onSearchChange={patchSearch}
            page={page}
            pageSize={pageSize}
            projectId={projectId}
            toolbarEnd={viewToggle}
          />
        )}
      </div>
    </PageShell>
  );
}

function ReferencedEvalSet({
  id,
  projectId,
  onClose,
}: {
  id: string;
  projectId: string;
  onClose: () => void;
}) {
  const query = useQuery({
    queryFn: () => apiClient.evalSets.evalSetsRetrieve({ id }),
    queryKey: ["eval-set", projectId, id],
  });
  if (query.isPending) return <LoadingState label="Loading benchmark" />;
  if (query.isError || query.data.project !== projectId)
    return <Alert variant="destructive">Benchmark could not be loaded.</Alert>;
  return <EvalSetDetailDialog onClose={onClose} set={query.data} />;
}
