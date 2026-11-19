import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import { useQueries } from "@tanstack/react-query";

import apiClient from "@/client";
import {
  WorkflowCanvas,
  type WorkflowCanvasControls,
  type WorkflowCanvasStep,
} from "@/components/ai-components/workflow-canvas";
import { workshopCellWidth } from "@/components/datasets/notebook/cell-layout";
import { ScriptCode } from "@/components/datasets/notebook/script-code";
import { ModelSelectOptions } from "@/components/finetuning/train/model-picker";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { useModelCatalogQuery } from "@/hooks/use-finetuning";
import { StatusBadge } from "@/lib/job-status";
import {
  availableBindings,
  blockPorts,
  type EditorBlock,
  fromEditorBlock,
  toEditorBlock,
} from "./canvas-document";
import {
  BLOCKS,
  type ExperimentBlock,
  type ExperimentDocument,
  type NodeReceipt,
} from "./document";
import { EvaluationOverview } from "./evaluation-overview";
import { NodeOverview } from "./node-overview";
import { objectValue } from "./node-summary";
import { ParameterInput } from "./parameter-input";
import {
  currentReceipt,
  type StageKind,
  stageGraph,
  stageMembers,
  stageOf,
  stageRun,
} from "./stage-graph";
import { WorkshopCluster } from "./workshop-cluster";
import { combinePreparations, workshopLevels, workshopReferences } from "./workshop-graph";

const stageIcons = {
  check_data: Icon.eval,
  compare: Icon.diff,
  component: Icon.code,
  condition: Icon.gitBranch,
  data: Icon.dataset,
  evaluate: Icon.eval,
  export_data: Icon.download,
  inference: Icon.inference,
  ingest: Icon.download,
  iterate: Icon.refresh,
  join: Icon.gitBranch,
  map: Icon.gitBranch,
  model: Icon.models,
  performance: Icon.inference,
  predict: Icon.inference,
  program: Icon.code,
  publish: Icon.server,
  qualify: Icon.eval,
  research: Icon.agent,
  stop_deployment: Icon.server,
  subflow: Icon.folder,
  suite: Icon.eval,
  trace_dataset: Icon.dataset,
  train: Icon.finetuning,
  validate: Icon.eval,
  verify_deployment: Icon.eval,
};
const stageColors = {
  check_data: "text-cat-3",
  compare: "text-cat-6",
  component: "text-cat-1",
  condition: "text-cat-6",
  data: "text-cat-2",
  evaluate: "text-cat-3",
  export_data: "text-cat-2",
  inference: "text-cat-5",
  ingest: "text-cat-2",
  iterate: "text-cat-6",
  join: "text-cat-6",
  map: "text-cat-6",
  model: "text-cat-4",
  performance: "text-cat-5",
  predict: "text-cat-5",
  program: "text-cat-1",
  publish: "text-cat-5",
  qualify: "text-cat-3",
  research: "text-cat-4",
  stop_deployment: "text-cat-5",
  subflow: "text-cat-2",
  suite: "text-cat-3",
  trace_dataset: "text-cat-2",
  train: "text-cat-1",
  validate: "text-cat-3",
  verify_deployment: "text-cat-3",
};
const CanvasState = createContext<{
  selected: string | null;
  select: (id: string | null) => void;
  inputs: (id: string) => {
    port: string;
    value: string;
    options: { source: string; output: string; label: string }[];
  }[];
  connect: (id: string, port: string, value: string) => void;
}>({ connect: () => {}, inputs: () => [], select: () => {}, selected: null });
function JsonOutput({ value }: { value: unknown }) {
  return (
    <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words text-xs leading-5 text-muted-foreground">
      <code>{JSON.stringify(value, null, 2)}</code>
    </pre>
  );
}

