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
  InspectorDisclosure,
  InspectorField,
  InspectorSelect,
  inspectorControl,
  StepInspector,
} from "@/components/ai-components/step-inspector";
import {
  WorkflowCanvas,
  type WorkflowCanvasControls,
  type WorkflowCanvasStep,
} from "@/components/ai-components/workflow-canvas";
import { workshopCellWidth } from "@/components/datasets/notebook/cell-layout";
import { ScriptCode } from "@/components/datasets/notebook/script-code";
import { rankedModels } from "@/components/finetuning/train/model-picker";
import { ModelOptionLabel } from "@/components/model-option-label";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { Icon } from "@/components/ui/icons";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { useEvalSetsQuery } from "@/hooks/use-evaluations";
import { useModelCatalogQuery } from "@/hooks/use-finetuning";
import { BenchmarkModels } from "./benchmark-models";
import { BenchmarkOverview } from "./benchmark-overview";
import {
  bindInput,
  blockPorts,
  type EditorBlock,
  fromEditorBlock,
  inputBindings,
  recipeAt,
  removeNode,
  replaceRecipe,
  toEditorBlock,
} from "./canvas-document";
import { ComparisonReport, comparisonEvidence } from "./comparison-report";
import {
  BLOCKS,
  type ExperimentBlock,
  type ExperimentDocument,
  type ExperimentScope,
  type NodeReceipt,
} from "./document";
import { EvaluationExecution } from "./evaluation-execution";
import { NodeOverview } from "./node-overview";
import { NodeResults, VariantReport } from "./node-results";
import { objectValue } from "./node-summary";
import { ParameterInput } from "./parameter-input";
import {
  currentReceipt,
  isBenchmark,
  stageGraph,
  stageMembers,
  stageOf,
  stageRun,
} from "./stage-graph";
import { VariantSummary, VariantsEditor } from "./variants";
import { WorkshopCluster } from "./workshop-cluster";
import {
  combinePreparations,
  isWorkshopStep,
  preparationCells,
  workshopCanvasDocument,
  workshopLevels,
  workshopReferences,
  workshopStepCells,
} from "./workshop-graph";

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
    values: string[];
    many: boolean;
    options: { source: string; output: string; label: string }[];
  }[];
  connect: (id: string, port: string, value: string, previous?: string) => void;
}>({ connect: () => {}, inputs: () => [], select: () => {}, selected: null });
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
    <InspectorField label="Base model">
      <SearchableSelect
        ariaLabel="Base model"
        disabled={locked || !!catalog.error}
        isLoading={catalog.isLoading}
        onChange={(model) =>
          onChange(
            JSON.stringify(
              block.kind === "model"
                ? { ...config, model }
                : { ...config, model: { ...selection, model } },
              null,
              2
            )
          )
        }
        options={
          catalog.data
            ? rankedModels(catalog.data).map(({ model }) => ({
                label: model.display,
                tag: model.params || undefined,
                value: model.id,
              }))
            : []
        }
        placeholder={typeof selection.model === "string" ? selection.model : "Choose a model"}
        renderOption={(option) => <ModelOptionLabel model={option.value} name={option.label} />}
        searchPlaceholder="Search models…"
        triggerClassName={inspectorControl}
        value={typeof selection.model === "string" ? selection.model : ""}
      />
      {catalog.error && <Alert variant="destructive">{catalog.error.message}</Alert>}
    </InspectorField>
  );
}

