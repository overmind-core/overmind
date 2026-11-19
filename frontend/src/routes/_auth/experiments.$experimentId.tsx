import { lazy, Suspense, useEffect, useRef, useState } from "react";

import { hashKey, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, useBlocker } from "@tanstack/react-router";

import apiClient from "@/client";
import { StepPicker } from "@/components/ai-components/step-picker";
import { ExperimentAgent } from "@/components/research/agent";
import type { CanvasHandle, CanvasViewport } from "@/components/research/canvas";
import {
  BLOCKS,
  type BlockKind,
  currentRun,
  type ExperimentDocument,
  type ExperimentRecord,
  runLabel,
} from "@/components/research/document";
import { FlowInterface } from "@/components/research/flow-interface";
import { RunFlow } from "@/components/research/run-flow";
import { SourcePicker } from "@/components/research/source-picker";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Icon } from "@/components/ui/icons";
import { PageShell } from "@/components/ui/page-shell";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { LoadingState } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { errorMessage } from "@/lib/notify";
import type { ExperimentSource, WorkshopMessage } from "@/openapi";

const ExperimentCanvas = lazy(() =>
  import("@/components/research/canvas").then((m) => ({ default: m.ExperimentCanvas }))
);
export const Route = createFileRoute("/_auth/experiments/$experimentId")({
  component: ExperimentPage,
});
function ExperimentPage() {
  const { experimentId } = Route.useParams();
  const { projectId } = Route.useSearch();
  const query = useQuery({
    queryFn: () => apiClient.researchExperiments.researchExperimentsRetrieve({ id: experimentId }),
    queryKey: ["research-experiment", experimentId],
    refetchInterval: 4000,
  });
  if (!query.data)
    return query.error ? (
      <Alert variant="destructive">
        {errorMessage(query.error)}
        <Button onClick={() => void query.refetch()} size="sm" variant="outline">
          Retry
        </Button>
      </Alert>
    ) : (
      <LoadingState fullPage label="Loading experiment" />
    );
  if (projectId && query.data.project !== projectId)
    return <Alert variant="destructive">This experiment belongs to another project.</Alert>;
  return (
    <ExperimentEditor
      connectionError={query.error}
      key={experimentId}
      messages={query.data.messages}
      projectId={query.data.project}
      record={query.data.record as unknown as ExperimentRecord}
    />
  );
}
function ExperimentEditor({
  record,
  projectId,
  messages,
  connectionError,
}: {
  record: ExperimentRecord;
  projectId: string;
  messages: WorkshopMessage[];
  connectionError?: unknown;
}) {
  const client = useQueryClient();
  const canvas = useRef<CanvasHandle | null>(null);
  const saveRequest = useRef({ identity: "", key: "" });
  const [canvasSeed, setCanvasSeed] = useState({ document: record.document, generation: 0 });
  const viewport = useRef<CanvasViewport | undefined>(undefined);
  const [localVersion, setLocalVersion] = useState(record.version);
  const [dirty, setDirty] = useState(false);
  const [error, setError] = useState("");
  const [pickerOpen, setPickerOpen] = useState(false);
  const [historyRevision, setHistoryRevision] = useState<number | null>(null);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const selectedRun = record.runs.find((run) => run.id === selectedRunId);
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
    historyRevision,
    canvasSeed.document,
    selectedRunId,
  ]);
  const navigation = useBlocker({
    enableBeforeUnload: dirty,
    shouldBlockFn: () => dirty,
    withResolver: true,
  });
  const update = async () => {
    const document = canvas.current?.document();
    if (!document) throw new Error("The canvas is loading");
    if (!dirty) return localVersion;
    const identity = JSON.stringify([localVersion, document]);
    if (saveRequest.current.identity !== identity)
      saveRequest.current = { identity, key: crypto.randomUUID() };
    const saved = await apiClient.researchExperiments.researchExperimentsReviseCreate({
      experimentRevisionInputRequest: {
        document,
        expectedVersion: localVersion,
        requestKey: saveRequest.current.key,
      },
      id: record.id,
    });
    setDirty(false);
    setLocalVersion(saved.version);
    client.setQueryData(["research-experiment", record.id], saved);
    return saved.version;
  };
  const save = useMutation({ mutationFn: update, onError: (e) => setError(errorMessage(e)) });
  const retryRequest = useRef({ key: "", run: "" });
  const retry = useMutation({
    mutationFn: async () => {
      if (!selectedRun) throw new Error("Select an incomplete run");
      if (retryRequest.current.run !== selectedRun.id)
        retryRequest.current = { key: crypto.randomUUID(), run: selectedRun.id };
      return apiClient.researchExperiments.researchExperimentsRetryCreate({
        experimentRetryInputRequest: { requestKey: retryRequest.current.key, run: selectedRun.id },
        id: record.id,
      });
    },
    onError: (e) => setError(errorMessage(e)),
    onSuccess: (result) => {
      retryRequest.current = { key: "", run: "" };
      setError("");
      client.setQueryData(["research-experiment", record.id], result);
    },
  });
  const locked = !!selectedRun || historyRevision !== null || save.isPending;
  const load = (document: ExperimentDocument, version: number | null) => {
    viewport.current = undefined;
    setCanvasSeed((seed) => ({ document, generation: seed.generation + 1 }));
    setHistoryRevision(version);
    setDirty(false);
    setLocalVersion(version ?? record.version);
  };
  const addData = (sources: ExperimentSource[]) => {
    for (const source of sources)
      canvas.current?.add({
        config: {
          cell: source.id,
          dataset: source.dataset,
          fingerprint: source.fingerprint,
          version: source.version,
        },
        id: `data_${crypto.randomUUID()}`,
        kind: "data",
        notes: "",
        operation: null,
        position: { x: 100, y: 100 + (canvas.current?.document().nodes.length ?? 0) * 60 },
        title: source.name,
      });
    setDirty(true);
  };
  return (
    <PageShell className="absolute inset-0 overflow-clip" header={null} variant="full">
      <div className="absolute right-3 top-3 z-10 flex max-w-[calc(100%-1.5rem)] flex-wrap items-center gap-1 rounded-sm border border-border bg-card p-1">
        <Badge aria-label="Flow phase" role="status" variant="neutral">
          {runLabel(shownRun)}
        </Badge>
        <Button
          disabled={dirty}
          onClick={() => {
            setSelectedRunId(null);
            load(record.document, null);
          }}
          size="sm"
          variant={selectedRun ? "ghost" : "secondary"}
        >
          Flow
        </Button>
        <select
          aria-label="Inspect run"
          className="h-8 max-w-56 rounded-sm border border-border bg-card px-2 text-xs"
          disabled={dirty}
          onChange={(event) => {
            const run = record.runs.find((item) => item.id === event.target.value);
            setSelectedRunId(run?.id ?? null);
            if (run)
              load(
                run.document ??
                  record.revisions.find((item) => item.number === run.current_revision)?.document ??
                  record.document,
                run.current_revision
              );
            else load(record.document, null);
          }}
          value={selectedRunId ?? ""}
        >
          <option value="">Inspect a run</option>
          {record.runs.map((run) => (
            <option key={run.id} value={run.id}>
              r{run.revision} · {new Date(run.created_at).toLocaleString()} · {runLabel(run)}
            </option>
          ))}
        </select>
        {dirty && <Badge variant="warning">Unsaved</Badge>}
        <select
          aria-label="Experiment revision"
          className="h-8 rounded-sm border border-border bg-card px-2 text-xs"
          disabled={dirty || !!selectedRun || save.isPending}
          onChange={(e) => {
            const revision = record.revisions.find((r) => r.number === Number(e.target.value));
            load(revision?.document ?? record.document, revision ? revision.number : null);
          }}
          value={historyRevision ?? "latest"}
        >
          <option value="latest">r{record.version} · Latest</option>
          {record.revisions.map((r) => (
            <option key={r.number} value={r.number}>
              r{r.number} · {new Date(r.created_at).toLocaleString()}
            </option>
          ))}
        </select>
        <Button
          disabled={locked || !dirty || save.isPending}
          onClick={() => {
            setError("");
            save.mutate();
          }}
          size="sm"
          variant="secondary"
        >
          {save.isPending ? "Saving…" : "Save"}
        </Button>
        {selectedRun?.execution === "flow" && selectedRun.state === "unmet" && (
          <Button
            disabled={retry.isPending}
            onClick={() => retry.mutate()}
            size="sm"
            variant="outline"
          >
            <Icon.refresh />
            {retry.isPending ? "Retrying…" : "Retry failed"}
          </Button>
        )}
        <RunFlow
          disabled={save.isPending}
          document={canvasSeed.document}
          experiment={record.id}
          onStarted={(next, runId) => {
            const run = next.runs.find((item) => item.id === runId);
            if (run) {
              setSelectedRunId(run.id);
              load(run.document ?? next.document, run.revision);
            }
            void client.invalidateQueries({ queryKey: ["research-experiment", record.id] });
          }}
          previous={
            selectedRun ??
            record.runs.find(
              (run) => run.execution === "flow" && ["completed", "unmet"].includes(run.state)
            )
          }
          save={selectedRun ? async () => selectedRun.revision : update}
        />
        <FlowInterface
          disabled={locked}
          document={() => canvas.current?.document() ?? canvasSeed.document}
          onChange={(document) => {
            viewport.current = canvas.current?.viewport();
            setCanvasSeed((seed) => ({ document, generation: seed.generation + 1 }));
            setDirty(true);
          }}
        />
      </div>
      <ExperimentAgent
        beforeSend={update}
        connectionError={connectionError}
        messages={
          (selectedRunId ?? latestRun?.id)
            ? messages.filter(
                (message) =>
                  message.id.startsWith(`${selectedRunId ?? latestRun?.id}:`) ||
                  message.id === `${record.id}:request`
              )
            : messages
        }
        onSelect={(id) => canvas.current?.select(id)}
        readOnly={historyRevision !== null || !!selectedRun}
        record={record}
        runId={selectedRunId ?? undefined}
      />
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
          {historyRevision !== null && (
            <div className="flex items-center gap-2 border-b border-border bg-muted px-4 py-2 text-xs text-muted-foreground">
              {selectedRun
                ? `Run · ${selectedRun.state}`
                : `Revision ${historyRevision} · Read only`}
              <Button
                onClick={() => {
                  setSelectedRunId(null);
                  load(record.document, null);
                }}
                size="sm"
                variant="outline"
              >
                Return to latest
              </Button>
            </div>
          )}
          <Suspense fallback={<LoadingState fullPage label="Loading canvas" />}>
            <ExperimentCanvas
              document={canvasSeed.document}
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
              onReady={(handle) => {
                canvas.current = handle;
              }}
              projectId={projectId}
              receipts={receipts}
              sourceReferences={record.source_references}
              viewport={viewport.current}
            />
          </Suspense>
          <nav
            aria-label="Canvas view"
            className="absolute bottom-20 right-3 z-10 flex flex-col rounded-sm border border-border bg-card"
          >
            {[
              { action: () => canvas.current?.zoomIn(), icon: Icon.add, label: "Zoom in" },
              { action: () => canvas.current?.zoomOut(), icon: Icon.subtract, label: "Zoom out" },
              { action: () => canvas.current?.fit(), icon: Icon.fullscreen, label: "Fit canvas" },
              { action: () => canvas.current?.reset(), icon: Icon.home, label: "Reset view" },
            ].map((control) => (
              <Tooltip key={control.label}>
                <TooltipTrigger asChild>
                  <Button
                    aria-label={control.label}
                    onClick={control.action}
                    size="icon-sm"
                    variant="ghost"
                  >
                    <control.icon />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="left">{control.label}</TooltipContent>
              </Tooltip>
            ))}
          </nav>
          <div className="absolute bottom-20 right-14 z-10 flex max-w-[calc(100%-5rem)] flex-wrap items-center gap-1 rounded-sm border border-border bg-card p-1">
            <SourcePicker
              disabled={locked}
              onChange={addData}
              projectId={projectId}
              selected={[]}
            />
            <Popover onOpenChange={setPickerOpen} open={pickerOpen}>
              <PopoverTrigger asChild>
                <Button disabled={locked} size="sm" variant="outline">
                  <Icon.add />
                  Add step
                </Button>
              </PopoverTrigger>
              <PopoverContent align="end" className="p-0" side="top">
                <StepPicker
                  items={Object.entries(BLOCKS)
                    .filter(([key, value]) => key !== "data" && value.selectable)
                    .map(([key, value]) => ({
                      description: value.description,
                      group: value.group,
                      id: key,
                      kind:
                        key === "model" || key === "train"
                          ? "model"
                          : key === "evaluate" || key === "compare"
                            ? "condition"
                            : key === "publish"
                              ? "handoff"
                              : "tool",
                      title: value.label,
                    }))}
                  onClose={() => setPickerOpen(false)}
                  onPick={(item) => {
                    const kind = item.id as BlockKind;
                    canvas.current?.add({
                      config: {},
                      id: `${kind}_${crypto.randomUUID()}`,
                      kind,
                      notes: "",
                      operation:
                        BLOCKS[kind].operations.length === 1
                          ? {
                              arguments: {
                                [BLOCKS[kind].operations[0][0] === "platform"
                                  ? "name"
                                  : "operation"]: BLOCKS[kind].operations[0][1],
                              },
                              tool: BLOCKS[kind].operations[0][0],
                            }
                          : null,
                      position: {
                        x: 540,
                        y: 100 + (canvas.current?.document().nodes.length ?? 0) * 40,
                      },
                      title: BLOCKS[kind].label,
                    });
                    setDirty(true);
                    setPickerOpen(false);
                  }}
                  placeholder="Find a step…"
                />
              </PopoverContent>
            </Popover>
            <div className="mx-1 h-5 border-l border-border" />
            {[
              {
                action: () => canvas.current?.undo(),
                disabled: locked,
                icon: Icon.back,
                label: "Undo",
              },
              {
                action: () => canvas.current?.redo(),
                disabled: locked,
                icon: Icon.forward,
                label: "Redo",
              },
            ].map((c) => (
              <Tooltip key={c.label}>
                <TooltipTrigger asChild>
                  <Button
                    aria-label={c.label}
                    disabled={c.disabled}
                    onClick={c.action}
                    size="icon-sm"
                    variant="ghost"
                  >
                    <c.icon />
                  </Button>
                </TooltipTrigger>
                <TooltipContent>{c.label}</TooltipContent>
              </Tooltip>
            ))}
          </div>
        </div>
      </div>
      <ConfirmDialog
        confirmLabel="Discard and leave"
        description="Your last saved revision remains available."
        onConfirm={() => navigation.proceed?.()}
        onOpenChange={(open) => {
          if (!open) navigation.reset?.();
        }}
        open={navigation.status === "blocked"}
        title="Discard unsaved changes?"
      />
    </PageShell>
  );
}