function ModelParameters({
  block,
  locked,
  onChange,
}: {
  block: EditorBlock;
  locked: boolean;
  onChange: (value: string) => void;
}) {
  const catalog = useModelCatalogQuery();
  let config: Record<string, unknown> = {};
  try {
    config = JSON.parse(block.parameters);
  } catch {}
  const selection =
    block.kind === "model" ? config : ((config.model ?? {}) as Record<string, unknown>);
  return (
    <div className="space-y-2">
      <Select
        disabled={locked || !catalog.data}
        onValueChange={(model) =>
          onChange(
            JSON.stringify(
              block.kind === "model" ? { ...config, model } : { ...config, model: { model } },
              null,
              2
            )
          )
        }
        value={typeof selection.model === "string" ? selection.model : ""}
      >
        <SelectTrigger aria-label="Base model" className="w-full" size="sm">
          <SelectValue placeholder="Choose a model" />
        </SelectTrigger>
        <SelectContent>
          {catalog.data && <ModelSelectOptions catalog={catalog.data} />}
        </SelectContent>
      </Select>
      {catalog.error && <Alert variant="destructive">{catalog.error.message}</Alert>}
    </div>
  );
}

function BlockEditor({
  block,
  onChange,
  locked,
  receipts,
  onDelete,
}: {
  block: EditorBlock;
  onChange: (block: EditorBlock) => void;
  onDelete: () => void;
  locked: boolean;
  receipts: NodeReceipt[];
}) {
  const state = useContext(CanvasState);
  const history = receipts.filter((r) => r.node === block.id);
  const update = (next: Partial<EditorBlock>) => onChange({ ...block, ...next });
  const args = objectValue(block.arguments);
  const config = objectValue(block.parameters);
  const inputs = state.inputs(block.id);
  return (
    <section
      aria-label={`${block.title} settings`}
      className="nodrag nopan nowheel border-t border-border/70 pt-2"
    >
      <Tabs defaultValue="details" key={block.id}>
        <TabsList className="w-full justify-start">
          <TabsTrigger value="details">Details</TabsTrigger>
          {block.kind !== "data" && block.kind !== "model" && (
            <TabsTrigger value="code">Code</TabsTrigger>
          )}
          <TabsTrigger value="evidence">Evidence</TabsTrigger>
        </TabsList>
        <TabsContent className="space-y-3 pt-3" value="details">
          <label className="block space-y-2 text-xs text-muted-foreground">
            Name
            <Input
              aria-label="Node title"
              disabled={locked}
              onChange={(e) => update({ title: e.target.value })}
              value={block.title}
            />
          </label>
          <label className="block space-y-2 text-xs text-muted-foreground">
            Research notes
            <Textarea
              aria-label={`${block.title} notes`}
              className="min-h-20 text-xs"
              disabled={locked}
              onChange={(e) => update({ notes: e.target.value })}
              placeholder="Purpose, hypothesis, findings and decisions…"
              value={block.notes}
            />
          </label>
          {inputs.length > 0 && (
            <div className="space-y-2 text-xs">
              <h4 className="text-muted-foreground">Connected inputs</h4>
              {inputs.map((input) => (
                <label
                  className="grid grid-cols-[6rem_minmax(0,1fr)] items-center gap-2"
                  key={input.port}
                >
                  <span className="text-muted-foreground">{input.port}</span>
                  <select
                    aria-label={`${block.title} ${input.port} input`}
                    className="h-8 min-w-0 rounded-sm border border-border bg-card px-2 text-foreground"
                    disabled={locked}
                    onChange={(event) => state.connect(block.id, input.port, event.target.value)}
                    value={input.value}
                  >
                    <option value="">Not connected</option>
                    {input.options.map((option) => (
                      <option
                        key={`${option.source}:${option.output}`}
                        value={`${option.source}:${option.output}`}
                      >
                        {option.label}
                      </option>
                    ))}
                  </select>
                </label>
              ))}
            </div>
          )}
          {(block.kind === "model" ||
            (block.kind === "train" &&
              !inputs.some((input) => input.port === "model" && input.value))) && (
            <ModelParameters
              block={block}
              locked={locked}
              onChange={(parameters) => update({ parameters })}
            />
          )}
          {block.kind === "data" ? (
            <dl className="space-y-3 text-xs">
              <div>
                <dt className="text-muted-foreground">Version</dt>
                <dd className="mt-1">{String(config.version ?? "Unknown")}</dd>
              </div>
              <div>
                <dt className="text-muted-foreground">Source fingerprint</dt>
                <dd className="mt-1 break-all font-mono">
                  {String(config.fingerprint ?? "Unknown")}
                </dd>
              </div>
            </dl>
          ) : (
            <ParameterFields
              block={block}
              disabled={locked}
              onChange={(parameters) => update({ parameters })}
            />
          )}
          {!locked && (
            <Button
              onClick={() => {
                state.select(null);
                onDelete();
              }}
              size="sm"
              variant="outline"
            >
              <Icon.delete />
              Remove node
            </Button>
          )}
        </TabsContent>
        <TabsContent className="space-y-4 pt-4" value="code">
          <label className="block space-y-2 text-xs text-muted-foreground">
            Execution
            <select
              aria-label="Node runtime"
              className="h-8 w-full rounded-sm border border-border bg-card px-2 text-sm text-foreground"
              disabled={locked}
              onChange={(event) => {
                const [tool, operation] = event.target.value.split(":");
                update({
                  arguments: JSON.stringify(
                    tool === "workspace"
                      ? { code: "", operation }
                      : tool === "platform"
                        ? { arguments: {}, name: operation }
                        : tool
                          ? { operation }
                          : {},
                    null,
                    2
                  ),
                  tool,
                });
              }}
              value={block.tool ? `${block.tool}:${args.name ?? args.operation ?? ""}` : ""}
            >
              <option value="">
                {BLOCKS[block.kind].operations.length ? "Not configured" : "Native flow operation"}
              </option>
              {BLOCKS[block.kind].operations.map(([tool, operation]) => (
                <option key={`${tool}:${operation}`} value={`${tool}:${operation}`}>
                  {tool === "workspace" ? "Python" : `${tool} · ${operation.replaceAll("_", " ")}`}
                </option>
              ))}
            </select>
          </label>
          {block.kind === "program" ? (
            Object.entries(objectValue(block.parameters).files ?? {}).map(([name, source]) => (
              <div className="space-y-2" key={name}>
                <span className="font-mono text-xs text-muted-foreground">{name}</span>
                <ScriptCode
                  aria-label={`${block.title} ${name}`}
                  onChange={
                    locked
                      ? undefined
                      : (code) => {
                          const config = objectValue(block.parameters);
                          const files =
                            config.files && typeof config.files === "object" ? config.files : {};
                          update({
                            parameters: JSON.stringify(
                              { ...config, files: { ...files, [name]: code } },
                              null,
                              2
                            ),
                          });
                        }
                  }
                  source={String(source)}
                />
              </div>
            ))
          ) : block.tool === "workspace" && args.operation === "python" ? (
            <ScriptCode
              aria-label={`${block.title} Python script`}
              onChange={
                locked
                  ? undefined
                  : (code) => update({ arguments: JSON.stringify({ ...args, code }, null, 2) })
              }
              source={String(args.code ?? "")}
            />
          ) : block.tool ? (
            <label className="block space-y-2 text-xs text-muted-foreground">
              Operation arguments
              <Textarea
                aria-label={`${block.title} operation arguments`}
                className="min-h-64 font-mono text-xs"
                disabled={locked}
                onChange={(e) => update({ arguments: e.target.value })}
                spellCheck={false}
                value={block.arguments}
              />
            </label>
          ) : (
            <p className="text-sm text-muted-foreground">
              {BLOCKS[block.kind].operations.length
                ? "No execution configured."
                : "Native flow operation"}
            </p>
          )}
        </TabsContent>
        <TabsContent className="space-y-4 pt-4" value="evidence">
          {block.kind === "data" ? (
            <p className="text-sm text-muted-foreground">
              The exact data is shown in the Workshop cells on the canvas.
            </p>
          ) : !history.length ? (
            <p className="text-sm text-muted-foreground">No recorded execution.</p>
          ) : (
            [...history].reverse().map((item) => (
              <div className="space-y-3 border-b border-border/70 pb-4" key={item.action}>
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs text-muted-foreground">Revision {item.revision}</span>
                  <StatusBadge
                    fallback={item.state}
                    status={item.current === false ? "stale" : item.state}
                  />
                </div>
                {item.current === false && (
                  <p className="text-xs text-muted-foreground">
                    Previous attempt or configuration.
                  </p>
                )}
                {Object.entries(item.outputs ?? {}).map(([port, output]) => (
                  <div className="space-y-1 text-xs" key={port}>
                    <p className="font-medium">{port}</p>
                    <JsonOutput value={output} />
                  </div>
                ))}
                <details className="text-xs">
                  <summary className="cursor-pointer text-muted-foreground">
                    Execution details
                  </summary>
                  <div className="mt-3">
                    <JsonOutput
                      value={{
                        arguments: item.arguments,
                        completed_at: item.completed_at,
                        result: item.result,
                        started_at: item.started_at,
                      }}
                    />
                  </div>
                </details>
              </div>
            ))
          )}
        </TabsContent>
      </Tabs>
    </section>
  );
}

