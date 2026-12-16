import { useEffect, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, Link, useNavigate, useSearch } from "@tanstack/react-router";
import { toast } from "sonner";
import { z } from "zod";

import apiClient from "@/client";
import { CreateApiKeyDialog } from "@/components/create-api-key-dialog";
import { ProjectMembers } from "@/components/projects/project-members";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { useCopy } from "@/components/ui/block-actions";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { TableRowMenu } from "@/components/ui/context-menu";
import { DateTime } from "@/components/ui/datetime";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { PageHeader } from "@/components/ui/page-header";
import { PageShell } from "@/components/ui/page-shell";
import { SortableHeader } from "@/components/ui/sortable-header";
import { LoadingState } from "@/components/ui/spinner";
import { Table, TableBody, TableCell, TableHeader, TableRow } from "@/components/ui/table";
import { useProjectQuery } from "@/hooks/use-query";
import { useTableSort } from "@/hooks/use-table-sort";
import { useDeleteToken, useTokensList } from "@/hooks/use-tokens";
import { featureFlags } from "@/lib/feature-flags";
import { localStore } from "@/lib/storage";
import { PROSE, TITLE } from "@/lib/typography";
import { cn } from "@/lib/utils";
import { retainWorkspaceTab } from "@/lib/workspace-navigation";

export const Route = createFileRoute("/_auth/projects/$projectId/")({
  component: ProjectDetailPage,
  search: { middlewares: [retainWorkspaceTab("/projects")] },
  validateSearch: z.object({
    // Deep-links from the command palette (⌘K "add member"): scroll straight to
    // the members card. `.catch` so retired section values fall back quietly.
    section: z.enum(["members"]).optional().catch(undefined),
  }),
});

function focusInviteInput() {
  const input = document.getElementById("add-user-email");
  const target = input ?? document.getElementById("members-heading");
  target?.scrollIntoView({ behavior: "smooth", block: "center" });
  if (input instanceof HTMLInputElement) input.focus({ preventScroll: true });
}

function ProjectDetailPage() {
  const { projectId } = Route.useParams();
  const { section } = Route.useSearch();
  const { data, isLoading, error } = useProjectQuery(projectId);

  // Keyed on data PRESENCE, not identity: the detail query polls, and a `data`
  // dep would re-yank the viewport every tick.
  const hasData = !!data;
  useEffect(() => {
    if (!hasData || section !== "members") return;
    focusInviteInput();
  }, [hasData, section]);

  const header = (
    <PageHeader
      description="Basic information, API keys, and members for this project."
      icon={<Icon.project aria-hidden className="size-6 shrink-0 [image-rendering:pixelated]" />}
      title={data?.name ?? "Project"}
    />
  );

  if (isLoading) {
    return (
      <PageShell header={header} variant="scroll">
        <LoadingState fullPage label="Loading project" />
      </PageShell>
    );
  }

  if (error) {
    return (
      <PageShell header={header} variant="scroll">
        <Alert variant="destructive">Failed to load project: {(error as Error).message}</Alert>
      </PageShell>
    );
  }

  if (!data) {
    return (
      <PageShell header={header} variant="scroll">
        <EmptyState
          description="It may have been deleted, or you may not have access to it."
          icon={Icon.project}
          title="Project not found"
        />
      </PageShell>
    );
  }

  return (
    <PageShell header={header} variant="scroll">
      <ProjectOverviewBand project={data} projectId={projectId} />
      <ProjectMembers projectId={projectId} />
      <ProjectApiKeys projectId={projectId} />
      <DeleteProjectCard projectId={projectId} />
    </PageShell>
  );
}

/** Shows a truncated id; the full one goes to the clipboard. */
function ProjectIdChip({ id }: { id: string }) {
  const { copied, copy } = useCopy(id);
  return (
    <button
      aria-label="Copy project id"
      className="flex h-6 items-center gap-1.5 rounded-sm font-mono text-sm text-foreground transition-colors hover:text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      onClick={copy}
      title={`Copy ${id}`}
      type="button"
    >
      {id.slice(0, 8)}…
      {copied ? (
        <Icon.success className="size-3.5 text-success" />
      ) : (
        <Icon.copy className="size-3.5 text-muted-foreground" />
      )}
    </button>
  );
}

function Fact({
  label,
  children,
  className,
}: {
  label: string;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={cn("min-w-0 px-4 py-3", className)}>
      <p className="pixel-label mb-1.5 text-xs text-muted-foreground">{label}</p>
      {children}
    </div>
  );
}

function ContentStat({
  count,
  label,
  projectId,
  to,
}: {
  count: number | undefined;
  label: string;
  projectId: string;
  to: string;
}) {
  return (
    <Link
      className="group flex flex-col gap-1.5 rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      search={{ projectId }}
      to={to}
    >
      <span className="pixel-label text-xs text-muted-foreground">{label}</span>
      <span className="text-sm font-medium leading-none tabular-nums text-foreground transition-colors group-hover:text-primary">
        {count ?? "—"}
      </span>
    </Link>
  );
}

