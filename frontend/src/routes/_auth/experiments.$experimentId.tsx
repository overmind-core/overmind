import { lazy, Suspense, useEffect, useRef, useState } from "react";

import { hashKey, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, useBlocker, useNavigate } from "@tanstack/react-router";
import z from "zod";

import apiClient from "@/client";
import { EventTriggerPanel } from "@/components/ai-components/event-trigger";
import { ExperimentAgent } from "@/components/research/agent";
import type { CanvasHandle, CanvasViewport } from "@/components/research/canvas";
import { openDatasetActivityTabs } from "@/components/research/dataset-activity-tabs";
import {
  currentRun,
  type ExperimentDocument,
  type ExperimentRecord,
  type ExperimentRevision,
} from "@/components/research/document";
import { ExperimentMonitor } from "@/components/research/experiment-monitor";
import { ExperimentSidePanel } from "@/components/research/experiment-side-panel";
import { IntegrationTriggers } from "@/components/research/integration-trigger";
import { RunFlow } from "@/components/research/run-flow";
import { RunNotification } from "@/components/research/run-notification";
import { VersionHistory } from "@/components/research/version-history";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { ButtonGroup } from "@/components/ui/button-group";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Icon } from "@/components/ui/icons";
import { PageShell } from "@/components/ui/page-shell";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { LoadingState } from "@/components/ui/spinner";
import { WorkspaceChatPanel } from "@/components/workspace/workspace-chat-panel";
import { useAuthContext } from "@/contexts/auth-context";
import { useExperimentConversation } from "@/hooks/use-experiment-conversation";
import { errorMessage } from "@/lib/notify";
import { projectIdSearchSchema } from "@/lib/schemas";
import { retainWorkspaceTab, workspaceTabDestination } from "@/lib/workspace-navigation";
import type { ExperimentSource, WorkshopMessage } from "@/openapi";

