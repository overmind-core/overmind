import { createFileRoute, Link, redirect } from "@tanstack/react-router";

import { DatasetsBrowser, DatasetsToolbar } from "@/components/datasets/datasets-table";
import { ProjectRequiredEmptyState } from "@/components/project-required-empty-state";
import { QuickstartEmbed } from "@/components/quickstart/quickstart-embed";
import { Button } from "@/components/ui/button";
import { CountChip } from "@/components/ui/count-chip";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { PageHeader } from "@/components/ui/page-header";
import { PageShell } from "@/components/ui/page-shell";
import { useProjectDatasetsQuery } from "@/hooks/use-datasets";
import { useProjectCapabilitiesQuery } from "@/hooks/use-evaluations";
import { datasetWorkspaces } from "@/lib/dataset-workspaces";
import { featureFlags } from "@/lib/feature-flags";
import { datasetsSearchSchema } from "@/lib/schemas";

export const Route = createFileRoute("/_auth/datasets/")({
  beforeLoad: () => {
    if (!featureFlags.datasets) throw redirect({ replace: true, to: "/" });
  },
  component: DatasetsIndexPage,
  validateSearch: datasetsSearchSchema,
});

function DatasetsIndexPage() {
  const { projectId } = Route.useSearch();
  if (!projectId) {
    return (
      <PageShell header={null} variant="full">
        <ProjectRequiredEmptyState
          noProjects={
            <div className="grid min-w-0 flex-1 place-items-center">
              <QuickstartEmbed initialSource="data" />
            </div>
          }
        />
      </PageShell>
    );
  }
  return <ProjectDatasets key={projectId} projectId={projectId} />;
}

function ProjectDatasets({ projectId }: { projectId: string }) {
  const { ds_search, ds_role, ds_capability } = Route.useSearch();
  const navigate = Route.useNavigate();
  const query = useProjectDatasetsQuery(projectId);
  const capabilities = useProjectCapabilitiesQuery(projectId);
  const datasets = datasetWorkspaces(query.data ?? []);

  const filters = {
    capabilityFilter: ds_capability,
    capabilityNameById: Object.fromEntries(
      (capabilities.data?.results ?? []).map((capability) => [capability.id, capability.name])
    ),
    datasets,
    roleFilter: ds_role,
    search: ds_search,
    setCapabilityFilter: (value: string) =>
      void navigate({
        replace: true,
        resetScroll: false,
        search: (prev) => ({ ...prev, ds_capability: value }),
      }),
    setRoleFilter: (value: string) =>
      void navigate({
        replace: true,
        resetScroll: false,
        search: (prev) => ({ ...prev, ds_role: value as typeof ds_role }),
      }),
    setSearch: (value: string) =>
      void navigate({
        replace: true,
        resetScroll: false,
        search: (prev) => ({ ...prev, ds_search: value }),
      }),
  };

  return (
    <PageShell
      header={
        <PageHeader
          actions={query.data && <CountChip count={datasets.length} />}
          title="Datasets"
        />
      }
    >
      {query.data && datasets.length === 0 ? (
        <EmptyState
          action={
            <Button asChild size="sm">
              <Link search={{ projectId }} to="/">
                Start an experiment
              </Link>
            </Button>
          }
          description="Datasets come from experiments."
          icon={Icon.dataset}
          title="No datasets"
        />
      ) : (
        <div className="flex min-h-0 flex-1 flex-col gap-3">
          <DatasetsToolbar {...filters} />
          <DatasetsBrowser
            {...filters}
            error={query.error}
            isLoading={query.isPending}
            key={JSON.stringify([ds_search, ds_role, ds_capability])}
            onRetry={() => query.refetch()}
            rowSearch={{ projectId }}
          />
        </div>
      )}
    </PageShell>
  );
}