function ParameterFields({
  block,
  disabled,
  onChange,
}: {
  block: EditorBlock;
  disabled: boolean;
  onChange: (value: string) => void;
}) {
  const config = objectValue(block.parameters);
  const fields = Object.entries(config).filter(([, value]) =>
    ["string", "number", "boolean"].includes(typeof value)
  );
  return (
    <div className="space-y-3">
      <h4 className="text-xs text-muted-foreground">Parameters</h4>
      {fields.map(([key, value]) => (
        <label className="flex items-center justify-between gap-4 text-xs" key={key}>
          <span>{key.replaceAll("_", " ")}</span>
          {typeof value === "boolean" ? (
            <Checkbox
              aria-label={key}
              checked={value}
              disabled={disabled}
              onCheckedChange={(checked) =>
                onChange(JSON.stringify({ ...config, [key]: checked === true }, null, 2))
              }
            />
          ) : (
            <ParameterInput
              disabled={disabled}
              name={key}
              onChange={(next) => onChange(JSON.stringify({ ...config, [key]: next }, null, 2))}
              value={value as string | number}
            />
          )}
        </label>
      ))}
      {!Object.keys(config).length && (
        <p className="text-sm text-muted-foreground">No parameters configured.</p>
      )}
      <details className="text-xs">
        <summary className="cursor-pointer text-muted-foreground">Edit parameter JSON</summary>
        <Textarea
          aria-label={`${block.title} parameters`}
          className="mt-3 min-h-40 font-mono text-xs"
          disabled={disabled}
          onChange={(e) => onChange(e.target.value)}
          spellCheck={false}
          value={block.parameters}
        />
      </details>
    </div>
  );
}