function BenchmarkEvalSet({
  projectId,
  value,
  locked,
  onChange,
}: {
  projectId: string;
  value: string;
  locked: boolean;
  onChange: (id: string) => void;
}) {
  const sets = useEvalSetsQuery(projectId);
  return (
    <InspectorField label="Eval set">
      <div className="flex items-center gap-2">
        <SearchableSelect
          ariaLabel="Benchmark eval set"
          disabled={locked}
          emptyMessage={sets.isError ? "Could not load eval sets." : "No eval sets available."}
          isLoading={sets.isPending}
          onChange={onChange}
          options={(sets.data?.results ?? []).map((set) => ({ label: set.name, value: set.id }))}
          placeholder="Choose an eval set"
          searchPlaceholder="Search eval sets…"
          triggerClassName={inspectorControl}
          value={value}
        />
        {value && !locked && (
          <Button
            aria-label="Clear benchmark eval set"
            onClick={() => onChange("")}
            size="icon-xs"
            variant="ghost"
          >
            <Icon.close />
          </Button>
        )}
      </div>
    </InspectorField>
  );
}

function BlockEditor({
  block,
  projectId,
  onChange,
  locked,
  onDelete,
  onOpenNode,
  onClose,
  onSave,
  saved,
}: {
  block: EditorBlock;
  projectId: string;
  onChange: (block: EditorBlock) => void;
  onDelete: () => void;
  locked: boolean;
  onOpenNode?: (id: string) => void;
  onClose: () => void;
  onSave: () => Promise<unknown>;
  saved: boolean;
}) {
  const state = useContext(CanvasState);
  const update = (next: Partial<EditorBlock>) => onChange({ ...block, ...next });
  const args = objectValue(block.arguments);
  const config = objectValue(block.parameters);
  const inputs = state.inputs(block.id);
  const suiteConnected = inputs.some((input) => input.port === "suite" && input.values.length > 0);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const Glyph = stageIcons[block.kind as keyof typeof stageIcons] ?? Icon.code;
  const ports = Object.entries(
    blockPorts(
      fromEditorBlock({
        ...block,
        arguments: JSON.stringify(args),
        parameters: JSON.stringify(config),
      }),
      "outputs"
    )
  );
  return (
    <StepInspector
      description={BLOCKS[block.kind].description}
      footer={
        <>
          <Button
            aria-label="Remove node"
            disabled={locked}
            onClick={onDelete}
            size="icon-xs"
            variant="ghost"
          >
            <Icon.delete />
          </Button>
          <span className="min-w-0 flex-1 text-xs text-muted-foreground">
            {locked ? "Read only" : saved ? "Saved" : "Unsaved changes"}
          </span>
          <Button
            disabled={locked || saved || saving}
            onClick={async () => {
              setSaving(true);
              setError("");
              try {
                await onSave();
              } catch (error) {
                setError(error instanceof Error ? error.message : "Could not save changes");
              } finally {
                setSaving(false);
              }
            }}
            size="xs"
            variant="secondary"
          >
            {saving ? "Saving…" : "Save"}
          </Button>
        </>
      }
      icon={<Glyph />}
      kind={BLOCKS[block.kind].label}
      locked={locked}
      onClose={onClose}
      onTitleChange={(title) => update({ title })}
      title={block.title}
    >
      {error && <Alert variant="destructive">{error}</Alert>}
      {inputs.map((input) => (
        <InspectorField
          action={
            <span className="inline-flex h-5 items-center gap-1 rounded-sm px-1.5 text-xs text-muted-foreground">
              <Icon.link className="size-3" />
              Step output
            </span>
          }
          key={input.port}
          label={
            block.tool === "benchmark" && input.port === "suite"
              ? "Connected eval set"
              : input.port.replaceAll("_", " ")
          }
          optional={!(BLOCKS[block.kind].required as readonly string[]).includes(input.port)}
        >
          <div className="space-y-1">
            {(input.many ? [...input.values, ""] : [input.values[0] ?? ""]).map((value, index) => (
              <div className="flex min-w-0 items-center gap-1" key={value || "unbound"}>
                <InspectorSelect
                  disabled={locked || input.options.length === 0}
                  label={`${block.title} ${input.port} input${input.many ? ` ${index + 1}` : ""}`}
                  onChange={(next) => state.connect(block.id, input.port, next, value)}
                  options={input.options
                    .filter((option) => {
                      const key = `${option.source}:${option.output}`;
                      return key === value || !input.values.includes(key);
                    })
                    .map((option) => ({
                      label: option.label,
                      value: `${option.source}:${option.output}`,
                    }))}
                  value={value}
                />
                {value && !locked && (
                  <Button
                    aria-label={`Clear ${input.port} input${input.many ? ` ${index + 1}` : ""}`}
                    onClick={() => state.connect(block.id, input.port, "", value)}
                    size="icon-xs"
                    variant="ghost"
                  >
                    <Icon.close />
                  </Button>
                )}
              </div>
            ))}
          </div>
        </InspectorField>
      ))}
      {(block.kind === "model" ||
        (block.kind === "train" &&
          !inputs.some((input) => input.port === "model" && input.values.length > 0))) && (
        <ModelParameters
          block={block}
          locked={locked}
          onChange={(parameters) => update({ parameters })}
        />
      )}
      {block.tool === "benchmark" && args.operation === "run" && (
        <>
          {!suiteConnected && (
            <BenchmarkEvalSet
              locked={locked}
              onChange={(eval_set) => {
                const { suite: _, ...settings } = args;
                update({
                  arguments: JSON.stringify({ ...settings, eval_set: eval_set || null }, null, 2),
                });
              }}
              projectId={projectId}
              value={typeof args.eval_set === "string" ? args.eval_set : ""}
            />
          )}
          <BenchmarkModels
            locked={locked}
            onChange={(selection) =>
              update({ arguments: JSON.stringify({ ...args, ...selection }, null, 2) })
            }
            projectId={projectId}
            settings={args}
          />
        </>
      )}
      {block.kind === "map" ? (
        <VariantsEditor
          config={config}
          locked={locked}
          onChange={(next) => update({ parameters: JSON.stringify(next, null, 2) })}
          onOpenNode={onOpenNode}
          projectId={projectId}
        />
      ) : block.kind === "data" ? (
        <dl className="space-y-2 text-xs">
          <div className="flex justify-between gap-2">
            <dt className="text-muted-foreground">Version</dt>
            <dd>{String(config.version ?? "Unknown")}</dd>
          </div>
          <div>
            <dt className="text-muted-foreground">Source fingerprint</dt>
            <dd className="mt-1 break-all">{String(config.fingerprint ?? "Unknown")}</dd>
          </div>
        </dl>
      ) : (
        block.kind !== "program" && (
          <ParameterFields
            block={block}
            disabled={locked}
            onChange={(parameters) => update({ parameters })}
          />
        )
      )}
      <InspectorDisclosure title="Notes">
        <Textarea
          aria-label={`${block.title} notes`}
          className="min-h-16 resize-none text-sm"
          disabled={locked}
          onChange={(event) => update({ notes: event.target.value })}
          placeholder="Hypothesis or interpretation"
          value={block.notes}
        />
      </InspectorDisclosure>
      <InspectorDisclosure title="Advanced settings">
        <InspectorField label="Execution">
          <select
            aria-label="Node runtime"
            className={inspectorControl}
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
        </InspectorField>
        <InspectorField label="Parameter JSON">
          <Textarea
            aria-label={`${block.title} parameters`}
            className="min-h-32 font-mono text-xs"
            disabled={locked}
            onChange={(event) => update({ parameters: event.target.value })}
            spellCheck={false}
            value={block.parameters}
          />
        </InspectorField>
        {block.tool === "workspace" && args.operation === "python" ? (
          <ScriptCode
            aria-label={`${block.title} Python script`}
            onChange={
              locked
                ? undefined
                : (code) => update({ arguments: JSON.stringify({ ...args, code }, null, 2) })
            }
            source={String(args.code ?? "")}
          />
        ) : (
          block.tool && (
            <InspectorField label="Operation arguments">
              <Textarea
                aria-label={`${block.title} operation arguments`}
                className="min-h-32 font-mono text-xs"
                disabled={locked}
                onChange={(event) => update({ arguments: event.target.value })}
                spellCheck={false}
                value={block.arguments}
              />
            </InspectorField>
          )
        )}
      </InspectorDisclosure>
      {ports.length > 0 && (
        <div className="flex flex-col gap-1 text-xs">
          <span className="text-muted-foreground">Output</span>
          <ul className="m-0 list-none p-0">
            {ports.map(([name, type]) => (
              <li className="flex h-6 items-center gap-2" key={name}>
                <span>{name}</span>
                <span className="text-muted-foreground">{type}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </StepInspector>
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
  const renderFields = (values: Record<string, unknown>, path: string[] = []): React.ReactNode =>
    Object.entries(values)
      .filter(([key]) => !["files", "manifest", "model", "_metadata_only"].includes(key))
      .map(([key, value]) => {
        const name = [...path, key];
        const change = (next: unknown) => {
          const updated = structuredClone(config);
          let target = updated;
          for (const part of path) target = target[part] as Record<string, unknown>;
          target[key] = next;
          onChange(JSON.stringify(updated, null, 2));
        };
        if (value && typeof value === "object" && !Array.isArray(value) && path.length < 2)
          return (
            <InspectorDisclosure
              initialOpen={key === "trial"}
              key={key}
              title={key.replaceAll("_", " ")}
            >
              {renderFields(value as Record<string, unknown>, name)}
            </InspectorDisclosure>
          );
        if (!["string", "number", "boolean"].includes(typeof value)) return null;
        return (
          <InspectorField key={key} label={key.replaceAll("_", " ")}>
            {typeof value === "boolean" ? (
              <Switch
                aria-label={name.join(" ")}
                checked={value}
                disabled={disabled}
                onCheckedChange={change}
              />
            ) : (
              <ParameterInput
                disabled={disabled}
                name={name.join(" ")}
                onChange={change}
                value={value as string | number}
              />
            )}
          </InspectorField>
        );
      });
  return <>{renderFields(config)}</>;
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
  saved,
  saveDraft,
  onInvalidChange,
  locked,
  receipts,
  scopes = [],
  sourceReferences = [],
  onChange,
  onReady,
  viewport,
  focus,
  onFocus,
}: {
  document: ExperimentDocument;
  projectId: string;
  saved: boolean;
  saveDraft: () => Promise<unknown>;
  onInvalidChange: (dirty: boolean) => void;
  locked: boolean;
  receipts: NodeReceipt[];
  scopes?: ExperimentScope[];
  sourceReferences?: { cell: string; dataset: string }[];
  onChange: () => void;
  onReady: (handle: CanvasHandle) => void;
  viewport?: CanvasViewport;
  focus?: string;
  onFocus: (id?: string) => void;
}) {
  const [draft, setDraft] = useState(document);
  const blocks = useMemo(() => draft.nodes.map(toEditorBlock), [draft]);
  const [selected, setSelected] = useState<string | null>(null);
  const [invalidEdit, setInvalidEdit] = useState<{
    path: string;
    block: EditorBlock;
    error: string;
  }>();
  useEffect(() => {
    onInvalidChange(!!invalidEdit);
  }, [invalidEdit, onInvalidChange]);
  const focusCallback = useRef(onFocus);
  focusCallback.current = onFocus;
  const select = useCallback((id: string | null) => {
    setSelected(id);
    focusCallback.current(id ?? undefined);
  }, []);
  const [canvasRoot, setCanvasRoot] = useState<HTMLDivElement | null>(null);
  const returnFocus = useRef<HTMLElement | null>(null);
  const [cellWidth, setCellWidth] = useState(904);
  useEffect(() => {
    const element = canvasRoot;
    if (!element) return;
    const measure = () => {
      if (element.clientWidth > 56)
        setCellWidth(workshopCellWidth(element.clientWidth, window.innerWidth < 640));
    };
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    measure();
    return () => observer.disconnect();
  }, [canvasRoot]);
  const [executionOpen, setExecutionOpen] = useState<Record<string, boolean>>({});
  const setExecution = useCallback((id: string, open: boolean) => {
    setExecutionOpen((previous) =>
      previous[id] === open ? previous : { ...previous, [id]: open }
    );
  }, []);
  const flow = useRef<WorkflowCanvasControls | null>(null);
  const current = useRef(draft);
  current.current = draft;
  const invalid = useRef(invalidEdit);
  invalid.current = invalidEdit;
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
    setDraft(next);
    callbacks.current.onChange();
  };
  const edit = useRef(saveEdit);
  edit.current = saveEdit;
  useEffect(() => {
    const replay = (direction: "past" | "future") => {
      if (callbacks.current.locked) return;
      if (invalid.current) {
        setInvalidEdit(undefined);
        return;
      }
      const next = history.current[direction].pop();
      if (!next) return;
      history.current[direction === "past" ? "future" : "past"].push(current.current);
      current.current = next;
      setDraft(next);
      callbacks.current.onChange();
    };
    callbacks.current.onReady({
      add: (block) =>
        edit.current({
          ...current.current,
          nodes: [...current.current.nodes, block],
        }),
      document: () => {
        if (invalid.current) throw new Error(invalid.current.error);
        return current.current;
      },
      fit: () => {
        void flow.current?.fitView({ padding: 0.18 });
      },
      redo: () => replay("future"),
      reset: () => {
        void flow.current?.setViewport({ x: 32, y: 32, zoom: 0.9 }, { duration: 300 });
      },
      select: (id) => {
        const block = current.current.nodes.find((block) => block.id === id);
        if (!block) return;
        select(id);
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
  }, [select]);
  const displayed = useMemo(() => workshopCanvasDocument(draft, receipts), [draft, receipts]);
  const graph = useMemo(() => stageGraph(displayed.document), [displayed]);
  const displayedBlock = (id: string) => {
    const node = displayed.document.nodes.find((node) => node.id === id);
    return node ? toEditorBlock(node) : undefined;
  };
  const members = useMemo(
    () =>
      Object.fromEntries(
        graph.steps.map((step) => [
          step.id,
          stageMembers(draft, displayed.owners.get(step.id) ?? step.id),
        ])
      ),
    [draft, graph, displayed]
  );
  const visibleStage = (id: string) =>
    graph.steps.find((step) => members[step.id]?.some((node) => node.id === id))?.id ?? id;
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
  const selectAsset = (id: string | null) => {
    if (id) flow.current?.reveal(visibleStage(id));
  };
  const resultFocus = focus?.startsWith("result:") ?? false;
  const focusedPath = focus?.replace(/^result:/, "") ?? "";
  const recipePath = focusedPath.split("/").slice(0, -1);
  const focusedId = focusedPath.split("/").at(-1);
  const local = recipeAt(draft, recipePath);
  const nested = local?.nodes.find((node) => node.id === focusedId);
  const focusedBlock =
    invalidEdit?.path === focusedPath
      ? invalidEdit.block
      : recipePath.length
        ? nested && toEditorBlock(nested)
        : blocks.find((block) => block.id === focusedId);
  const saveLocal = (next: ExperimentDocument) => saveEdit(replaceRecipe(draft, recipePath, next));
  const updateBlock = (
    next: EditorBlock,
    path: string,
    localDocument: ExperimentDocument,
    parents: string[]
  ) => {
    try {
      const updated = fromEditorBlock(next);
      if (invalid.current?.path === path) {
        invalid.current = undefined;
        setInvalidEdit(undefined);
      }
      saveEdit(
        replaceRecipe(draft, parents, {
          ...localDocument,
          nodes: localDocument.nodes.map((node) => (node.id === next.id ? updated : node)),
        })
      );
    } catch (error) {
      setInvalidEdit({
        block: next,
        error: error instanceof Error ? error.message : "Invalid configuration",
        path,
      });
    }
  };
  const editor = focusedBlock && local && (
    <CanvasState.Provider
      value={{
        connect: (id, input, value, previous) =>
          saveLocal(bindInput(local, id, input, value, previous)),
        inputs: (id) => inputBindings(local, id),
        select,
        selected: focusedBlock.id,
      }}
    >
      <BlockEditor
        block={focusedBlock}
        locked={locked}
        onChange={(next) => updateBlock(next, focusedPath, local, recipePath)}
        onClose={() => onFocus()}
        onDelete={() => {
          saveLocal(removeNode(local, focusedBlock.id));
          if (invalid.current?.path === focusedPath) setInvalidEdit(undefined);
          onFocus(recipePath.length ? recipePath.join("/") : undefined);
        }}
        onOpenNode={(id) => onFocus(`${focusedPath}/${id}`)}
        onSave={saveDraft}
        projectId={projectId}
        saved={saved}
      />
    </CanvasState.Provider>
  );
  const preparationFor = (id: string) =>
    preparationCells(preparation, workshopStepCells(displayed.document, receipts, id));
  const renderBody = (step: WorkflowCanvasStep, connections?: React.ReactNode) => {
    const block = displayedBlock(step.id);
    if (!block) return null;
    if (isBenchmark(block))
      return (
        <BenchmarkOverview
          document={displayed.document}
          nodes={members[step.id] ?? []}
          onEdit={select}
          onSelect={selectAsset}
        />
      );
    const notebook = preparationFor(block.id);
    if (block.kind === "map")
      return (
        <VariantSummary
          config={objectValue(block.parameters)}
          onOpen={() => select(block.id)}
          receipt={currentReceipt(block, receipts)}
        />
      );
    if (isWorkshopStep(block.kind))
      return (
        <div className="nodrag nopan space-y-2" data-stage="data">
          {displayed.owners.has(step.id) && <div className="text-sm">{block.title}</div>}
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
            connections={connections}
            preparation={notebook}
            referencedCells={references.map((ref) => ref.cell)}
          />
          {!queries.some((query) => query.isPending || query.isError) &&
            notebook.nodes.length === 0 && (
              <div className="relative rounded-md border border-border bg-card p-3 text-xs text-muted-foreground">
                {connections}
                {displayed.owners.has(step.id) ? "Awaiting partition output" : "No cells yet"}
              </div>
            )}
        </div>
      );
    return (
      <div className="nodrag nopan" data-stage={step.id}>
        <NodeOverview
          attempts={receipts.filter((item) => item.node === block.id).length}
          block={block}
          document={draft}
          locked={locked}
          onChange={(next) => updateBlock(next, next.id, draft, [])}
          onEdit={() => select(block.id)}
          onInspect={() => onFocus(`result:${block.id}`)}
          onSelect={selectAsset}
          receipt={currentReceipt(block, receipts)}
        />
      </div>
    );
  };
  return (
    <CanvasState.Provider
      value={{
        connect: (id, input, value, previous) => {
          saveEdit(bindInput(draft, id, input, value, previous));
        },
        inputs: (id) => inputBindings(draft, id),
        select,
        selected,
      }}
    >
      <div
        className="research-editor experiment-canvas relative min-h-0 flex-1"
        ref={setCanvasRoot}
      >
        <div className="h-full">
          <WorkflowCanvas
            graph={{
              ...graph,
              steps: graph.steps.map((step) => ({
                ...step,
                width: isWorkshopStep(displayedBlock(step.id)?.kind)
                  ? Math.max(
                      1,
                      ...workshopLevels(preparationFor(step.id)).map((level) => level.length)
                    ) *
                      (cellWidth + 32) -
                    32
                  : members[step.id]?.some((node) => node.kind === "train")
                    ? 420
                    : members[step.id]?.some(isBenchmark)
                      ? 620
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
            onStepOpen={(id) => select(displayed.owners.get(id) ?? id)}
            renderBelow={(step) => (
              <div className="nodrag nopan nowheel mt-4 space-y-3">
                {(members[step.id] ?? []).map((node) => {
                  const receipt = currentReceipt(node, receipts);
                  const comparison = comparisonEvidence(receipt);
                  const variants = scopes.filter((scope) => scope.parent === node.id);
                  const evaluations = receipt?.current
                    ? [
                        ...new Set(
                          Object.values(receipt.outputs).flatMap((output) =>
                            typeof output.evaluation === "string" ? [output.evaluation] : []
                          )
                        ),
                      ]
                    : [];
                  return (
                    <div className="space-y-3" key={node.id}>
                      {comparison && (
                        <ComparisonReport
                          evidence={comparison}
                          onInspect={() => onFocus(`result:${node.id}`)}
                        />
                      )}
                      {node.kind === "map" && variants.length > 0 && (
                        <VariantReport
                          block={node}
                          onInspect={() => onFocus(`result:${node.id}`)}
                          scopes={variants}
                        />
                      )}
                      {evaluations.map((id) => (
                        <EvaluationExecution
                          id={id}
                          key={id}
                          onInspect={() => onFocus(`result:${node.id}`)}
                          onOpenChange={(open) => setExecution(node.id, open)}
                          open={executionOpen[node.id] ?? false}
                          projectId={projectId}
                        />
                      ))}
                    </div>
                  );
                })}
              </div>
            )}
            renderBody={renderBody}
            renderIcon={(step) => {
              const node = displayed.document.nodes.find((node) => node.id === step.id);
              // Removed steps remain mounted until the canvas exit animation finishes.
              if (!node) return null;
              const kind = stageOf(node.kind);
              const Glyph = stageIcons[kind];
              return <Glyph className={stageColors[kind]} />;
            }}
            runs={Object.fromEntries(
              graph.steps
                .map((step) => [step.id, stageRun(members[step.id] ?? [], receipts)])
                .filter((entry) => entry[1])
            )}
            selectedIds={selectedStage ? [visibleStage(selectedStage.id)] : []}
          />
        </div>
        <Dialog
          onOpenChange={(open) => {
            if (!open) onFocus();
          }}
          open={!!focusedBlock}
        >
          {canvasRoot && (
            <DialogContent
              aria-describedby={undefined}
              className="absolute"
              container={canvasRoot}
              onCloseAutoFocus={(event) => {
                event.preventDefault();
                returnFocus.current?.focus({ preventScroll: true });
              }}
              onOpenAutoFocus={() => {
                returnFocus.current =
                  canvasRoot.ownerDocument.activeElement instanceof HTMLElement
                    ? (canvasRoot.ownerDocument.activeElement as HTMLElement)
                    : null;
              }}
              overlayClassName="absolute bg-background/40"
              showCloseButton={false}
              size={resultFocus ? "wizard" : focusedBlock?.kind === "map" ? "lg" : "inspector"}
            >
              {recipePath.length > 0 && (
                <Button
                  aria-label="Back to variants"
                  className="ml-3 mt-3"
                  onClick={() => onFocus(recipePath.join("/"))}
                  size="icon-xs"
                  variant="secondary"
                >
                  <Icon.back />
                </Button>
              )}
              <DialogTitle className="sr-only">
                {focusedBlock?.title ?? "Step settings"}
              </DialogTitle>
              {resultFocus && focusedBlock ? (
                <NodeResults
                  block={fromEditorBlock(focusedBlock)}
                  key={focusedPath}
                  onClose={() => onFocus()}
                  projectId={projectId}
                  receipts={receipts.filter((receipt) => receipt.node === focusedBlock.id)}
                  scopes={scopes.filter((scope) => scope.parent === focusedBlock.id)}
                />
              ) : focusedBlock ? (
                <>
                  {invalidEdit && <Alert variant="destructive">{invalidEdit.error}</Alert>}
                  {editor}
                </>
              ) : null}
            </DialogContent>
          )}
        </Dialog>
      </div>
    </CanvasState.Provider>
  );
}
