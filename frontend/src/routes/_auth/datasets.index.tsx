import { useEffect, useState } from "react";

import { createFileRoute, redirect } from "@tanstack/react-router";
import type { RowSelectionState } from "@tanstack/react-table";

import { DatasetsBrowser, DatasetsToolbar } from "@/components/datasets/datasets-table";
import { NewDatasetDialog } from "@/components/datasets/new-dataset-dialog";
import { WorkshopComposer } from "@/components/datasets/workshop-composer";
import { WorkshopLanding } from "@/components/datasets/workshop-landing";
import { ProjectRequiredEmptyState } from "@/components/project-required-empty-state";
import { QuickstartEmbed } from "@/components/quickstart/quickstart-embed";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { PageShell } from "@/components/ui/page-shell";
import { useProjectDatasetsQuery } from "@/hooks/use-datasets";
import { useProjectCapabilitiesQuery } from "@/hooks/use-evaluations";
import { datasetWorkspaces } from "@/lib/dataset-workspaces";
import { featureFlags } from "@/lib/feature-flags";
import { datasetsSearchSchema } from "@/lib/schemas";
import { retainWorkspaceTab } from "@/lib/workspace-navigation";

export const Route = createFileRoute("/_auth/datasets/")({
  beforeLoad: () => {
    if (!featureFlags.datasets) throw redirect({ replace: true, to: "/" });
  },
  component: DatasetsIndexPage,
  search: { middlewares: [retainWorkspaceTab("/datasets")] },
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
  const { create, ds_search, ds_role, ds_capability } = Route.useSearch();
  const navigate = Route.useNavigate();
  const query = useProjectDatasetsQuery(projectId);
  const capabilities = useProjectCapabilitiesQuery(projectId);
  const [createOpen, setCreateOpen] = useState(false);
  const [tableFocused, setTableFocused] = useState(false);
  const [rowSelection, setRowSelection] = useState<RowSelectionState>({});
  const [composerLocked, setComposerLocked] = useState(false);
  const datasets = datasetWorkspaces(query.data ?? []);
  const selectedDatasets = Object.keys(rowSelection)
    .filter((id) => rowSelection[id])
    .flatMap((id) => datasets.find((dataset) => dataset.id === id) ?? []);

  useEffect(() => {
    if (!create) return;
    setCreateOpen(true);
    void navigate({
      replace: true,
      resetScroll: false,
      search: (prev) => ({ ...prev, create: undefined }),
    });
  }, [create, navigate]);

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
    <>
      <WorkshopLanding
        collection="Datasets"
        composer={
          <WorkshopComposer
            datasets={selectedDatasets}
            onLockedChange={setComposerLocked}
            onRemoveDataset={(id) =>
              setRowSelection((selected) => {
                const next = { ...selected };
                delete next[id];
                return next;
              })
            }
            onStarted={(datasetId) =>
              void navigate({
                params: { datasetId },
                search: { projectId },
                to: "/datasets/$datasetId",
                viewTransition: !window.matchMedia("(prefers-reduced-motion: reduce)").matches,
              })
            }
            projectId={projectId}
          />
        }
        focused={tableFocused}
        label="Data Workshop"
        onFocusChange={setTableFocused}
        title="Ready to train"
        toolbar={<DatasetsToolbar {...filters} />}
        trailing={
          selectedDatasets.length > 0 && (
            <Button
              className="ml-auto text-muted-foreground"
              onClick={() => {
                setTableFocused(false);
                requestAnimationFrame(() =>
                  document.getElementById("workshop-intent")?.focus({ preventScroll: true })
                );
              }}
              size="xs"
              variant="secondary"
            >
              {selectedDatasets.length} attached
              <Icon.chevronUp />
            </Button>
          )
        }
      >
        <DatasetsBrowser
          {...filters}
          error={query.error}
          isLoading={query.isPending}
          key={JSON.stringify([ds_search, ds_role, ds_capability])}
          onRetry={() => query.refetch()}
          onRowSelectionChange={setRowSelection}
          rowSearch={{ projectId }}
          rowSelection={rowSelection}
          selectionDisabled={composerLocked}
        />
      </WorkshopLanding>
      <NewDatasetDialog onOpenChange={setCreateOpen} open={createOpen} projectId={projectId} />
    </>
  );
}