/** Only the DRF `count` is wanted, so the page size stays minimal. */
function useProjectContentCounts(projectId: string) {
  const capabilities = useQuery({
    queryFn: () =>
      apiClient.capabilities.capabilitiesList({ page: 1, pageSize: 1, project: projectId }),
    queryKey: ["project-content-count", "capabilities", projectId],
    select: (d) => d.count,
  });
  const datasets = useQuery({
    queryFn: () => apiClient.datasets.datasetsList({ page: 1, pageSize: 1, project: projectId }),
    queryKey: ["project-content-count", "datasets", projectId],
    select: (d) => d.count,
  });
  const evalRuns = useQuery({
    queryFn: () => apiClient.evalRuns.evalRunsList({ page: 1, pageSize: 1, project: projectId }),
    queryKey: ["project-content-count", "eval-runs", projectId],
    select: (d) => d.count,
  });
  const models = useQuery({
    queryFn: () =>
      apiClient.deployedModels.deployedModelsList({ page: 1, pageSize: 5, project: projectId }),
    queryKey: ["project-content-count", "models", projectId],
    select: (d) => d.count,
  });
  return {
    capabilities: capabilities.data,
    datasets: datasets.data,
    evalRuns: evalRuns.data,
    models: models.data,
  };
}

function ProjectOverviewBand({
  project,
  projectId,
}: {
  project: NonNullable<ReturnType<typeof useProjectQuery>["data"]>;
  projectId: string;
}) {
  const counts = useProjectContentCounts(projectId);

  return (
    <div className="rounded-md border border-border bg-card">
      <div className="flex flex-col divide-y divide-border/70 sm:flex-row sm:divide-x sm:divide-y-0">
        <Fact className="sm:min-w-0 sm:flex-1" label="Source">
          <span className="flex h-6 items-center text-sm text-muted-foreground">SDK</span>
        </Fact>
        <Fact label="Project ID">
          <ProjectIdChip id={project.id} />
        </Fact>
        <Fact label="Slug">
          <span className="flex h-6 items-center truncate font-mono text-sm text-foreground">
            {project.slug}
          </span>
        </Fact>
        <Fact label="Created">
          <span className="flex h-6 items-center whitespace-nowrap text-sm text-foreground">
            <DateTime value={project.createdAt} />
          </span>
        </Fact>
      </div>
      <div className="flex flex-wrap items-start gap-x-10 gap-y-4 border-t border-border/70 px-4 py-3">
        <ContentStat
          count={counts.capabilities}
          label="Capabilities"
          projectId={projectId}
          to="/agent"
        />
        <ContentStat
          count={counts.datasets}
          label="Datasets"
          projectId={projectId}
          to="/datasets"
        />
        <ContentStat
          count={counts.evalRuns}
          label="Eval runs"
          projectId={projectId}
          to="/evaluations"
        />
        <ContentStat count={counts.models} label="Models" projectId={projectId} to="/inference" />
      </div>
    </div>
  );
}

