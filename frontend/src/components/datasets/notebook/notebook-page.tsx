import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";

import { NotebookControls } from "@/components/datasets/notebook/canvas-controls";
import { NotebookCell, type UsePurpose } from "@/components/datasets/notebook/cell";
import { CellFlow } from "@/components/datasets/notebook/cell-flow";
import { useCellMotion } from "@/components/datasets/notebook/cell-motion";
import { outputNodes, partitionLabels } from "@/components/datasets/notebook/output";
import { ContaminationReport } from "@/components/datasets/notebook/preparation";
import { PreparationActions } from "@/components/datasets/notebook/preparation-actions";
import {
  extractionStatus,
  SourceDetails,
  SourceLanding,
} from "@/components/datasets/notebook/source";
import { WorkshopAgent } from "@/components/datasets/workshop-agent";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { LoadingState } from "@/components/ui/spinner";
import { WorkspaceChatPanel } from "@/components/workspace/workspace-chat-panel";
import {
  activeCellOf,
  type DatasetEvent,
  datasetDisplayName,
  downloadExport,
  intentOf,
  invalidateDataset,
  isBusy,
  rankOf,
  useCancelDatasetMutation,
  useDatasetEvents,
  useDatasetPreparationQuery,
  useDatasetQuery,
  useDatasetWorkbenchQuery,
  usePatchDatasetMutation,
  useResumeDatasetImportMutation,
} from "@/hooks/use-datasets";
import { useProjectCapabilitiesQuery } from "@/hooks/use-evaluations";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { usePersistedState } from "@/hooks/use-persisted-state";
import { notify } from "@/lib/notify";
import type { Cell } from "@/openapi";

