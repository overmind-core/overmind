import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, useBlocker } from "@tanstack/react-router";
import z from "zod";

import apiClient from "@/client";
import { AssistantChat } from "@/components/assistant/assistant-chat";
import { NotesAndSpend, ProposalCards } from "@/components/experiments/experiment-panel";
import {
  asFlow,
  attempts,
  type FlowDocument,
  isActive,
  latestSteps,
  newNodeId,
  removeNode,
  runLabel,
  STAGE_COLORS,
  STAGE_ICONS,
} from "@/components/experiments/flow";
import { FlowInterface } from "@/components/experiments/flow-interface";
import { RunFlow } from "@/components/experiments/run-flow";
import { StageCanvas } from "@/components/experiments/stage-canvas";
import { StageCard, StageReport } from "@/components/experiments/stage-card";
import { StageResults } from "@/components/experiments/stage-results";
import { StageSettings } from "@/components/experiments/stage-settings";
import { ExperimentTriggers } from "@/components/experiments/triggers";
import { VersionHistory } from "@/components/experiments/version-history";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ButtonGroup } from "@/components/ui/button-group";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { LoadingState } from "@/components/ui/spinner";
import { ChatPanel } from "@/components/workspace/chat-sidebar";
import { type AssistantStreamEvent, useAssistantThread } from "@/hooks/use-assistant-thread";
import { useEventStream } from "@/hooks/use-event-stream";
import {
  invalidateExperiment,
  setExperiment,
  useExperimentQuery,
  useExperimentRunQuery,
  useRunActionMutation,
  useStageCatalogQuery,
} from "@/hooks/use-experiments";
import { errorMessage } from "@/lib/notify";
import { projectIdSearchSchema } from "@/lib/schemas";
import { cn } from "@/lib/utils";
import type { ExperimentDetail, ExperimentRunSummary, PinnedDataset } from "@/openapi";

export const Route = createFileRoute("/_auth/experiments/$experimentId")({
  component: ExperimentPage,
  validateSearch: projectIdSearchSchema.extend({
    /** A stage's settings (`<id>`) or its results (`result:<id>`). */
    focus: z.string().optional(),
    run: z.string().optional(),
  }),
});

const sameFlow = (a: FlowDocument, b: FlowDocument) => JSON.stringify(a) === JSON.stringify(b);

/** What the chat offers to ask, from where the shown run stands. */
function chatSuggestions(run: ExperimentRunSummary | undefined) {
  if (!run) return ["Review this experiment plan and suggest the next step."];
  if (run.state === "running" || run.state === "stopping")
    return ["Summarize progress and flag anything that needs my input."];
  if (run.state === "completed")
    return ["Summarize the experiment outcome and suggest the next step."];
  return ["Explain what stopped this experiment and suggest the next step."];
}

function ExperimentPage() {
  const { experimentId } = Route.useParams();
  const { projectId } = Route.useSearch();
  const query = useExperimentQuery(experimentId);
  if (!query.data)
    return query.error ? (
      <Alert className="m-4" variant="destructive">
        {errorMessage(query.error)}
        <Button onClick={() => void query.refetch()} size="sm" variant="outline">
          Retry
        </Button>
      </Alert>
    ) : (
      <LoadingState fullPage label="Loading experiment" />
    );
  if (projectId && query.data.project !== projectId)
    return (
      <Alert className="m-4" variant="destructive">
        This experiment belongs to another project.
      </Alert>
    );
  return <ExperimentEditor detail={query.data} key={experimentId} />;
}

