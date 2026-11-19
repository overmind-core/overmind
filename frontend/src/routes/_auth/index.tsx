import { useEffect, useRef, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import type { ColumnDef } from "@tanstack/react-table";

import apiClient from "@/client";
import { CreateProjectDialog } from "@/components/create-project";
import { WorkshopLanding } from "@/components/datasets/workshop-landing";
import { ProjectRequiredEmptyState } from "@/components/project-required-empty-state";
import { ExperimentComposer } from "@/components/research/composer";
import { DataTable } from "@/components/ui/data-table";
import { DateTime } from "@/components/ui/datetime";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { ListToolbar } from "@/components/ui/list-toolbar";
import { PageShell } from "@/components/ui/page-shell";
import { SearchInput } from "@/components/ui/search-input";
import type { ExperimentList, ExperimentSource } from "@/openapi";
export const Route = createFileRoute("/_auth/")({ component: HomePage });
function HomePage() {
  const { projectId, createProject } = Route.useSearch();
  const navigate = Route.useNavigate();
  const [createOpen, setCreateOpen] = useState(false);
  useEffect(() => {
    if (!createProject) return;
    setCreateOpen(true);
    void navigate({ replace: true, search: (prev) => ({ ...prev, createProject: undefined }) });
  }, [createProject, navigate]);
  return (
    <>
      {projectId ? (
        <ResearchHome key={projectId} projectId={projectId} />
      ) : (
        <PageShell header={null} variant="full">
          <ProjectRequiredEmptyState />
        </PageShell>
      )}
      <CreateProjectDialog onOpenChange={setCreateOpen} open={createOpen} />
    </>
  );
}

const columns: ColumnDef<ExperimentList>[] = [
  {
    accessorKey: "name",
    cell: ({ row }) => (
      <span className="truncate font-mono text-sm text-foreground" title={row.original.name}>
        {row.original.name}
      </span>
    ),
    header: "Name",
    minSize: 160,
    size: 320,
  },
  {
    accessorKey: "state",
    cell: ({ row }) => (
      <span className="text-sm text-muted-foreground">
        {row.original.state === "draft" ? "Draft" : row.original.state.replaceAll("_", " ")}
      </span>
    ),
    header: "Status",
    minSize: 120,
    size: 120,
  },
  {
    accessorKey: "version",
    cell: ({ row }) => (
      <span className="text-sm text-muted-foreground">{row.original.version}</span>
    ),
    header: "Version",
    minSize: 100,
    size: 100,
  },
  {
    accessorKey: "updatedAt",
    cell: ({ row }) => (
      <DateTime
        className="whitespace-nowrap text-sm text-muted-foreground"
        value={row.original.updatedAt}
      />
    ),
    header: "Updated",
    minSize: 110,
    size: 110,
  },
];
export function ResearchHome({ projectId }: { projectId: string }) {
  const navigate = Route.useNavigate();
  const client = useQueryClient();
  const [expanded, setExpanded] = useState(false);
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(25);
  const request = useRef({ identity: "", key: "" });
  const inventory = useQuery({
    queryFn: () =>
      apiClient.researchExperiments.researchExperimentsList({
        page,
        pageSize,
        project: projectId,
        search,
      }),
    queryKey: ["research-experiments", projectId, search, page, pageSize],
    refetchInterval: 10000,
  });
  const submit = useMutation({
    mutationFn: async ({
      objective,
      sources,
    }: {
      objective: string;
      sources: ExperimentSource[];
    }) => {
      const identity = JSON.stringify([objective, sources.map((s) => s.id)]);
      if (identity !== request.current.identity)
        request.current = { identity, key: crypto.randomUUID() };
      return apiClient.researchExperiments.researchExperimentsCreate({
        experimentCreateRequest: {
          cells: sources.map((s) => s.id),
          name: objective.split("\n")[0].slice(0, 120),
          objective,
          project: projectId,
          requestKey: request.current.key,
        },
      });
    },
    onSuccess: (saved) => {
      void client.invalidateQueries({ queryKey: ["research-experiments", projectId] });
      void navigate({
        params: { experimentId: saved.id },
        search: { projectId },
        to: "/experiments/$experimentId",
        viewTransition: !window.matchMedia("(prefers-reduced-motion: reduce)").matches,
      });
    },
  });
  return (
    <WorkshopLanding
      collection="Experiments"
      composer={
        <ExperimentComposer
          onSubmit={(objective, sources) =>
            submit.mutateAsync({ objective, sources }).then(() => {})
          }
          projectId={projectId}
        />
      }
      count={inventory.data?.count}
      focused={expanded}
      icon={Icon.gitBranch}
      label="Research engineer"
      onFocusChange={setExpanded}
      title="Ready to explore"
      toolbar={
        <ListToolbar
          hasActiveFilters={!!search}
          onClearFilters={() => {
            setSearch("");
            setPage(1);
          }}
          search={
            <SearchInput
              className="min-w-[200px] flex-1"
              label="Search experiments"
              onChange={(e) => {
                setSearch(e.target.value);
                setPage(1);
              }}
              onClear={() => {
                setSearch("");
                setPage(1);
              }}
              placeholder="Search experiments"
              value={search}
            />
          }
        />
      }
    >
      <DataTable
        className="min-h-0 flex-1"
        columns={columns}
        data={inventory.data}
        emptyState={<EmptyState icon={Icon.gitBranch} title="No experiments yet" />}
        error={inventory.error}
        isLoading={inventory.isLoading}
        onPageChange={setPage}
        onPageSizeChange={(size) => {
          setPageSize(size);
          setPage(1);
        }}
        onRetry={() => void inventory.refetch()}
        onRowClick={(row) =>
          void navigate({
            params: { experimentId: row.id },
            search: { projectId },
            to: "/experiments/$experimentId",
          })
        }
        page={page}
        pageSize={pageSize}
        rowClassName={() => "h-10"}
        storageKey="experiments-table"
      />
    </WorkshopLanding>
  );
}
