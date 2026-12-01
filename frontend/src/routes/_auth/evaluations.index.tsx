import { createFileRoute, redirect } from "@tanstack/react-router";

import { BenchmarkLibrary } from "@/components/evaluations/benchmark-library";
import { CreateRunDialog } from "@/components/evaluations/create-run-dialog";
import { EvalMatrixTable } from "@/components/evaluations/eval-matrix-table";
import { RunsTable } from "@/components/evaluations/runs-table";
import { ProjectRequiredEmptyState } from "@/components/project-required-empty-state";
import { PageToolbarControls } from "@/components/ui/list-toolbar";
import { PageHeader } from "@/components/ui/page-header";
import { PageShell } from "@/components/ui/page-shell";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { featureFlags } from "@/lib/feature-flags";
import { type EvaluationsSearch, evaluationsSearchSchema } from "@/lib/schemas";

export const Route = createFileRoute("/_auth/evaluations/")({
  beforeLoad: () => {
    if (!featureFlags.evaluations) throw redirect({ replace: true, to: "/" });
  },
  component: EvaluationsPage,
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
      <PageShell header={<PageHeader title="Evaluations" variant="workspace" />} variant="full">
        <ProjectRequiredEmptyState />
      </PageShell>
    );
  }

  const activeView = view ?? "runs";
  const setView = (next: string) =>
    navigate({
      replace: true,
      resetScroll: false,
      search: (prev) => ({ ...prev, view: next as EvaluationsSearch["view"] }),
    });

  const viewSwitch = (
    <Tabs className="w-auto shrink-0" onValueChange={setView} value={activeView}>
      <TabsList>
        <TabsTrigger value="runs">Runs</TabsTrigger>
        <TabsTrigger value="sets">Offline benchmarks</TabsTrigger>
        <TabsTrigger value="online">Online evaluations</TabsTrigger>
      </TabsList>
    </Tabs>
  );

  return (
    <PageShell header={<PageHeader title="Evaluations" variant="workspace" />} variant="full">
      <PageToolbarControls.Provider value={viewSwitch}>
        <div className="flex min-h-0 flex-1 flex-col">
          {activeView === "sets" && <BenchmarkLibrary key={projectId} projectId={projectId} />}
          {activeView === "runs" && (
            <RunsTable
              action={<CreateRunDialog key={projectId} projectId={projectId} />}
              filters={search}
              key={projectId}
              onSearchChange={patchSearch}
              page={page}
              pageSize={pageSize}
              projectId={projectId}
            />
          )}
          {activeView === "online" && <EvalMatrixTable projectId={projectId} />}
        </div>
      </PageToolbarControls.Provider>
    </PageShell>
  );
}