function ExperimentEditor({ detail }: { detail: ExperimentDetail }) {
  const qc = useQueryClient();
  const navigate = Route.useNavigate();
  const { focus, run: runParam } = Route.useSearch();
  const catalogQuery = useStageCatalogQuery();
  const catalog = useMemo(
    () => new Map((catalogQuery.data ?? []).map((kind) => [kind.kind, kind])),
    [catalogQuery.data]
  );
  const latestFlow = asFlow(detail.document);
  const [draft, setDraft] = useState<FlowDocument>(latestFlow);
  const [base, setBase] = useState(detail.version);
  const [history, setHistory] = useState<number | null>(null);
  const [historyDatasets, setHistoryDatasets] = useState<PinnedDataset[]>([]);
  const [invalid, setInvalid] = useState(false);
  const [error, setError] = useState("");
  const [reveal, setReveal] = useState<{ id: string; request: number }>();
  const [replacing, setReplacing] = useState(false);
  const shownFlow = useRef(latestFlow);
  const dirty = history === null && !sameFlow(draft, shownFlow.current);

  // A newer revision replaces a clean draft at once; a dirty one is told and keeps its edits.
  useEffect(() => {
    if (dirty || history !== null || detail.version === base) return;
    shownFlow.current = asFlow(detail.document);
    setDraft(shownFlow.current);
    setBase(detail.version);
  }, [detail.version, detail.document, dirty, history, base]);

  const assistant = useAssistantThread(detail.thread);
  const pinned = history === null ? detail.datasets : historyDatasets;
  const datasetFor = useCallback(
    (cell: unknown) => pinned.find((item) => item.cell === cell),
    [pinned]
  );
  const handleAssistant = assistant.handle;
  useEventStream<AssistantStreamEvent>(`/api/experiments/${detail.id}/stream/`, (event) => {
    if (event.type === "experiment" || event.type === "connected")
      invalidateExperiment(qc, detail.id);
    if (event.type.startsWith("assistant") || event.type === "connected") handleAssistant(event);
  });

  const selectedRun = detail.runList.find((run) => run.id === runParam);
  const latestRun = detail.runList[0];
  const shownRun =
    selectedRun ??
    (!dirty && history === null && latestRun?.revision === base ? latestRun : undefined);
  const runQuery = useExperimentRunQuery(shownRun?.id, isActive(shownRun));
  const run = runQuery.data?.id === shownRun?.id ? runQuery.data : undefined;
  // Every logged change moves the experiment's `updatedAt`: the run is read again with it, so
  // a burst of stage changes ends on the run's newest state.
  const refetchRun = runQuery.refetch;
  const changedAt = String(detail.updatedAt);
  // biome-ignore lint/correctness/useExhaustiveDependencies: changedAt is the signal to read again
  useEffect(() => {
    if (shownRun?.id) void refetchRun();
  }, [shownRun?.id, changedAt, refetchRun]);
  const steps = useMemo(() => latestSteps(run), [run]);
  const locked = !!selectedRun || history !== null;

  const saveRequest = useRef({ identity: "", key: "" });
  const save = useMutation({
    mutationFn: async () => {
      if (invalid)
        throw new Error("Fix invalid node settings before running or sending a message.");
      if (!dirty) return base;
      const sent = draft;
      const identity = JSON.stringify([base, draft]);
      if (saveRequest.current.identity !== identity)
        saveRequest.current = { identity, key: crypto.randomUUID() };
      const saved = await apiClient.experiments.experimentsReviseCreate({
        experimentReviseRequest: {
          document: draft,
          expectedVersion: base,
          requestKey: saveRequest.current.key,
        },
        id: detail.id,
      });
      const savedFlow = asFlow(saved.document);
      shownFlow.current = savedFlow;
      // Edits made while the save was in flight stay as unsaved changes on the new revision.
      setDraft((current) => (current === sent ? savedFlow : current));
      setBase(saved.version);
      setExperiment(qc, saved);
      return saved.version;
    },
    onError: (e) => setError(errorMessage(e)),
    onSuccess: () => setError(""),
  });
  const runAction = useRunActionMutation(detail.id);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [restoreTarget, setRestoreTarget] = useState<{ number: number; key: string } | null>(null);
  const revisions = useQuery({
    queryFn: () => apiClient.experiments.experimentsRevisionsList({ id: detail.id }),
    queryKey: ["experiment-revisions", detail.id, detail.version],
  });
  const restore = useMutation({
    mutationFn: (target: { number: number; key: string }) =>
      apiClient.experiments.experimentsRestoreCreate({
        experimentRestoreRequest: {
          expectedVersion: detail.version,
          requestKey: target.key,
          revision: target.number,
        },
        id: detail.id,
      }),
    onSuccess: (saved) => {
      const savedFlow = asFlow(saved.document);
      shownFlow.current = savedFlow;
      setDraft(savedFlow);
      setHistory(null);
      setHistoryDatasets([]);
      setBase(saved.version);
      setExperiment(qc, saved);
      setRestoreTarget(null);
    },
  });

  const load = (flow: FlowDocument, revision: number | null, datasets: PinnedDataset[] = []) => {
    shownFlow.current = flow;
    setDraft(flow);
    setHistory(revision);
    setHistoryDatasets(datasets);
    setBase(revision ?? detail.version);
    setInvalid(false);
    setError("");
  };
  const loading = useRef(0);
  /** False when the revision failed to load or a later request replaced this one. */
  const loadRevision = async (number: number | null) => {
    const request = ++loading.current;
    if (number === null) {
      load(asFlow(detail.document), null);
      return true;
    }
    try {
      const found = await qc.fetchQuery({
        queryFn: () =>
          apiClient.experiments.experimentsRetrieve({ id: detail.id, revision: number }),
        queryKey: ["experiment", detail.id, number],
      });
      if (request !== loading.current) return false;
      load(asFlow(found.document), number, found.datasets);
      return true;
    } catch (e) {
      if (request === loading.current) setError(errorMessage(e));
      return false;
    }
  };
  // The URL names the run only once its revision is shown.
  const selectRun = async (id: string | null) => {
    const picked = detail.runList.find((item) => item.id === id);
    if (
      !(await loadRevision(picked && picked.revision !== detail.version ? picked.revision : null))
    )
      return;
    void navigate({
      search: (previous) => ({ ...previous, focus: undefined, run: id ?? undefined }),
    });
  };
  const setFocus = useCallback(
    (id?: string) => void navigate({ search: (previous) => ({ ...previous, focus: id }) }),
    [navigate]
  );
  const select = useCallback(
    (id: string) => setReveal((old) => ({ id, request: (old?.request ?? 0) + 1 })),
    []
  );

  const blocker = useBlocker({
    enableBeforeUnload: dirty || invalid,
    shouldBlockFn: ({ current, next }) =>
      (dirty || invalid) &&
      (current.pathname !== next.pathname ||
        (current.search as Record<string, unknown>).projectId !==
          (next.search as Record<string, unknown>).projectId ||
        (current.search as Record<string, unknown>).run !==
          (next.search as Record<string, unknown>).run),
    withResolver: true,
  });

  const focusedId = focus?.replace(/^result:/, "");
  const focusedNode = draft.nodes.find((node) => node.id === focusedId);
  const resultFocus = focus?.startsWith("result:") ?? false;

  const renderStage = useCallback(
    (id: string) => {
      const node = draft.nodes.find((item) => item.id === id);
      if (!node) return null;
      return (
        <StageCard
          catalog={catalog}
          dataset={datasetFor(node.settings.cell)}
          flow={draft}
          inRun={!!run}
          locked={locked}
          node={node}
          onResults={() => setFocus(`result:${id}`)}
          onSelect={select}
          onSettings={() => setFocus(id)}
          selected={focusedId === id}
          step={steps.get(id)}
          tries={attempts(run, id)}
        />
      );
    },
    [draft, catalog, locked, steps, run, focusedId, select, setFocus, datasetFor]
  );
  const renderBelow = useCallback(
    (id: string) => {
      const node = draft.nodes.find((item) => item.id === id);
      return node ? (
        <StageReport
          node={node}
          onInspect={() => setFocus(`result:${id}`)}
          projectId={detail.project}
          step={steps.get(id)}
        />
      ) : null;
    },
    [draft, steps, detail.project, setFocus]
  );
  const addStage = (kind: string) => {
    const label = catalog.get(kind)?.label ?? kind;
    const id = newNodeId(draft, kind);
    setDraft({
      ...draft,
      nodes: [...draft.nodes, { id, inputs: {}, kind, notes: "", settings: {}, title: label }],
    });
    setFocus(id);
  };
  const groups = [...new Set((catalogQuery.data ?? []).map((kind) => kind.group))];
  // Attached data joins the flow as Data stages, saved before the message goes.
  const attach = async (attached: { cell: string; name: string }[]) => {
    const present = new Set(
      draft.nodes.filter((node) => node.kind === "data").map((node) => node.settings.cell)
    );
    const added = attached.filter((item) => !present.has(item.cell));
    if (!added.length) return;
    let next = draft;
    for (const item of added)
      next = {
        ...next,
        nodes: [
          ...next.nodes,
          {
            id: newNodeId(next, "data"),
            inputs: {},
            kind: "data",
            notes: "",
            settings: { cell: item.cell },
            title: item.name,
          },
        ],
      };
    const saved = await apiClient.experiments.experimentsReviseCreate({
      experimentReviseRequest: {
        document: next,
        expectedVersion: base,
        requestKey: crypto.randomUUID(),
      },
      id: detail.id,
    });
    const savedFlow = asFlow(saved.document);
    shownFlow.current = savedFlow;
    setDraft(savedFlow);
    setBase(saved.version);
    setExperiment(qc, saved);
  };

  return (
    <div className="absolute inset-0 flex overflow-clip">
      <div className="relative flex min-w-0 flex-1 flex-col">
        {error && (
          <Alert className="m-3 mb-0" variant="destructive">
            {error}
          </Alert>
        )}
        {dirty && detail.version !== base && (
          <Alert className="m-3 mb-0" variant="warning">
            A newer revision is available. Your edits are retained.
            <Button onClick={() => setReplacing(true)} size="sm" variant="secondary">
              Load latest
            </Button>
          </Alert>
        )}
        <div className="relative flex min-h-0 flex-1">
          <ProposalCards
            detail={detail}
            onDenied={(text) =>
              assistant.send.mutate({ cells: [], requestKey: crypto.randomUUID(), text })
            }
          />
          {draft.nodes.length ? (
            <StageCanvas
              below={renderBelow}
              flow={draft}
              onView={() => {}}
              render={renderStage}
              reveal={reveal}
            />
          ) : (
            <EmptyState
              className="m-auto"
              description="Ask the experiment's agent to build the flow, or add a stage from the options."
              icon={Icon.ai}
              title="No stages yet"
            />
          )}
        </div>
        <div
          className="absolute top-3 right-12 z-10 flex items-center gap-2"
          hidden={!!focusedNode}
        >
          <NotesAndSpend detail={detail} />
          <ButtonGroup aria-label="Experiment canvas actions">
            <RunFlow
              disabled={save.isPending || invalid || !draft.nodes.length}
              experimentId={detail.id}
              flow={draft}
              onStarted={(started) => {
                invalidateExperiment(qc, detail.id);
                void navigate({
                  search: (previous) => ({ ...previous, focus: undefined, run: started.id }),
                });
              }}
              previous={detail.runList.find(
                (item) => item.state === "completed" || item.state === "unmet"
              )}
              save={async () =>
                selectedRun ? selectedRun.revision : (history ?? (await save.mutateAsync()))
              }
            />
            {shownRun && isActive(shownRun) && (
              <Button
                disabled={runAction.isPending || shownRun.state === "stopping"}
                onClick={() => runAction.mutate({ action: "stop", run: shownRun.id })}
                size="sm"
                variant="outline"
              >
                <Icon.stop />
                {shownRun.state === "stopping" ? "Stopping…" : "Stop run"}
              </Button>
            )}
            <ExperimentTriggers
              disabled={history !== null}
              experimentId={detail.id}
              projectId={detail.project}
              triggers={detail.triggers}
            />
            <Popover onOpenChange={setHistoryOpen} open={historyOpen}>
              <PopoverTrigger asChild>
                <Button
                  aria-label={`Version history, viewing version ${history ?? detail.version}`}
                  size="sm"
                  variant="outline"
                >
                  <Icon.history />v{history ?? detail.version}
                  <Icon.chevronDown />
                </Button>
              </PopoverTrigger>
              <PopoverContent
                align="end"
                className="flex max-h-(--radix-popover-content-available-height) w-[580px] max-w-[calc(100vw-1.5rem)] flex-col overflow-y-auto p-4"
              >
                <VersionHistory
                  disabled={dirty || invalid || save.isPending || !!selectedRun}
                  live={detail.version}
                  onRestore={(number) => {
                    restore.reset();
                    setRestoreTarget({ key: crypto.randomUUID(), number });
                  }}
                  onSelect={(number) =>
                    void loadRevision(number === detail.version ? null : number)
                  }
                  revisions={revisions.data ?? []}
                  selected={history}
                />
              </PopoverContent>
            </Popover>
          </ButtonGroup>
          <Popover>
            <PopoverTrigger asChild>
              <Button aria-label="Experiment options" size="icon-sm" variant="outline">
                <Icon.settings />
              </Button>
            </PopoverTrigger>
            <PopoverContent align="end" className="flex w-80 flex-col gap-3 p-3">
              {locked && (
                <p className="text-xs text-muted-foreground">
                  {selectedRun
                    ? `Run ${selectedRun.number} · ${runLabel(selectedRun)}`
                    : `Revision ${history}`}{" "}
                  · Read only
                </p>
              )}
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  disabled={locked || !dirty || save.isPending}
                  onClick={() => save.mutate()}
                  size="sm"
                  variant="secondary"
                >
                  {save.isPending ? "Saving…" : "Save"}
                </Button>
                {shownRun && ["unmet", "stopped"].includes(shownRun.state) && (
                  <Button
                    disabled={runAction.isPending}
                    onClick={() => runAction.mutate({ action: "retry", run: shownRun.id })}
                    size="sm"
                    variant="outline"
                  >
                    <Icon.refresh />
                    Retry failed
                  </Button>
                )}
                {dirty && <Badge variant="warning">Unsaved</Badge>}
              </div>
              {runAction.error && (
                <Alert variant="destructive">{errorMessage(runAction.error)}</Alert>
              )}
              <Button
                disabled={dirty || invalid || !locked}
                onClick={() => void selectRun(null)}
                size="sm"
                variant={selectedRun ? "ghost" : "secondary"}
              >
                Return to latest
              </Button>
              <select
                aria-label="Inspect run"
                className="h-8 rounded-sm border border-border bg-card px-2 text-xs"
                disabled={dirty || invalid}
                onChange={(event) => void selectRun(event.target.value || null)}
                value={selectedRun?.id ?? ""}
              >
                <option value="">Inspect a run</option>
                {detail.runList.map((item) => (
                  <option key={item.id} value={item.id}>
                    r{item.revision} · {new Date(item.createdAt).toLocaleString()} ·{" "}
                    {runLabel(item)}
                  </option>
                ))}
              </select>
              <select
                aria-label="Add a stage"
                className="h-8 rounded-sm border border-border bg-card px-2 text-xs"
                disabled={locked}
                onChange={(event) => {
                  if (event.target.value) addStage(event.target.value);
                  event.target.value = "";
                }}
                value=""
              >
                <option value="">Add a stage</option>
                {groups.map((group) => (
                  <optgroup key={group} label={group}>
                    {(catalogQuery.data ?? [])
                      .filter((kind) => kind.group === group)
                      .map((kind) => (
                        <option key={kind.kind} value={kind.kind}>
                          {kind.label}
                        </option>
                      ))}
                  </optgroup>
                ))}
              </select>
              <div className="flex flex-wrap gap-1">
                <FlowInterface
                  catalog={catalog}
                  disabled={locked}
                  flow={() => draft}
                  onChange={setDraft}
                />
              </div>
            </PopoverContent>
          </Popover>
        </div>
        <Dialog
          onOpenChange={(open) => {
            if (!open) setFocus();
          }}
          open={!!focusedNode}
        >
          <DialogContent
            aria-describedby={undefined}
            showCloseButton={false}
            size={resultFocus ? "wizard" : "sm"}
          >
            <DialogTitle className="sr-only">{focusedNode?.title ?? "Step settings"}</DialogTitle>
            {focusedNode &&
              (resultFocus ? (
                <StageResults
                  kind={catalog.get(focusedNode.kind)}
                  node={focusedNode}
                  onClose={() => setFocus()}
                  projectId={detail.project}
                  run={run}
                />
              ) : (
                <StageSettings
                  catalog={catalog}
                  datasets={pinned}
                  error={error}
                  flow={draft}
                  key={focusedNode.id}
                  locked={locked}
                  node={focusedNode}
                  onClose={() => setFocus()}
                  onDelete={() => {
                    setDraft(removeNode(draft, focusedNode.id));
                    setFocus();
                  }}
                  onFlowChange={setDraft}
                  onInvalidChange={setInvalid}
                  onSave={() => save.mutate()}
                  projectId={detail.project}
                  saved={!dirty}
                  saving={save.isPending}
                />
              ))}
          </DialogContent>
        </Dialog>
        <ChatPanel>
          <AssistantChat
            assistant={assistant}
            label="Experiment chat"
            nodes={draft.nodes.map((node) => {
              const Glyph = STAGE_ICONS[node.kind] ?? Icon.code;
              const group = catalog.get(node.kind)?.group ?? "";
              return {
                group: "Steps",
                href: `#node=${encodeURIComponent(node.id)}`,
                icon: (
                  <Glyph
                    className={cn(
                      "size-4 shrink-0",
                      STAGE_COLORS[group] ?? "text-muted-foreground"
                    )}
                  />
                ),
                id: node.id,
                label: node.title,
              };
            })}
            onAttach={invalid ? undefined : attach}
            onNode={select}
            projectId={detail.project}
            readOnly={locked ? "Return to the latest revision to send a message" : undefined}
            suggestions={chatSuggestions(shownRun)}
          />
        </ChatPanel>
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
          title={`Restore version ${restoreTarget.number}?`}
        />
      )}
      <ConfirmDialog
        confirmLabel="Load latest"
        description={`Revision ${detail.version} replaces this draft.`}
        onConfirm={() => {
          setReplacing(false);
          load(asFlow(detail.document), null);
        }}
        onOpenChange={setReplacing}
        open={replacing}
        title="Discard unsaved changes?"
      />
      <ConfirmDialog
        confirmLabel="Discard and leave"
        description="The last saved revision stays as it is."
        onConfirm={() => {
          setDraft(shownFlow.current);
          setInvalid(false);
          blocker.proceed?.();
        }}
        onOpenChange={(open) => {
          if (!open) blocker.reset?.();
        }}
        open={blocker.status === "blocked"}
        title="Discard unsaved changes?"
      />
    </div>
  );
}