export function DatasetNotebook({
  datasetId,
  projectId,
  cellParam,
}: {
  datasetId: string;
  projectId: string;
  cellParam?: string;
}) {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const guard = useGuestGate();
  const datasetQuery = useDatasetQuery(datasetId);
  const dataset = datasetQuery.data;
  const workbenchQuery = useDatasetWorkbenchQuery(datasetId);
  const preparationQuery = useDatasetPreparationQuery(
    datasetId,
    cellParam,
    dataset?.updatedAt?.getTime()
  );
  const capabilitiesQuery = useProjectCapabilitiesQuery(projectId);
  const capabilities = capabilitiesQuery.data?.results ?? [];

  const patch = usePatchDatasetMutation(datasetId);
  const cancel = useCancelDatasetMutation(datasetId);
  const resumeImport = useResumeDatasetImportMutation(datasetId);

  const [showMinimap, setShowMinimap] = usePersistedState("workshopFlow:showMinimap", false);
  const [selectedId, setSelectedId] = useState<string | null>(cellParam ?? null);
  const [focus, setFocus] = useState<{ id: string; request: number; offset?: number } | null>(
    cellParam ? { id: cellParam, request: 0 } : null
  );
  const refreshTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(
    () => () => {
      if (refreshTimer.current) clearTimeout(refreshTimer.current);
      refreshTimer.current = null;
    },
    []
  );

  const refresh = useCallback(() => {
    if (refreshTimer.current) return;
    refreshTimer.current = setTimeout(() => {
      refreshTimer.current = null;
      invalidateDataset(qc, datasetId);
    }, 250);
  }, [qc, datasetId]);

  useDatasetEvents(datasetId, (event: DatasetEvent, meta) => {
    // Detail polling picks up landing counters; immutable cells do not change per page.
    if (event.type === "land_progress") return;
    if (meta.live || event.type === "replay.done") refresh();
  });

  const nodes = preparationQuery.data?.nodes;
  const cells = useMemo(() => nodes?.map((node) => node.cell) ?? [], [nodes]);
  const active = activeCellOf(dataset);
  const outputs = outputNodes(nodes ?? [], active?.id);
  const edges = useMemo(
    () =>
      (preparationQuery.data?.edges ?? []).map((edge) => ({
        ...edge,
        id: `${edge.source}:${edge.target}`,
        style: { stroke: "var(--muted-foreground)", strokeWidth: 1.5 },
        type: "cell",
      })),
    [preparationQuery.data]
  );
  const visibleIds = useMemo(() => new Set(cells.map((cell) => cell.id)), [cells]);
  const { motions, complete } = useCellMotion(nodes ? cells : undefined, visibleIds);
  const canResumeImport = dataset?.operation?.source_import?.can_resume === true;
  const busy = isBusy(dataset) && !canResumeImport;
  const loadingSource = dataset?.state === "landing" && !canResumeImport && cells.length === 0;
  const loadingCell = useMemo(
    () =>
      loadingSource
        ? {
            content: (
              <SourceLanding
                brief=""
                busy
                datasetId={datasetId}
                landing
                landingStatus={extractionStatus(dataset?.sourceSpec)}
              />
            ),
            id: `source-loading:${datasetId}`,
            title: "Source",
          }
        : undefined,
    [loadingSource, datasetId, dataset?.sourceSpec]
  );
  const editable = !!dataset && !busy;
  const intent = intentOf(dataset);

  const scrollTo = useCallback((id: string, offset = 0) => {
    setSelectedId(id);
    setFocus((previous) => ({ id, offset, request: (previous?.request ?? 0) + 1 }));
  }, []);
  useEffect(() => {
    const id = cellParam;
    if (id) scrollTo(id);
  }, [cellParam, scrollTo]);

  const handOff = useCallback(
    (purpose: UsePurpose, owner: string) => {
      const capabilityId = dataset?.capability ?? undefined;
      if (purpose === "train") {
        void navigate({
          search: { capabilityId, datasetId: owner, projectId, train: true },
          to: "/training",
        });
      } else {
        void navigate({
          search: { capabilityId, evalDatasetId: owner, projectId, train: true },
          to: "/training",
        });
      }
    },
    [dataset?.capability, navigate, projectId]
  );

  const chatPanel = (
    <WorkspaceChatPanel>
      <WorkshopAgent
        cells={cells}
        datasetId={datasetId}
        fullScreen
        key={datasetId}
        onSelectCell={scrollTo}
        projectId={projectId}
        selectedCell={selectedId}
      />
    </WorkspaceChatPanel>
  );

  if (datasetQuery.isPending) {
    return (
      <div className="relative flex h-full min-h-0 flex-col">
        {chatPanel}
        <LoadingState fullPage label="Loading dataset" />
      </div>
    );
  }
  if (!dataset) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2 text-sm text-muted-foreground">
        {chatPanel}
        {datasetQuery.isError ? "Dataset could not be loaded." : "This dataset no longer exists."}
        {datasetQuery.isError && (
          <Button onClick={() => void datasetQuery.refetch()} size="sm" variant="secondary">
            Retry
          </Button>
        )}
        <Button asChild size="sm" variant="secondary">
          <Link search={{ projectId }} to="/datasets">
            All datasets
          </Link>
        </Button>
      </div>
    );
  }

  const rank = rankOf(dataset);
  const capabilityChoices = [
    ...rank.map((r) => ({ id: r.capability_id, name: r.name, score: r.score })),
    ...capabilities.map((c) => ({ id: c.id, name: c.name })),
  ].filter((c, i, all) => all.findIndex((o) => o.id === c.id) === i);

  const latestRun = workbenchQuery.data?.runs[0];
  const repairSource = latestRun?.state === "failed" ? latestRun.sourceCell : undefined;
  const actionCellId = cells.some((cell) => cell.id === repairSource) ? repairSource : active?.id;
  const preparationControls = (cell?: Cell) =>
    !busy ? (
      <div className="nodrag nopan pointer-events-auto">
        <PreparationActions cell={cell} dataset={dataset} run={latestRun}>
          {dataset.operation?.source_import?.can_resume === true && (
            <Button
              disabled={resumeImport.isPending}
              onClick={guard(() => resumeImport.mutate())}
              size="sm"
              variant="secondary"
            >
              Resume import
            </Button>
          )}
        </PreparationActions>
      </div>
    ) : undefined;

  const renderCell = (cell: Cell) => {
    const node = nodes?.find((node) => node.cell.id === cell.id);
    const owner = node?.dataset ?? datasetId;
    const local = owner === datasetId;
    return (
      <div>
        {node && (node.role || !local) && (
          <div className="mb-2 text-sm text-muted-foreground">
            <Link params={{ datasetId: owner }} search={{ projectId }} to="/datasets/$datasetId">
              {partitionLabels[node.role] || node.role || node.datasetName}
            </Link>
          </div>
        )}
        <NotebookCell
          actions={{
            onCapability: guard((id: string | null) => patch.mutate({ capability: id })),
            onExport: (fmt) =>
              void downloadExport(
                owner,
                cell.id,
                fmt,
                `${datasetDisplayName(dataset)}-${cell.version || "source"}`
              ).catch((e) => notify.error(e, "Export failed")),
            onIntent: guard((next: "train" | "eval") => patch.mutate({ intent: next })),
            onUse: guard((purpose) => handOff(purpose, owner)),
          }}
          active={outputs.some((output) => output.cell.id === cell.id)}
          capabilities={capabilityChoices}
          capabilityName={dataset.capabilityName ?? ""}
          cell={cell}
          datasetId={owner}
          editable={editable && local}
          intent={node?.intent ?? intent}
          key={cell.id}
          onSelect={() => setSelectedId(cell.id)}
          preparationActions={cell.id === actionCellId ? preparationControls(cell) : undefined}
          roleLabel={partitionLabels[node?.role ?? ""] || node?.role}
          selected={cell.id === selectedId}
          sourceDetails={
            local ? (
              <SourceDetails
                datasetId={datasetId}
                kind={dataset.sourceKind}
                projectId={projectId}
                spec={dataset.sourceSpec}
              />
            ) : undefined
          }
        />
      </div>
    );
  };

  return (
    <div className="relative flex h-full min-h-0 flex-col">
      {chatPanel}
      <div className="pointer-events-none absolute right-12 bottom-18 left-3 z-10 max-h-48 max-w-xl overflow-y-auto">
        <div className="pointer-events-auto space-y-2 rounded-sm bg-card">
          {busy && !loadingSource && (
            <div className="flex items-center justify-between gap-3 rounded-sm border border-border px-3 py-2 text-xs">
              <span>Workshop operation running</span>
              <Button
                disabled={cancel.isPending}
                onClick={() => cancel.mutate()}
                size="sm"
                variant="secondary"
              >
                Stop operation
              </Button>
            </div>
          )}
          <ContaminationReport spec={dataset.sourceSpec} />
          {workbenchQuery.isError && (
            <Alert variant="destructive">
              <div className="flex flex-wrap items-center gap-2">
                Preparation status could not be loaded.
                <Button onClick={() => void workbenchQuery.refetch()} size="sm" variant="secondary">
                  Retry status
                </Button>
              </div>
            </Alert>
          )}

          {preparationQuery.isError && preparationQuery.data && (
            <p className="px-4 text-sm text-muted-foreground" role="alert">
              Preparation could not be loaded.
              <Button onClick={() => void preparationQuery.refetch()} size="sm" variant="secondary">
                Retry
              </Button>
            </p>
          )}
        </div>
      </div>
      <div className="relative flex min-h-0 flex-1 flex-col">
        {!loadingSource && (
          <NotebookControls
            onToggleMinimap={cells.length ? () => setShowMinimap(!showMinimap) : undefined}
            showMinimap={showMinimap}
          />
        )}
        {loadingSource && loadingCell ? (
          <CellFlow
            cells={[]}
            edges={[]}
            focus={null}
            motions={motions}
            onMotionComplete={complete}
            placeholder={loadingCell}
            renderCell={renderCell}
            showMinimap={false}
            storageKey={`workshop-flow:loading:${projectId}:${datasetId}`}
          />
        ) : preparationQuery.isPending ? (
          <LoadingState fullPage label="Loading preparation" />
        ) : preparationQuery.isError && !preparationQuery.data ? (
          <EmptyState
            action={
              <Button onClick={() => void preparationQuery.refetch()} size="sm" variant="secondary">
                Retry
              </Button>
            }
            title="Dataset contents could not be loaded"
          />
        ) : cells.length === 0 ? (
          <div className="overflow-y-auto scroll-fade-y pr-10">
            <SourceLanding
              actions={preparationControls()}
              brief={dataset.brief ?? ""}
              busy={busy}
              datasetId={datasetId}
              landing={dataset.state === "landing" && !canResumeImport}
              landingStatus={extractionStatus(dataset.sourceSpec)}
            />
          </div>
        ) : (
          <CellFlow
            cells={cells}
            edges={edges}
            focus={focus}
            motions={motions}
            onMotionComplete={complete}
            renderCell={renderCell}
            showMinimap={showMinimap}
            storageKey={`workshop-flow:layers:${projectId}:${datasetId}`}
          />
        )}
      </div>
    </div>
  );
}