export interface CanvasHandle {
  viewport: () => CanvasViewport;
  document: () => ExperimentDocument;
  add: (block: ExperimentBlock) => void;
  fit: () => void;
  zoomIn: () => void;
  zoomOut: () => void;
  reset: () => void;
  select: (id: string) => void;
  undo: () => void;
  redo: () => void;
}
export interface CanvasViewport {
  scrollX: number;
  scrollY: number;
  zoom: number;
}

export function ExperimentCanvas({
  document,
  projectId,
  locked,
  receipts,
  sourceReferences = [],
  onChange,
  onReady,
  viewport,
}: {
  document: ExperimentDocument;
  projectId: string;
  locked: boolean;
  receipts: NodeReceipt[];
  sourceReferences?: { cell: string; dataset: string }[];
  onChange: () => void;
  onReady: (handle: CanvasHandle) => void;
  viewport?: CanvasViewport;
}) {
  const [blocks, setBlocks] = useState(() => document.nodes.map(toEditorBlock));
  const [edges, setEdges] = useState(document.edges);
  const [selected, setSelected] = useState<string | null>(null);
  const select = useCallback((id: string | null) => {
    setSelected(id);
  }, []);
  const canvasRoot = useRef<HTMLDivElement>(null);
  const [cellWidth, setCellWidth] = useState(960);
  useEffect(() => {
    const element = canvasRoot.current;
    if (!element) return;
    const observer = new ResizeObserver(() => {
      setCellWidth(workshopCellWidth(element.clientWidth, window.innerWidth < 640));
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const [workshopOpen, setWorkshopOpen] = useState(false);
  const [variants, setVariants] = useState<Record<string, string>>({});
  const flow = useRef<WorkflowCanvasControls | null>(null);
  const current = useRef({ blocks, edges });
  current.current = { blocks, edges };
  const callbacks = useRef({ locked, onChange, onReady });
  callbacks.current = { locked, onChange, onReady };
  const history = useRef<{ past: (typeof current.current)[]; future: (typeof current.current)[] }>({
    future: [],
    past: [],
  });
  const saveEdit = (next: typeof current.current) => {
    if (callbacks.current.locked) return;
    history.current.past.push(current.current);
    history.current.future = [];
    current.current = next;
    setBlocks(next.blocks);
    setEdges(next.edges);
    callbacks.current.onChange();
  };
  const edit = useRef(saveEdit);
  edit.current = saveEdit;
  useEffect(() => {
    const replay = (direction: "past" | "future") => {
      if (callbacks.current.locked) return;
      const next = history.current[direction].pop();
      if (!next) return;
      history.current[direction === "past" ? "future" : "past"].push(current.current);
      current.current = next;
      setBlocks(next.blocks);
      setEdges(next.edges);
      callbacks.current.onChange();
    };
    callbacks.current.onReady({
      add: (block) =>
        edit.current({
          ...current.current,
          blocks: [...current.current.blocks, toEditorBlock(block)],
        }),
      document: () => ({
        ...document,
        edges: current.current.edges,
        nodes: current.current.blocks.map(fromEditorBlock),
      }),
      fit: () => {
        void flow.current?.fitView({ padding: 0.18 });
      },
      redo: () => replay("future"),
      reset: () => {
        void flow.current?.setViewport({ x: 32, y: 32, zoom: 0.9 }, { duration: 300 });
      },
      select: (id) => {
        const block = current.current.blocks.find((block) => block.id === id);
        if (!block) return;
        if (stageOf(block.kind) === "data") setWorkshopOpen(true);
        select(id);
        requestAnimationFrame(() => flow.current?.reveal(stageOf(block.kind)));
      },
      undo: () => replay("past"),
      viewport: () => {
        const view = flow.current?.getViewport();
        return { scrollX: view?.x ?? 0, scrollY: view?.y ?? 0, zoom: view?.zoom ?? 1 };
      },
      zoomIn: () => {
        void flow.current?.zoomIn();
      },
      zoomOut: () => {
        void flow.current?.zoomOut();
      },
    });
  }, [select, document]);
  // Invalid JSON stays editable, but cannot replace the persisted configuration.
  const draft = useMemo(
    () => ({
      edges,
      nodes: blocks.map((block) => ({
        ...block,
        config: objectValue(block.parameters),
        operation: block.tool
          ? { arguments: objectValue(block.arguments), tool: block.tool }
          : null,
      })),
    }),
    [blocks, edges]
  );
  const graph = useMemo(() => stageGraph(draft), [draft]);
  const references = workshopReferences(draft, receipts, sourceReferences);
  const queries = useQueries({
    queries: references.map((ref) => ({
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        apiClient.datasets.datasetsPreparationRetrieve(
          { cell: ref.cell, id: ref.dataset },
          { signal }
        ),
      queryKey: ["datasets", ref.dataset, "preparation", ref.cell],
      refetchInterval: 4000,
    })),
  });
  const preparation = combinePreparations(
    queries.flatMap((query) => (query.data ? [query.data] : []))
  );
  const selectedStage = blocks.find((block) => block.id === selected);
  const activeMember = (stage: string) => {
    const members = blocks.filter((block) => stageOf(block.kind) === stage);
    return (
      members.find((block) => block.id === selected) ??
      members.find((block) => block.id === variants[stage]) ??
      members[0]
    );
  };
  const selectAsset = (id: string | null) => {
    select(id);
    const block = blocks.find((block) => block.id === id);
    if (!block) return;
    if (stageOf(block.kind) === "data") setWorkshopOpen(true);
    requestAnimationFrame(() => flow.current?.reveal(stageOf(block.kind)));
  };
  const renderBody = (step: WorkflowCanvasStep) => {
    const members = blocks.filter((block) => stageOf(block.kind) === step.id);
    const block = activeMember(step.id);
    if (!block) return null;
    const open = selected === block.id;
    const editor = open && (
      <BlockEditor
        block={block}
        locked={locked}
        onChange={(next) =>
          saveEdit({ blocks: blocks.map((item) => (item.id === block.id ? next : item)), edges })
        }
        onDelete={() =>
          saveEdit({
            blocks: blocks.filter((item) => item.id !== block.id),
            edges: edges.filter((edge) => edge.source !== block.id && edge.target !== block.id),
          })
        }
        receipts={receipts}
      />
    );
    const variantPicker = members.length > 1 && (
      <select
        aria-label={`${step.title} variant`}
        className="nodrag nopan h-7 w-full min-w-0 rounded-sm border border-border bg-card px-2 text-xs"
        onChange={(event) => {
          setVariants((previous) => ({ ...previous, [step.id]: event.target.value }));
          select(open ? event.target.value : null);
        }}
        value={block.id}
      >
        {members.map((member) => (
          <option key={member.id} value={member.id}>
            {member.title}
          </option>
        ))}
      </select>
    );
    if (step.id === "data")
      return (
        <div className="nodrag nopan space-y-2" data-stage="data">
          <div className="flex items-center justify-between gap-2">
            <Button
              aria-expanded={workshopOpen}
              onClick={() => setWorkshopOpen(!workshopOpen)}
              size="xs"
              variant="outline"
            >
              {workshopOpen ? <Icon.collapse /> : <Icon.expand />}
              Data Workshop
              {preparation.nodes.length > 0 && (
                <span className="text-muted-foreground">{preparation.nodes.length}</span>
              )}
            </Button>
            <Button
              aria-expanded={open}
              aria-label={open ? "Close data settings" : "Edit data settings"}
              onClick={() => select(open ? null : block.id)}
              size="icon-xs"
              variant="ghost"
            >
              {open ? <Icon.chevronUp /> : <Icon.settings />}
            </Button>
          </div>
          {queries.some((query) => query.isPending) && (
            <p className="text-xs text-muted-foreground">Loading cells…</p>
          )}
          {queries.some((query) => query.isError) && (
            <Alert variant="destructive">
              Could not load Workshop cells.
              <Button
                onClick={() => queries.forEach((query) => void query.refetch())}
                size="xs"
                variant="outline"
              >
                Retry
              </Button>
            </Alert>
          )}
          <WorkshopCluster
            cellWidth={cellWidth}
            collapsed={!workshopOpen}
            preparation={preparation}
            referencedCells={references.map((ref) => ref.cell)}
          />
          {!queries.some((query) => query.isPending || query.isError) &&
            preparation.nodes.length === 0 && (
              <p className="text-xs text-muted-foreground">No cells yet</p>
            )}
          {open && variantPicker}
          {editor}
        </div>
      );
    return (
      <div className="nodrag nopan space-y-3" data-stage={step.id}>
        {step.id === "evaluate" ? (
          <EvaluationOverview
            document={draft}
            onSelect={selectAsset}
            projectId={projectId}
            receipts={receipts}
            selected={selected}
          />
        ) : (
          <div className="divide-y divide-border/70">
            {members.map((member) => (
              <div className="py-3 first:pt-0 last:pb-0" key={member.id}>
                <NodeOverview
                  attempts={receipts.filter((item) => item.node === member.id).length}
                  block={member}
                  document={draft}
                  onSelect={selectAsset}
                  onToggle={() => select(selected === member.id ? null : member.id)}
                  open={selected === member.id}
                  projectId={projectId}
                  receipt={currentReceipt(
                    draft.nodes.find((node) => node.id === member.id)!,
                    receipts
                  )}
                  receipts={receipts}
                />
              </div>
            ))}
          </div>
        )}
        {editor}
      </div>
    );
  };
  return (
    <CanvasState.Provider
      value={{
        connect: (id, input, value) => {
          const option = availableBindings(draft, id, input).find(
            (item) => `${item.source}:${item.output}` === value
          );
          saveEdit({
            blocks:
              option && input === "model"
                ? blocks.map((block) => {
                    if (block.id !== id) return block;
                    const { model: _, ...config } = objectValue(block.parameters);
                    return { ...block, parameters: JSON.stringify(config, null, 2) };
                  })
                : blocks,
            edges: [
              ...edges.filter((edge) => edge.target !== id || edge.input !== input),
              ...(option
                ? [{ input, output: option.output, source: option.source, target: id }]
                : []),
            ],
          });
        },
        inputs: (id) => {
          const block = blocks.find((item) => item.id === id);
          return block
            ? Object.keys(blockPorts(fromEditorBlock(block), "inputs")).map((port) => {
                const edge = edges.find((item) => item.target === id && item.input === port);
                return {
                  options: availableBindings(draft, id, port),
                  port,
                  value: edge ? `${edge.source}:${edge.output}` : "",
                };
              })
            : [];
        },
        select,
        selected,
      }}
    >
      <div className="research-editor relative min-h-0 flex-1" ref={canvasRoot}>
        <WorkflowCanvas
          allowCycles
          autoLayout
          classNames={{ root: "h-full rounded-none bg-background", toolbar: "hidden" }}
          followRun={false}
          graph={{
            ...graph,
            steps: graph.steps.map((step) => ({
              ...step,
              detail:
                step.id === "data"
                  ? undefined
                  : stageMembers(draft, step.id).length > 1
                    ? `${stageMembers(draft, step.id).length} variants`
                    : undefined,
              width:
                step.id === "data"
                  ? workshopOpen
                    ? Math.max(1, ...workshopLevels(preparation).map((level) => level.length)) *
                      (cellWidth + 32)
                    : cellWidth + 32 + Math.max(0, preparation.nodes.length - 1) * 6
                  : step.id === "evaluate"
                    ? 640
                    : selectedStage && stageOf(selectedStage.kind) === step.id
                      ? 420
                      : 340,
            })),
          }}
          initialViewport={
            viewport
              ? { x: viewport.scrollX, y: viewport.scrollY, zoom: viewport.zoom }
              : { x: 32, y: 32, zoom: 0.9 }
          }
          label="Experiment stages"
          onReady={(instance) => {
            flow.current = instance;
          }}
          readOnly
          renderBody={renderBody}
          renderIcon={(step) => {
            const kind = step.id as StageKind;
            const Glyph = stageIcons[kind];
            return <Glyph className={stageColors[kind]} />;
          }}
          runs={Object.fromEntries(
            graph.steps
              .map((step) => [step.id, stageRun(stageMembers(draft, step.id), receipts)])
              .filter((entry) => entry[1])
          )}
          selectedIds={selectedStage ? [stageOf(selectedStage.kind)] : []}
          wheel="pan"
        />
      </div>
    </CanvasState.Provider>
  );
}