function ApiKeysList({ projectId }: { projectId: string }) {
  const { sort, onSort, sortRows } = useTableSort<"name" | "prefix" | "createdAt" | "isActive">();
  const { data: tokenData, isLoading, error } = useTokensList(projectId);
  const deleteToken = useDeleteToken();
  const [tokenToDelete, setTokenToDelete] = useState<string | null>(null);

  if (isLoading) {
    return <LoadingState className="min-h-32" label="Loading API keys" />;
  }

  if (error) {
    return <Alert variant="destructive">Failed to load API keys: {(error as Error).message}</Alert>;
  }

  if (!tokenData || tokenData.tokens.length === 0) {
    return (
      <div className="flex flex-col items-center justify-center rounded-md border border-dashed border-border py-12 text-center">
        <Icon.lock className="mb-3 size-8 text-muted-foreground/50" />
        <p className="text-sm text-muted-foreground">No API keys for this project yet.</p>
        <p className="mt-1 text-xs text-muted-foreground">Create one using the button above.</p>
      </div>
    );
  }

  return (
    <div className="overflow-hidden rounded-md border border-border">
      <Table className="w-full [&_td:first-child]:pl-4 [&_th:first-child]:pl-4">
        <TableHeader>
          <TableRow>
            <SortableHeader
              className="h-8 py-1"
              label="Name"
              onSort={onSort}
              sort={sort}
              sortKey="name"
            />
            <SortableHeader
              className="h-8 py-1 text-center"
              label="Prefix"
              onSort={onSort}
              sort={sort}
              sortKey="prefix"
            />
            <SortableHeader
              className="hidden h-8 py-1 text-center sm:table-cell"
              label="Created"
              onSort={onSort}
              sort={sort}
              sortKey="createdAt"
            />
            <SortableHeader
              className="h-8 py-1 text-center"
              label="Status"
              onSort={onSort}
              sort={sort}
              sortKey="isActive"
            />
          </TableRow>
        </TableHeader>
        <TableBody>
          {sortRows(tokenData.tokens, (token, key) =>
            key === "createdAt"
              ? token.createdAt?.getTime()
              : key === "isActive"
                ? token.isActive !== false
                : token[key]
          ).map((token) => (
            <TableRowMenu
              actions={[
                {
                  destructive: true,
                  disabled: deleteToken.isPending,
                  icon: <Icon.delete aria-hidden />,
                  label: "Delete API key",
                  onSelect: () => setTokenToDelete(token.tokenId),
                },
              ]}
              key={token.tokenId}
            >
              <TableRow className="hover:bg-wash-raised">
                <TableCell className="py-1.5 font-mono text-sm">
                  {token.name ?? "Unnamed"}
                </TableCell>
                <TableCell className="py-1.5 text-center font-mono text-xs text-muted-foreground">
                  {token.prefix}…
                </TableCell>
                <TableCell className="hidden py-1.5 text-center text-sm text-muted-foreground sm:table-cell">
                  <DateTime value={token.createdAt} />
                </TableCell>
                <TableCell className="py-1.5 text-center">
                  <Badge size="chip" variant={token.isActive === false ? "secondary" : "success"}>
                    {token.isActive === false ? "Inactive" : "Active"}
                  </Badge>
                </TableCell>
              </TableRow>
            </TableRowMenu>
          ))}
        </TableBody>
      </Table>
      {tokenToDelete && (
        <ConfirmDialog
          confirmLabel="Delete key"
          description="This API key will stop working immediately."
          destructive
          onConfirm={() => deleteToken.mutate(tokenToDelete)}
          onOpenChange={(open) => {
            if (!open) setTokenToDelete(null);
          }}
          open
          title="Delete this API key?"
        />
      )}
    </div>
  );
}

function ProjectApiKeys({ projectId }: { projectId: string }) {
  const queryClient = useQueryClient();
  const [showCreateModal, setShowCreateModal] = useState(false);

  const handleCreated = () => {
    queryClient.invalidateQueries({ queryKey: ["tokens", projectId] });
  };

  return (
    <>
      <section aria-labelledby="api-keys-heading" className="space-y-4">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div>
            <h2 className={TITLE.section} id="api-keys-heading">
              API keys
            </h2>
            <p className={cn(PROSE, "mt-1 text-sm text-muted-foreground")}>
              {featureFlags.mcp ? (
                <>
                  The full key is shown once, at creation. Use it for the API and for MCP in any
                  coding agent (<code className="font-mono">/api/mcp/</code>).
                </>
              ) : (
                "The full key is shown once, at creation."
              )}
            </p>
          </div>
          <Button onClick={() => setShowCreateModal(true)} size="sm">
            <Icon.add />
            New API key
          </Button>
        </div>
        <ApiKeysList projectId={projectId} />
      </section>

      <CreateApiKeyDialog
        onCreated={handleCreated}
        onOpenChange={setShowCreateModal}
        open={showCreateModal}
        projectId={projectId}
      />
    </>
  );
}

const SELECTED_PROJECT_KEY = "__selectedProject";

function DeleteProjectCard({ projectId }: { projectId: string }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { projectId: activeProjectId } = useSearch({ from: "/_auth" });
  const { data: project } = useProjectQuery(projectId);

  const deleteMutation = useMutation({
    mutationFn: () => apiClient.projects.projectsDestroy({ id: projectId }),
    onError: (err: Error) => {
      toast.error(err.message || "Failed to delete project.");
    },
    onSuccess: () => {
      toast.success("Project deleted.");
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      if (localStore.get(SELECTED_PROJECT_KEY) === projectId) {
        localStore.remove(SELECTED_PROJECT_KEY);
      }
      if (activeProjectId === projectId) {
        navigate({ search: {}, to: "/projects" });
      } else {
        navigate({ to: "/projects" });
      }
    },
  });

  const projectName = project?.name ?? "this project";

  return (
    <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-3 rounded-md border border-border bg-card px-4 py-3">
      <div className="min-w-0 flex-1 space-y-0.5">
        <p className="text-sm">Delete project</p>
        <p className={`${PROSE} text-xs leading-snug text-muted-foreground`}>
          Permanently delete this project and all associated data (capabilities, datasets, traces,
          API keys).
        </p>
      </div>
      <ConfirmDialog
        confirmLabel="Delete project"
        description="This cannot be undone. All resources in this project will be removed permanently."
        destructive
        isPending={deleteMutation.isPending}
        onConfirm={() => deleteMutation.mutate()}
        title={`Delete ${projectName}?`}
        trigger={
          <Button
            className="shrink-0 text-destructive"
            disabled={deleteMutation.isPending}
            type="button"
            variant="secondary"
          >
            Delete project
          </Button>
        }
      />
    </div>
  );
}