const ExperimentCanvas = lazy(() =>
  import("@/components/research/canvas").then((m) => ({ default: m.ExperimentCanvas }))
);
export const Route = createFileRoute("/_auth/experiments/$experimentId")({
  component: ExperimentPage,
  search: { middlewares: [retainWorkspaceTab("/experiments")] },
  validateSearch: projectIdSearchSchema.extend({
    focus: z.string().optional(),
    run: z.string().optional(),
  }),
});
function ExperimentPage() {
  const { experimentId } = Route.useParams();
  const { projectId } = Route.useSearch();
  const stream = useExperimentConversation(experimentId);
  const { user } = useAuthContext();
  const navigate = useNavigate();
  const query = useQuery({
    queryFn: () => apiClient.researchExperiments.researchExperimentsRetrieve({ id: experimentId }),
    queryKey: ["research-experiment", experimentId],
    refetchInterval: 4000,
  });
  useEffect(() => {
    if (!query.data || (projectId && query.data.project !== projectId)) return;
    const tab = openDatasetActivityTabs(
      stream.messages ?? query.data.messages,
      query.data.project,
      user?.id
    );
    if (tab) void navigate(workspaceTabDestination(tab.href));
  }, [stream.messages, query.data, projectId, user?.id, navigate]);
  if (!query.data)
    return query.error ? (
      <Alert variant="destructive">
        {errorMessage(query.error)}
        <Button onClick={() => void query.refetch()} size="sm" variant="outline">
          Retry
        </Button>
      </Alert>
    ) : (
      <>
        <LoadingState fullPage label="Loading experiment" />
        <WorkspaceChatPanel>
          <LoadingState fullPage label="Loading monitoring" />
        </WorkspaceChatPanel>
      </>
    );
  if (projectId && query.data.project !== projectId)
    return <Alert variant="destructive">This experiment belongs to another project.</Alert>;
  return (
    <ExperimentEditor
      connectionError={query.error}
      key={experimentId}
      messages={stream.messages ?? query.data.messages}
      projectId={query.data.project}
      record={query.data.record as unknown as ExperimentRecord}
    />
  );
}
function ExperimentEditor({
  record,
  projectId,
  connectionError,
  messages,
}: {
  messages: WorkshopMessage[];
  record: ExperimentRecord;
  projectId: string;
  connectionError?: unknown;
}) {
  const client = useQueryClient();
  const navigate = Route.useNavigate();
  const { focus, run: runParam } = Route.useSearch();
  const focusStep = (id?: string) =>
    void navigate({ search: (previous) => ({ ...previous, focus: id }) });
  const canvas = useRef<CanvasHandle | null>(null);
  const saveRequest = useRef({ identity: "", key: "" });
  const [canvasSeed, setCanvasSeed] = useState({ document: record.document, generation: 0 });
  const viewport = useRef<CanvasViewport | undefined>(undefined);
  const [localVersion, setLocalVersion] = useState(record.version);
  const [dirty, setDirty] = useState(false);
  const [invalidDraft, setInvalidDraft] = useState(false);
  const [error, setError] = useState("");
  const [historyRevision, setHistoryRevision] = useState<number | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [restoreTarget, setRestoreTarget] = useState<{
    revision: ExperimentRevision;
    expectedVersion: number;
  } | null>(null);
  const selectedRunId = runParam ?? null;
  const setSelectedRunId = (id: string | null) =>
    void navigate({
      search: (previous) => ({ ...previous, focus: undefined, run: id ?? undefined }),
    });
  const selectedRun = record.runs.find((run) => run.id === selectedRunId);
  const loadedRun = useRef<string | null | undefined>(selectedRunId ? undefined : null);
  const latestRun = currentRun(record);
  const shownRun = selectedRun ?? latestRun;
  const flowRun =
    shownRun?.execution === "flow"
      ? shownRun
      : record.runs.find((run) => run.id === shownRun?.flow_run);
  const receipts = selectedRun?.nodes.length
    ? selectedRun.nodes
    : !dirty && historyRevision === null && flowRun?.current_revision === localVersion
      ? flowRun.nodes
      : [];
  useEffect(() => {
    if (
      dirty ||
      invalidDraft ||
      selectedRunId ||
      historyRevision !== null ||
      !canvas.current ||
      record.version === localVersion
    )
      return;
    if (
      canvasSeed.document.nodes.some((node) => !["data", "transform", "split"].includes(node.kind))
    )
      viewport.current = canvas.current.viewport();
    setCanvasSeed((seed) => ({ document: record.document, generation: seed.generation + 1 }));
    setLocalVersion(record.version);
  }, [
    record.version,
    record.document,
    localVersion,
    dirty,
    invalidDraft,
    historyRevision,
    canvasSeed.document,
    selectedRunId,
  ]);
  useEffect(() => {
    if (loadedRun.current === selectedRunId || dirty || (selectedRunId && !selectedRun)) return;
    loadedRun.current = selectedRunId;
    const document = selectedRun
      ? (selectedRun.document ??
        record.revisions.find((revision) => revision.number === selectedRun.current_revision)
          ?.document ??
        record.document)
      : record.document;
    setCanvasSeed((seed) => ({ document, generation: seed.generation + 1 }));
    setHistoryRevision(selectedRun?.current_revision ?? null);
    setLocalVersion(selectedRun?.current_revision ?? record.version);
  }, [selectedRunId, selectedRun, record.document, record.revisions, record.version, dirty]);
  const navigation = useBlocker({
    enableBeforeUnload: dirty || invalidDraft,
    shouldBlockFn: ({ current, next }) =>
      (dirty &&
        (current.pathname !== next.pathname ||
          (current.search as Record<string, unknown>).projectId !==
            (next.search as Record<string, unknown>).projectId ||
          (current.search as Record<string, unknown>).run !==
            (next.search as Record<string, unknown>).run)) ||
      (invalidDraft &&
        (current.pathname !== next.pathname ||
          (current.search as Record<string, unknown>).focus !==
            (next.search as Record<string, unknown>).focus ||
          (current.search as Record<string, unknown>).run !==
            (next.search as Record<string, unknown>).run)),
    withResolver: true,
  });
  const persist = (document: ExperimentDocument, expectedVersion: number, note = "") => {
    const identity = hashKey([expectedVersion, document, note]);
    if (saveRequest.current.identity !== identity)
      saveRequest.current = { identity, key: crypto.randomUUID() };
    return apiClient.researchExperiments.researchExperimentsReviseCreate({
      experimentRevisionInputRequest: {
        document,
        expectedVersion,
        note,
        requestKey: saveRequest.current.key,
      },
      id: record.id,
    });
  };
  const update = async () => {
    if (invalidDraft) throw new Error("Fix invalid node settings before saving");
    const document = canvas.current?.document();
    if (!document) throw new Error("The canvas is loading");
    if (!dirty && hashKey([document]) === hashKey([canvasSeed.document])) return localVersion;
    const saved = await persist(document, localVersion);
    try {
      setDirty(hashKey([canvas.current?.document()]) !== hashKey([document]));
    } catch {
      setDirty(true);
    }
    setLocalVersion(saved.version);
    setCanvasSeed((seed) => ({ ...seed, document: saved.record.document as ExperimentDocument }));
    client.setQueryData(["research-experiment", record.id], saved);
    return saved.version;
  };
  const save = useMutation({ mutationFn: update, onError: (e) => setError(errorMessage(e)) });
  const stop = useMutation({
    mutationFn: (run: string) =>
      apiClient.researchExperiments.researchExperimentsStopCreate({
        experimentStopInputRequest: { run },
        id: record.id,
      }),
    onError: (e) => setError(errorMessage(e)),
    onSuccess: (saved) => {
      setError("");
      client.setQueryData(["research-experiment", record.id], saved);
    },
  });
  const viewingSnapshot = !!selectedRun || historyRevision !== null;
  const load = (
    document: ExperimentDocument,
    version: number | null,
    liveVersion = record.version
  ) => {
    viewport.current = undefined;
    setCanvasSeed((seed) => ({ document, generation: seed.generation + 1 }));
    setHistoryRevision(version);
    setDirty(false);
    setLocalVersion(version ?? liveVersion);
  };
  const viewVersion = (revision: ExperimentRevision) => {
    if (selectedRunId) {
      loadedRun.current = null;
      setSelectedRunId(null);
    }
    load(revision.document, revision.number === record.version ? null : revision.number);
  };
  const restore = useMutation({
    mutationFn: ({ revision, expectedVersion }: NonNullable<typeof restoreTarget>) =>
      persist(revision.document, expectedVersion, `Restored version ${revision.number}`),
    onSuccess: (saved) => {
      const restored = saved.record as unknown as ExperimentRecord;
      if (selectedRunId) {
        loadedRun.current = null;
        setSelectedRunId(null);
      }
      load(restored.document, null, saved.version);
      setError("");
      client.setQueryData(["research-experiment", record.id], saved);
    },
  });
  const switchingDisabled = dirty || invalidDraft || save.isPending || restore.isPending;
  const locked = viewingSnapshot || save.isPending || restore.isPending;
  const attach = (sources: ExperimentSource[]) => {
    const current = canvas.current?.document();
    if (!current) return;
    const existing = new Set(
      current.nodes.filter((node) => node.kind === "data").map((node) => node.config.cell)
    );
    sources
      .filter((source) => !existing.has(source.id))
      .forEach((source, index) => {
        canvas.current?.add({
          config: {
            cell: source.id,
            dataset: source.dataset,
            fingerprint: source.fingerprint,
            version: source.version,
          },
          id: `data_${crypto.randomUUID().replaceAll("-", "")}`,
          kind: "data",
          notes: "",
          operation: null,
          position: { x: 80, y: 80 + (current.nodes.length + index) * 270 },
          title: source.name,
        });
      });
  };

  return (
    <PageShell className="absolute inset-0 overflow-clip" header={null} variant="full">
      <WorkspaceChatPanel>
        <ExperimentSidePanel
          activity={
            <ExperimentMonitor
              connectionError={connectionError}
              experiment={record}
              revision={localVersion}
              run={
                flowRun?.current_revision === localVersion
                  ? flowRun
                  : record.runs.find(
                      (run) => run.execution === "flow" && run.current_revision === localVersion
                    )
              }
            />
          }
          chat={
            <ExperimentAgent
              beforeSend={
                selectedRun?.execution === "flow" ? async () => record.version : save.mutateAsync
              }
              connectionError={connectionError}
              fullScreen
              messages={messages}
              onAttach={viewingSnapshot ? undefined : attach}
              onSelect={(id) => canvas.current?.select(id)}
              projectId={projectId}
              readOnly={viewingSnapshot && selectedRun?.execution !== "flow"}
              record={record}
            />
          }
        />
      </WorkspaceChatPanel>
      <div className="flex min-h-0 flex-1">
        <div className="relative flex min-w-0 flex-1 flex-col">
          {error && (
            <Alert className="m-3 mb-0" variant="destructive">
              {error}
            </Alert>
          )}
          {dirty && record.version !== localVersion && (
            <Alert className="m-3 mb-0" variant="warning">
              A newer revision is available. Your edits are retained.
              <Button onClick={() => load(record.document, null)} size="sm" variant="secondary">
                Load latest
              </Button>
            </Alert>
          )}
          <div
            className="relative flex min-h-0 flex-1"
            onPointerDownCapture={() => setHistoryOpen(false)}
          >
            <Suspense fallback={<LoadingState fullPage label="Loading canvas" />}>
              <ExperimentCanvas
                document={canvasSeed.document}
                focus={focus}
                key={canvasSeed.generation}
                locked={locked}
                onChange={() => {
                  try {
                    const draft = canvas.current?.document();
                    setDirty(!draft || hashKey([draft]) !== hashKey([record.document]));
                  } catch {
                    setDirty(true);
                  }
                }}
                onFocus={focusStep}
                onInvalidChange={setInvalidDraft}
                onReady={(handle) => {
                  canvas.current = handle;
                }}
                projectId={projectId}
                receipts={receipts}
                saveDraft={save.mutateAsync}
                saved={!dirty && !invalidDraft}
                scopes={receipts.length ? flowRun?.scopes : []}
                sourceReferences={record.source_references}
                viewport={viewport.current}
              />
            </Suspense>
          </div>
          <div className="absolute right-12 top-3 z-10 flex items-center gap-2" hidden={!!focus}>
            <RunNotification projectId={projectId} run={flowRun} />
            <ButtonGroup aria-label="Experiment canvas actions">
              <RunFlow
                disabled={save.isPending || invalidDraft || viewingSnapshot}
                document={canvasSeed.document}
                experiment={record.id}
                onStarted={(next, runId) => {
                  client.setQueryData(["research-experiment", record.id], {
                    messages,
                    project: projectId,
                    record: next,
                  });
                  const run = next.runs.find((item) => item.id === runId);
                  if (run) {
                    setSelectedRunId(run.id);
                    load(run.document ?? next.document, run.current_revision);
                  }
                  void client.invalidateQueries({ queryKey: ["research-experiment", record.id] });
                }}
                previous={flowRun}
                save={save.mutateAsync}
              />
              {flowRun && ["running", "blocked", "stopping"].includes(flowRun.state) && (
                <Button
                  disabled={stop.isPending || flowRun.state === "stopping"}
                  onClick={() => stop.mutate(flowRun.id)}
                  size="sm"
                  variant="outline"
                >
                  <Icon.stop />
                  {stop.isPending || flowRun.state === "stopping" ? "Stopping…" : "Stop run"}
                </Button>
              )}
              <Popover>
                <PopoverTrigger asChild>
                  <Button size="sm" variant="outline">
                    <Icon.zap />
                    Triggers
                  </Button>
                </PopoverTrigger>
                <EventTriggerPanel>
                  <IntegrationTriggers
                    disabled={dirty || invalidDraft || viewingSnapshot}
                    record={record}
                  />
                </EventTriggerPanel>
              </Popover>
              <Popover onOpenChange={setHistoryOpen} open={historyOpen}>
                <PopoverTrigger asChild>
                  <Button
                    aria-label={`Version history, viewing version ${localVersion}`}
                    size="sm"
                    variant="outline"
                  >
                    <Icon.history />v{localVersion}
                    <Icon.chevronDown />
                  </Button>
                </PopoverTrigger>
                <PopoverContent
                  align="end"
                  className="flex max-h-[var(--radix-popover-content-available-height)] w-[580px] max-w-[calc(100vw-1.5rem)] flex-col overflow-y-auto p-4"
                >
                  <VersionHistory
                    disabled={switchingDisabled}
                    live={record.version}
                    onRestore={(revision) => {
                      restore.reset();
                      setRestoreTarget({ expectedVersion: record.version, revision });
                    }}
                    onSelect={viewVersion}
                    revisions={record.revisions}
                    selected={localVersion}
                  />
                </PopoverContent>
              </Popover>
            </ButtonGroup>
          </div>
        </div>
      </div>
      {restoreTarget && (
        <ConfirmDialog
          confirmLabel="Restore version"
          description="This saves the selected flow as a new live version."
          error={restore.error}
          isPending={restore.isPending}
          keepOpenOnError
          onConfirm={async () => {
            await restore.mutateAsync(restoreTarget);
          }}
          onOpenChange={(open) => {
            if (!open) setRestoreTarget(null);
          }}
          open
          title={`Restore version ${restoreTarget.revision.number}?`}
        />
      )}
      <ConfirmDialog
        confirmLabel="Discard and leave"
        description="Your last saved revision remains available."
        onConfirm={() => {
          setDirty(false);
          setInvalidDraft(false);
          navigation.proceed?.();
        }}
        onOpenChange={(open) => {
          if (!open) navigation.reset?.();
        }}
        open={navigation.status === "blocked"}
        title="Discard unsaved changes?"
      />
    </PageShell>
  );
}
