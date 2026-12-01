// Adapted from AI SDK Agents workflow-canvas; source access recorded in NOTICE.md.

import type { CSSProperties, KeyboardEvent as ReactKeyboardEvent, ReactNode } from "react";
import {
  createContext,
  memo,
  useCallback,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import type {
  ConnectionLineComponentProps,
  Edge,
  EdgeChange,
  EdgeProps,
  FinalConnectionState,
  Node,
  NodeChange,
  NodeProps,
} from "@xyflow/react";
import {
  EdgeLabelRenderer,
  getSmoothStepPath,
  Handle,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useNodesInitialized,
  useNodesState,
  useReactFlow,
  useStore,
} from "@xyflow/react";

import { CORNER_RADIUS } from "@/components/capability-detail/flow/trajectoryRouting";
import { Icon as AppIcon } from "@/components/ui/icons";
import { ComponentIcon } from "./component-icon";

import "@xyflow/react/dist/base.css";

import { cn } from "@/lib/utils";
import type {
  WorkflowStepKind,
  WorkflowStepPort,
  WorkflowStepPortInfo,
  WorkflowStepRun,
  WorkflowStepStatus,
} from "./workflow-step";
import { WorkflowStep } from "./workflow-step";

const Add01Icon = AppIcon.add;
const Delete02Icon = AppIcon.delete;

export type {
  WorkflowStepKind,
  WorkflowStepPort,
  WorkflowStepRun,
  WorkflowStepStatus,
} from "./workflow-step";
export {
  workflowRunFromResult,
  workflowRunFromToolPart,
} from "./workflow-step";

export interface WorkflowCanvasStep {
  asset?: boolean;
  group?: boolean;
  portLabels?: boolean;
  width?: number;
  id: string;
  kind: WorkflowStepKind;
  title?: string;
  detail?: string;
  ref?: string;
  inputs?: readonly WorkflowStepPort[];
  outputs?: readonly WorkflowStepPort[];
  position?: { x: number; y: number };
  config?: Record<string, unknown>;
}

export interface WorkflowCanvasEdge {
  id: string;
  source: string;
  sourcePort?: string;
  target: string;
  targetPort?: string;
}

export interface WorkflowGraph {
  steps: WorkflowCanvasStep[];
  edges: WorkflowCanvasEdge[];
}

export type WorkflowChange =
  | "add"
  | "remove"
  | "move"
  | "connect"
  | "disconnect"
  | "edit"
  | "tidy"
  | "undo"
  | "redo";

const DEFAULT_INPUTS: WorkflowStepPort[] = [{ id: "in" }];
const DEFAULT_OUTPUTS: WorkflowStepPort[] = [{ id: "out" }];
const EMPTY_GRAPH: WorkflowGraph = { edges: [], steps: [] };

const inputsOf = (step: WorkflowCanvasStep): readonly WorkflowStepPort[] =>
  step.inputs ?? DEFAULT_INPUTS;

const outputsOf = (step: WorkflowCanvasStep): readonly WorkflowStepPort[] =>
  step.outputs ?? DEFAULT_OUTPUTS;

interface ResolvedEdge {
  edge: WorkflowCanvasEdge;
  source: WorkflowCanvasStep;
  sourcePort: WorkflowStepPort;
  target: WorkflowCanvasStep;
  targetPort: WorkflowStepPort;
}

const resolveEdges = (graph: WorkflowGraph): ResolvedEdge[] => {
  const byId = new Map(graph.steps.map((step) => [step.id, step]));
  const resolved: ResolvedEdge[] = [];
  for (const edge of graph.edges) {
    const source = byId.get(edge.source);
    const target = byId.get(edge.target);
    if (!source || !target || source === target) {
      continue;
    }
    const outputs = outputsOf(source);
    const inputs = inputsOf(target);
    const sourcePort = edge.sourcePort
      ? outputs.find((port) => port.id === edge.sourcePort)
      : outputs[0];
    const targetPort = edge.targetPort
      ? inputs.find((port) => port.id === edge.targetPort)
      : inputs[0];
    if (sourcePort && targetPort) {
      resolved.push({ edge, source, sourcePort, target, targetPort });
    }
  }
  return resolved;
};

export const workflowOrder = (graph: WorkflowGraph): WorkflowCanvasStep[] => {
  const edges = resolveEdges(graph);
  const state = new Map<string, 0 | 1 | 2>();
  const ordered: WorkflowCanvasStep[] = [];
  const visit = (step: WorkflowCanvasStep) => {
    if (state.get(step.id)) {
      return;
    }
    state.set(step.id, 1);
    for (const { source, target } of edges) {
      if (target.id === step.id && state.get(source.id) !== 1) {
        visit(source);
      }
    }
    state.set(step.id, 2);
    ordered.push(step);
  };
  for (const step of graph.steps) {
    visit(step);
  }
  return ordered;
};

export const workflowNext = (
  graph: WorkflowGraph,
  stepId: string,
  taken?: readonly string[]
): WorkflowCanvasStep[] => {
  const next: WorkflowCanvasStep[] = [];
  for (const { source, sourcePort, target } of resolveEdges(graph)) {
    if (
      source.id === stepId &&
      (taken === undefined || taken.includes(sourcePort.id)) &&
      !next.includes(target)
    ) {
      next.push(target);
    }
  }
  return next;
};

export const workflowUpstream = (graph: WorkflowGraph, stepId: string): WorkflowCanvasStep[] => {
  const edges = resolveEdges(graph);
  const seen = new Set<string>([stepId]);
  const queue = [stepId];
  while (queue.length > 0) {
    const current = queue.shift();
    for (const { source, target } of edges) {
      if (target.id === current && !seen.has(source.id)) {
        seen.add(source.id);
        queue.push(source.id);
      }
    }
  }
  seen.delete(stepId);
  return workflowOrder(graph).filter((step) => seen.has(step.id));
};

export const canConnect = (
  graph: WorkflowGraph,
  edge: Omit<WorkflowCanvasEdge, "id">,
  { allowCycles = false }: { allowCycles?: boolean } = {}
): string | null => {
  const source = graph.steps.find((step) => step.id === edge.source);
  const target = graph.steps.find((step) => step.id === edge.target);
  if (!source || !target) {
    return "That step is gone.";
  }
  if (source.id === target.id) {
    return "A step cannot feed itself.";
  }
  const sourcePort = edge.sourcePort ?? outputsOf(source)[0]?.id;
  const targetPort = edge.targetPort ?? inputsOf(target)[0]?.id;
  if (!sourcePort || !targetPort) {
    return "That step takes nothing in.";
  }
  const exists = resolveEdges(graph).some(
    (entry) =>
      entry.source.id === source.id &&
      entry.target.id === target.id &&
      entry.sourcePort.id === sourcePort &&
      entry.targetPort.id === targetPort
  );
  if (exists) {
    return "Those two are already connected.";
  }
  if (!allowCycles && workflowUpstream(graph, source.id).some((step) => step.id === target.id)) {
    return "That would loop back.";
  }
  return null;
};

const STEP_WIDTH = 280;
const STEP_HEIGHT = 184;
const PORT_TOP = 22;
const GAP_X = 72;
const GAP_Y = 28;

export type WorkflowSizes = Record<string, { width: number; height: number } | undefined>;

export interface WorkflowLayoutOptions {
  gapX?: number;
  gapY?: number;
}

export const layoutWorkflow = (
  graph: WorkflowGraph,
  sizes: WorkflowSizes = {},
  { gapX = GAP_X, gapY = GAP_Y }: WorkflowLayoutOptions = {}
): Record<string, { x: number; y: number }> => {
  const order = workflowOrder(graph);
  const rank = new Map(order.map((step, index) => [step.id, index]));
  // An edge that points back up the order is a loop: it does not set a column.
  const forward = resolveEdges(graph).filter(
    ({ source, target }) => (rank.get(source.id) ?? 0) < (rank.get(target.id) ?? 0)
  );
  const column = new Map<string, number>();
  for (const step of order) {
    let depth = 0;
    for (const { source, target } of forward) {
      if (target.id === step.id) {
        depth = Math.max(depth, (column.get(source.id) ?? 0) + 1);
      }
    }
    column.set(step.id, depth);
  }

  const columns: WorkflowCanvasStep[][] = [];
  for (const step of graph.steps) {
    const depth = column.get(step.id) ?? 0;
    columns[depth] = [...(columns[depth] ?? []), step];
  }

  const sizeOf = (step: WorkflowCanvasStep) => ({
    height: sizes[step.id]?.height ?? STEP_HEIGHT,
    width: sizes[step.id]?.width ?? STEP_WIDTH,
  });
  const positions: Record<string, { x: number; y: number }> = {};
  let x = 0;
  for (const steps of columns) {
    if (!steps) {
      continue;
    }
    // Level with whatever feeds it, branches in the order of their ports.
    const wanted = new Map<string, number>();
    for (const [index, step] of steps.entries()) {
      const feeds = forward.filter(({ target }) => target.id === step.id);
      let top = 0;
      let nudge = 0;
      for (const { source, sourcePort } of feeds) {
        top += positions[source.id]?.y ?? 0;
        nudge += outputsOf(source).indexOf(sourcePort);
      }
      wanted.set(
        step.id,
        feeds.length > 0 ? top / feeds.length + nudge / feeds.length / 1000 : index * 1e6
      );
    }
    const sorted = [...steps].sort((a, b) => (wanted.get(a.id) ?? 0) - (wanted.get(b.id) ?? 0));
    let cursor = Number.NEGATIVE_INFINITY;
    let width = 0;
    for (const step of sorted) {
      const size = sizeOf(step);
      const want = wanted.get(step.id) ?? 0;
      const rooted = forward.some(({ target }) => target.id === step.id);
      const y = Math.max(
        rooted ? Math.round(want) : 0,
        Number.isFinite(cursor) ? cursor : Number.NEGATIVE_INFINITY
      );
      positions[step.id] = { x, y };
      cursor = y + size.height + gapY;
      width = Math.max(width, size.width);
    }
    x += width + gapX;
  }
  return positions;
};

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

const STATUSES: readonly WorkflowStepStatus[] = ["idle", "running", "done", "error", "skipped"];

const finite = (value: unknown): number | undefined =>
  typeof value === "number" && Number.isFinite(value) ? value : undefined;

const text = (value: unknown): string | undefined =>
  typeof value === "string" ? value : undefined;

export const workflowRunsFromMessage = (
  message: { parts?: readonly unknown[] } | undefined,
  type = "data-workflow-step"
): Record<string, WorkflowStepRun> => {
  const runs: Record<string, WorkflowStepRun> = {};
  for (const part of message?.parts ?? []) {
    if (!isRecord(part) || part.type !== type || !isRecord(part.data)) {
      continue;
    }
    const { data } = part;
    const id = text(part.id) ?? text(data.stepId);
    const status = STATUSES.find((entry) => entry === data.status);
    if (!id || !status) {
      continue;
    }
    runs[id] = {
      durationMs: finite(data.durationMs),
      error: text(data.error),
      startedAt: finite(data.startedAt),
      status,
      summary: text(data.summary),
      taken: Array.isArray(data.taken)
        ? data.taken.filter((entry) => typeof entry === "string")
        : undefined,
      tokens: finite(data.tokens),
    };
  }
  return runs;
};

const KIND_TITLE: Record<WorkflowStepKind, string> = {
  condition: "Condition",
  handoff: "Handoff",
  model: "Model call",
  tool: "Tool",
};

const nameOf = (step: WorkflowCanvasStep): string => step.title ?? KIND_TITLE[step.kind];

export const describeWorkflow = (graph: WorkflowGraph): string => {
  if (graph.steps.length === 0) {
    return "An empty workflow.";
  }
  const edges = resolveEdges(graph);
  const sentences: string[] = [];
  for (const step of workflowOrder(graph)) {
    const out = edges.filter(({ source }) => source.id === step.id);
    if (out.length === 0) {
      if (!edges.some(({ target }) => target.id === step.id)) {
        sentences.push(`${nameOf(step)} is not connected.`);
      }
      continue;
    }
    const parts = out.map(({ sourcePort, target }) =>
      sourcePort.label ? `on ${sourcePort.label}, ${nameOf(target)}` : nameOf(target)
    );
    sentences.push(`${nameOf(step)}, then ${parts.join("; ")}.`);
  }
  return sentences.join(" ");
};

export interface WorkflowPickedStep {
  id: string;
  kind: WorkflowStepKind;
  title?: string;
}

export interface WorkflowPickerSlot {
  onPick: (item: WorkflowPickedStep) => void;
  onClose: () => void;
  context?: string;
  autoFocus: boolean;
}

export interface WorkflowInspectorSlot {
  step: WorkflowCanvasStep | null;
  selectedCount: number;
  onChange: (patch: Partial<WorkflowCanvasStep>) => void;
  onClose: () => void;
  upstream: WorkflowCanvasStep[];
  run?: WorkflowStepRun;
  readOnly: boolean;
}

export interface WorkflowCanvasClassNames {
  root?: string;
  flow?: string;
  toolbar?: string;
  picker?: string;
  inspector?: string;
  empty?: string;
  step?: string;
}

export type WorkflowCanvasControls = Pick<
  import("@xyflow/react").ReactFlowInstance,
  "zoomIn" | "zoomOut" | "getViewport" | "setViewport"
> & {
  fitView: (options?: { padding?: number; duration?: number }) => Promise<boolean>;
  reveal: (id: string) => void;
};

export interface WorkflowCanvasProps {
  autoLayout?: boolean;
  graph?: WorkflowGraph;
  defaultGraph?: WorkflowGraph;
  onGraphChange?: (graph: WorkflowGraph, change: WorkflowChange) => void;
  onReady?: (flow: WorkflowCanvasControls) => void;
  initialViewport?: import("@xyflow/react").Viewport;
  runs?: Record<string, WorkflowStepRun>;
  now?: number;
  selectedIds?: readonly string[];
  onSelectedChange?: (ids: string[]) => void;
  readOnly?: boolean;
  allowCycles?: boolean;
  wheel?: "auto" | "pan" | "page";
  followRun?: boolean;
  renderIcon?: (step: WorkflowCanvasStep) => ReactNode;
  renderBody?: (step: WorkflowCanvasStep) => ReactNode;
  renderBelow?: (step: WorkflowCanvasStep) => ReactNode;
  onStepOpen?: (id: string) => void;
  picker?: (props: WorkflowPickerSlot) => ReactNode;
  inspector?: (props: WorkflowInspectorSlot) => ReactNode;
  createStep?: (item: WorkflowPickedStep) => Partial<Omit<WorkflowCanvasStep, "id" | "position">>;
  onRetry?: (stepId: string) => void;
  label?: string;
  className?: string;
  classNames?: WorkflowCanvasClassNames;
  style?: CSSProperties;
}

const THEME_VARS =
  "[--workflow-canvas-accent:var(--info)] [--workflow-canvas-line:var(--foreground)] [--workflow-canvas-running:var(--success)] [--workflow-canvas-dot:var(--border)]";

const FLOW_CSS = `
[data-slot="workflow-canvas"] .react-flow__node { cursor: grab; outline: none; }
[data-slot="workflow-canvas"] .react-flow__node.dragging { cursor: grabbing; }
[data-slot="workflow-canvas"][data-read-only] .react-flow__node { cursor: default; }
[data-slot="workflow-canvas"] .react-flow__node.dragging [data-slot="workflow-step"] { box-shadow: var(--workflow-canvas-popup-shadow); }
[data-slot="workflow-canvas"] .react-flow__node:focus-visible [data-slot="workflow-step"] { outline-color: var(--ring); }
[data-slot="workflow-canvas"] .react-flow__edge { outline: none; }
[data-slot="workflow-canvas"] .react-flow__handle {
  width: 10px; height: 10px; min-width: 0; min-height: 0; border: 0; border-radius: 9999px;
  background: var(--card); box-shadow: 0 0 0 1.5px var(--workflow-step-port);
  transition: scale 150ms ease-out, opacity 150ms ease-out, background-color 200ms ease-out, box-shadow 200ms ease-out;
}
[data-slot="workflow-canvas"] .react-flow__handle::after { content: ""; position: absolute; inset: -8px; border-radius: 9999px; }
[data-slot="workflow-canvas"] .react-flow__handle[data-taken] { background: var(--workflow-step-tone); box-shadow: 0 0 0 1.5px var(--workflow-step-tone); }
[data-slot="workflow-canvas"] .react-flow__handle.connectionindicator { cursor: crosshair; }
[data-slot="workflow-canvas"][data-connecting] .react-flow__handle.target:not([data-blocked]) { scale: 1.4; box-shadow: 0 0 0 1.5px var(--workflow-canvas-accent); }
[data-slot="workflow-canvas"][data-connecting] .react-flow__handle.target[data-blocked],
[data-slot="workflow-canvas"][data-connecting] .react-flow__handle.source:not(.connectingfrom) { opacity: 0.35; }
[data-slot="workflow-canvas"] .react-flow__selection,
[data-slot="workflow-canvas"] .react-flow__nodesselection-rect {
  border-radius: var(--radius); border: 1px solid var(--workflow-canvas-accent);
  background: color-mix(in oklab, var(--workflow-canvas-accent) 8%, transparent);
}
[data-slot="workflow-canvas"] .react-flow__attribution { background: transparent; font-size: 10px; opacity: 0.55; }
@media (hover: hover) and (pointer: fine) {
  [data-slot="workflow-canvas"]:not([data-connecting]) .react-flow__handle.connectionindicator:hover { scale: 1.3; }
}
@keyframes workflow-canvas-dash { to { stroke-dashoffset: -100; } }
@media (prefers-reduced-motion: reduce) {
  [data-slot="workflow-canvas"] .react-flow__handle { transition: none; }
}
`;

const FOCUS_CLASS = "focus-visible:ring-2 focus-visible:ring-ring/50  focus-visible:outline-none";

const EASE_CLASS = "ease-[cubic-bezier(0.25,1,0.5,1)]";
// Opacity only: React Flow measures port positions while a step enters, and a scaled or shifted
// step would leave its lines attached short of the ports. The backwards fill keeps a staggered
// step hidden until its own delay has passed.
const ENTER_CLASS = cn(
  "animate-in fill-mode-backwards duration-300 fade-in-0 motion-reduce:animate-none",
  EASE_CLASS
);
const LEAVE_CLASS = "scale-[0.98] opacity-0 duration-[160ms]";

const ease = (t: number): number => 1 - (1 - t) ** 4;

const MIN_ZOOM = 0.25;
const MAX_ZOOM = 1;
const FIT_FLOOR = 0.65;
const FIT_EDGE = 32;
const HISTORY_LIMIT = 50;
const EDIT_MERGE_MS = 900;
const VIRTUALIZE_AFTER = 60;
const EXIT_MS = 160;
const ENTER_STAGGER_MS = 40;
const ENTER_STAGGER_MAX_MS = 240;
const REFIT_MS = 300;
const PICKER_EXIT_MS = 100;
const INSPECTOR_EXIT_MS = 150;
const HOVER_IN_MS = 80;
const HOVER_OUT_MS = 140;
const FOLLOW_REST_MS = 3000;
const NOTICE_MS = 1600;
const TIDY_MS = 300;
const WIDE_PX = 640;

const prefersReducedMotion = (): boolean =>
  typeof window !== "undefined" &&
  typeof window.matchMedia === "function" &&
  window.matchMedia("(prefers-reduced-motion: reduce)").matches;

const duration = (ms: number): number => (prefersReducedMotion() ? 0 : ms);

const uniqueId = (base: string, taken: ReadonlySet<string>): string => {
  const stem = base.trim() === "" ? "step" : base;
  if (!taken.has(stem)) {
    return stem;
  }
  let index = 2;
  while (taken.has(`${stem}-${index}`)) {
    index += 1;
  }
  return `${stem}-${index}`;
};

const edgeId = (edge: Omit<WorkflowCanvasEdge, "id">): string =>
  `${edge.source}:${edge.sourcePort ?? ""}->${edge.target}:${edge.targetPort ?? ""}`;

const samePosition = (
  a: { x: number; y: number } | undefined,
  b: { x: number; y: number } | undefined
): boolean => a?.x === b?.x && a?.y === b?.y;

const isTyping = (target: EventTarget | null): boolean =>
  target instanceof HTMLElement &&
  (target.isContentEditable ||
    target.tagName === "INPUT" ||
    target.tagName === "TEXTAREA" ||
    target.tagName === "SELECT");

type StepNodeData = { step: WorkflowCanvasStep; placed: boolean };
type StepNode = Node<StepNodeData, "step">;

type EdgeState = "idle" | "lit" | "active" | "skipped";
type FlowEdgeData = { state: EdgeState };
type FlowEdge = Edge<FlowEdgeData, "flow">;

interface PickerRequest {
  anchor: { x: number; y: number };
  position?: { x: number; y: number };
  from?: { stepId: string; portId: string };
  edgeId?: string;
  context?: string;
  instant: boolean;
}

interface CanvasBridge {
  readOnly: boolean;
  canAdd: boolean;
  renderIcon?: (step: WorkflowCanvasStep) => ReactNode;
  renderBody?: (step: WorkflowCanvasStep) => ReactNode;
  renderBelow?: (step: WorkflowCanvasStep) => ReactNode;
  onStepOpen?: (id: string) => void;
  retry?: (stepId: string) => void;
  stepClassName?: string;
  connected: ReadonlySet<string>;
  blocked: ReadonlySet<string>;
  // Entering ids and the delay, in ms, before each one's entrance starts.
  entered: ReadonlyMap<string, number>;
  leaving: ReadonlySet<string>;
  hoveredEdge: string | null;
  addFromPort: (stepId: string, portId: string, button: HTMLElement, instant: boolean) => void;
  insertOnEdge: (edge: string, button: HTMLElement, instant: boolean) => void;
  removeEdge: (edge: string) => void;
  holdEdge: (edge: string | null) => void;
}

const BridgeContext = createContext<CanvasBridge | null>(null);
const RunsContext = createContext<{
  runs: Record<string, WorkflowStepRun>;
  now: number | undefined;
}>({ now: undefined, runs: {} });

const useBridge = (): CanvasBridge => {
  const bridge = useContext(BridgeContext);
  if (!bridge) {
    throw new Error("Workflow Canvas parts must render inside WorkflowCanvas.");
  }
  return bridge;
};

const sameRun = (a: WorkflowStepRun | undefined, b: WorkflowStepRun | undefined): boolean =>
  a === b ||
  (a !== undefined &&
    b !== undefined &&
    a.status === b.status &&
    a.label === b.label &&
    a.durationMs === b.durationMs &&
    a.startedAt === b.startedAt &&
    a.tokens === b.tokens &&
    a.summary === b.summary &&
    a.error === b.error &&
    (a.taken ?? []).join("\n") === (b.taken ?? []).join("\n"));

interface StepCardProps {
  step: WorkflowCanvasStep;
  run: WorkflowStepRun | undefined;
  now: number | undefined;
  selected: boolean;
  placed: boolean;
  blocked: boolean;
  entering: boolean;
  enterDelay: number;
  leaving: boolean;
  connectedKey: string;
  bridge: CanvasBridge;
}

const StepCard = memo(
  ({
    step,
    run,
    now,
    selected,
    placed,
    blocked,
    entering,
    enterDelay,
    leaving,
    connectedKey,
    bridge,
  }: StepCardProps) => {
    const connected = new Set(connectedKey === "" ? [] : connectedKey.split("\n"));
    const name = nameOf(step);
    const renderPort = (port: WorkflowStepPortInfo) => (
      <>
        <Handle
          data-blocked={blocked ? "" : undefined}
          data-taken={port.taken ? "" : undefined}
          id={port.id}
          isConnectable={!bridge.readOnly}
          position={port.side === "in" ? Position.Left : Position.Right}
          type={port.side === "in" ? "target" : "source"}
        />
        {port.side === "out" && bridge.canAdd && !bridge.readOnly && !connected.has(port.id) ? (
          <button
            aria-label={
              port.label ? `Add a step on ${port.label}, after ${name}` : `Add a step after ${name}`
            }
            className={cn(
              "nodrag nopan absolute top-0 left-3 inline-flex size-4.5 -translate-y-1/2 cursor-pointer items-center justify-center rounded-sm border-0 bg-card p-0 text-muted-foreground  transition-[color,scale,opacity] duration-150 ease-out after:absolute after:-inset-1.5 after:content-[''] hover:text-card-foreground active:scale-[0.94] in-[[data-connecting]]:pointer-events-none in-[[data-connecting]]:opacity-0 motion-reduce:transition-none",
              FOCUS_CLASS
            )}
            data-slot="workflow-canvas-add-port"
            onClick={(event) => {
              bridge.addFromPort(step.id, port.id, event.currentTarget, event.detail === 0);
            }}
            type="button"
          >
            <ComponentIcon
              aria-hidden="true"
              className="size-3"
              icon={Add01Icon}
              strokeWidth={2.5}
            />
          </button>
        ) : null}
      </>
    );

    if (step.group) {
      return (
        <div style={{ width: step.width ?? STEP_WIDTH }}>
          <div
            aria-label={name}
            className={cn(
              "relative rounded-md border border-border p-3 transition-[opacity,scale] ease-out motion-reduce:transition-none",
              !placed && "opacity-0",
              entering && ENTER_CLASS,
              leaving && LEAVE_CLASS
            )}
            data-slot="workflow-group"
            role="group"
            style={{
              animationDelay: entering ? `${enterDelay}ms` : undefined,
              width: step.width ?? STEP_WIDTH,
            }}
          >
            {bridge.renderBody?.(step)}
            {step.inputs?.map((port, index) => (
              <span
                className="absolute left-0 top-5 size-0"
                key={port.id}
                style={{ marginTop: index * 14 }}
              >
                {renderPort({ ...port, side: "in", taken: false })}
              </span>
            ))}
            {step.outputs?.map((port, index) => (
              <span
                className="absolute right-0 top-10 size-0"
                key={port.id}
                style={{ marginTop: index * 14 }}
              >
                {renderPort({ ...port, side: "out", taken: false })}
              </span>
            ))}
          </div>
          {bridge.renderBelow?.(step)}
        </div>
      );
    }

    return (
      <div style={{ width: step.width ?? STEP_WIDTH }}>
        <WorkflowStep
          className={cn(
            "transition-[box-shadow,opacity,outline-color,scale]",
            !placed && "opacity-0",
            entering && ENTER_CLASS,
            leaving && LEAVE_CLASS,
            bridge.stepClassName
          )}
          classNames={step.asset ? { root: "bg-muted" } : undefined}
          detail={step.detail}
          icon={bridge.renderIcon?.(step)}
          inputs={step.inputs}
          kind={step.kind}
          now={now}
          onRetry={
            bridge.retry && !bridge.readOnly
              ? () => {
                  bridge.retry?.(step.id);
                }
              : undefined
          }
          onSelect={bridge.onStepOpen ? () => bridge.onStepOpen?.(step.id) : undefined}
          outputs={step.outputs}
          portLabels={step.portLabels}
          renderPort={renderPort}
          run={run}
          selected={selected}
          style={{
            animationDelay: entering ? `${enterDelay}ms` : undefined,
            width: step.width,
          }}
          title={step.title}
        >
          {bridge.renderBody?.(step)}
        </WorkflowStep>
        {bridge.renderBelow?.(step)}
      </div>
    );
  },
  (a, b) =>
    a.step === b.step &&
    a.selected === b.selected &&
    a.placed === b.placed &&
    a.blocked === b.blocked &&
    a.entering === b.entering &&
    a.enterDelay === b.enterDelay &&
    a.leaving === b.leaving &&
    a.connectedKey === b.connectedKey &&
    a.now === b.now &&
    a.bridge.readOnly === b.bridge.readOnly &&
    a.bridge.canAdd === b.bridge.canAdd &&
    a.bridge.renderIcon === b.bridge.renderIcon &&
    a.bridge.renderBody === b.bridge.renderBody &&
    a.bridge.renderBelow === b.bridge.renderBelow &&
    a.bridge.onStepOpen === b.bridge.onStepOpen &&
    a.bridge.retry === b.bridge.retry &&
    a.bridge.stepClassName === b.bridge.stepClassName &&
    sameRun(a.run, b.run)
);
StepCard.displayName = "WorkflowCanvasStepCard";

const StepNodeView = ({ id, data, selected }: NodeProps<StepNode>) => {
  const bridge = useBridge();
  const { now, runs } = useContext(RunsContext);
  const prefix = `${id}:`;
  const connectedKey = [...bridge.connected]
    .filter((key) => key.startsWith(prefix))
    .map((key) => key.slice(prefix.length))
    .join("\n");
  return (
    <StepCard
      blocked={bridge.blocked.has(id)}
      bridge={bridge}
      connectedKey={connectedKey}
      enterDelay={bridge.entered.get(id) ?? 0}
      entering={bridge.entered.has(id)}
      leaving={bridge.leaving.has(id)}
      now={now}
      placed={data.placed}
      run={runs[id]}
      selected={selected}
      step={data.step}
    />
  );
};

const EDGE_BUTTON_CLASS = cn(
  "relative inline-flex size-4.5 cursor-pointer items-center justify-center rounded-sm border-0 bg-transparent p-0 text-muted-foreground transition-[color,background-color,scale] duration-150 ease-out after:absolute after:-inset-1.5 after:content-[''] hover:bg-accent hover:text-card-foreground active:scale-[0.94] motion-reduce:transition-none",
  FOCUS_CLASS
);

const FlowEdgeView = memo(
  ({
    id,
    sourceX,
    sourceY,
    targetX,
    targetY,
    sourcePosition,
    targetPosition,
    data,
    selected,
  }: EdgeProps<FlowEdge>) => {
    const bridge = useBridge();
    const [path, labelX, labelY] = getSmoothStepPath({
      borderRadius: CORNER_RADIUS,
      sourcePosition,
      sourceX,
      sourceY,
      targetPosition,
      targetX,
      targetY,
    });
    const state = data?.state ?? "idle";
    const running = state === "active";
    const leaving = bridge.leaving.has(id);
    const entering = bridge.entered.has(id);
    const hovered = bridge.hoveredEdge === id;
    const tools = !bridge.readOnly && !leaving && (hovered || selected);

    return (
      <>
        <g
          className={cn(
            "transition-opacity duration-200 ease-out motion-reduce:transition-none",
            state === "skipped" && "opacity-45",
            entering &&
              "animate-in fill-mode-backwards duration-300 fade-in-0 motion-reduce:animate-none",
            leaving && "opacity-0 duration-[160ms]"
          )}
          data-slot="workflow-canvas-edge"
          data-state={state}
          style={entering ? { animationDelay: `${bridge.entered.get(id) ?? 0}ms` } : undefined}
        >
          <path
            className="react-flow__edge-interaction"
            d={path}
            fill="none"
            stroke="transparent"
            strokeWidth={22}
          />
          <path
            className={cn(
              "fill-none transition-[stroke,stroke-width,stroke-dashoffset] duration-150 ease-out [stroke-dasharray:1_1.1] [stroke-dashoffset:0] [stroke-linecap:round] motion-reduce:transition-none",
              selected
                ? "stroke-(--workflow-canvas-accent) [stroke-width:2]"
                : "stroke-(--workflow-canvas-line) [stroke-width:1.5]",
              // A new line draws itself out from the port it left.
              entering && "duration-[250ms] starting:[stroke-dashoffset:1]"
            )}
            d={path}
            pathLength={1}
          />
          <path
            className="fill-none [stroke-width:1.5] [stroke-dasharray:1_1.1] [stroke-linecap:round] motion-reduce:transition-none"
            d={path}
            pathLength={1}
            style={{
              opacity: running && !selected ? 1 : 0,
              stroke: "var(--workflow-canvas-running)",
              strokeDashoffset: running ? 0 : 1,
              // Running draws along the line. Settling only fades.
              transition: running
                ? "stroke-dashoffset 350ms ease-out, opacity 150ms ease-out"
                : "opacity 200ms ease-out, stroke-dashoffset 0s 200ms",
            }}
          />
          {state === "active" ? (
            <path
              className="animate-[workflow-canvas-dash_1.2s_linear_infinite] fill-none [stroke-width:3] [stroke-dasharray:9_91] [stroke-linecap:round] motion-reduce:hidden"
              d={path}
              pathLength={100}
              style={{ stroke: "var(--workflow-canvas-running)" }}
            />
          ) : null}
        </g>
        {tools ? (
          <EdgeLabelRenderer>
            <div
              className={cn(
                "nodrag nopan pointer-events-auto absolute flex items-center gap-0.5 rounded-sm bg-card p-0.5  transition-[opacity,scale] duration-[120ms] ease-out motion-reduce:transition-none starting:scale-90 starting:opacity-0"
              )}
              data-slot="workflow-canvas-edge-tools"
              onPointerEnter={() => {
                bridge.holdEdge(id);
              }}
              onPointerLeave={() => {
                bridge.holdEdge(null);
              }}
              style={{
                transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)`,
              }}
            >
              {bridge.canAdd ? (
                <button
                  aria-label="Add a step here"
                  className={EDGE_BUTTON_CLASS}
                  onClick={(event) => {
                    bridge.insertOnEdge(id, event.currentTarget, event.detail === 0);
                  }}
                  type="button"
                >
                  <ComponentIcon
                    aria-hidden="true"
                    className="size-3"
                    icon={Add01Icon}
                    strokeWidth={2.5}
                  />
                </button>
              ) : null}
              {selected || !bridge.canAdd ? (
                <button
                  aria-label="Remove this connection"
                  className={EDGE_BUTTON_CLASS}
                  onClick={() => {
                    bridge.removeEdge(id);
                  }}
                  type="button"
                >
                  <ComponentIcon
                    aria-hidden="true"
                    className="size-3"
                    icon={Delete02Icon}
                    strokeWidth={2}
                  />
                </button>
              ) : null}
            </div>
          </EdgeLabelRenderer>
        ) : null}
      </>
    );
  }
);
FlowEdgeView.displayName = "WorkflowCanvasEdge";

const ConnectionLine = ({
  fromX,
  fromY,
  fromPosition,
  toX,
  toY,
  toPosition,
}: ConnectionLineComponentProps) => {
  const [path] = getSmoothStepPath({
    borderRadius: CORNER_RADIUS,
    sourcePosition: fromPosition,
    sourceX: fromX,
    sourceY: fromY,
    targetPosition: toPosition,
    targetX: toX,
    targetY: toY,
  });
  return (
    <path
      className="fill-none stroke-(--workflow-canvas-accent) [stroke-width:1.5] [stroke-linecap:round]"
      d={path}
    />
  );
};

const NODE_TYPES = { step: StepNodeView };
const EDGE_TYPES = { flow: FlowEdgeView };
const PRO_OPTIONS = { hideAttribution: false };
const MULTI_SELECT_KEYS = ["Meta", "Control", "Shift"];
const DELETE_KEYS = ["Backspace", "Delete"];

const TOOL_BUTTON_CLASS = cn(
  "relative inline-flex h-6 flex-none cursor-pointer items-center gap-1 rounded-sm border-0 bg-transparent px-2.5 text-xs leading-none font-medium text-card-foreground transition-[background-color,scale] duration-150 ease-out after:absolute after:inset-x-0 after:-inset-y-2 after:content-[''] hover:bg-accent active:scale-[0.96] disabled:pointer-events-none disabled:opacity-50 motion-reduce:transition-none",
  FOCUS_CLASS
);

const ZoomButton = ({ onFit }: { onFit: () => void }) => {
  const zoom = useStore((store) => Math.round(store.transform[2] * 100));
  return (
    <button
      aria-label={`Zoom ${zoom}%. Fit the workflow in view`}
      className={cn(TOOL_BUTTON_CLASS, "w-12 justify-center px-0 tabular-nums")}
      data-slot="workflow-canvas-fitCanvas"
      onClick={onFit}
      title="Fit in view"
      type="button"
    >
      {zoom}%
    </button>
  );
};

type Presence = "open" | "closed" | "gone";

const usePresence = (open: boolean, exitMs: number): Presence => {
  const [presence, setPresence] = useState<Presence>(open ? "open" : "gone");
  if (open && presence !== "open") {
    setPresence("open");
  }
  if (!open && presence === "open") {
    setPresence("closed");
  }
  useEffect(() => {
    if (presence !== "closed") {
      return;
    }
    const timer = setTimeout(() => {
      setPresence("gone");
    }, exitMs);
    return () => {
      clearTimeout(timer);
    };
  }, [presence, exitMs]);
  return presence;
};

const useLast = <T,>(value: T | null): T | null => {
  const [last, setLast] = useState(value);
  if (value !== null && value !== last) {
    setLast(value);
    return value;
  }
  return value ?? last;
};

const PICKER_MARGIN = 8;
const NOT_ID = /[^a-zA-Z0-9_-]/g;

const PickerLayer = ({
  children,
  className,
  request,
  state,
}: {
  children: ReactNode;
  className?: string;
  request: PickerRequest;
  state: Presence;
}) => {
  const ref = useRef<HTMLDivElement>(null);
  const [place, setPlace] = useState<{
    left: number;
    top: number;
    origin: string;
  } | null>(null);

  useLayoutEffect(() => {
    const element = ref.current;
    const host = element?.offsetParent;
    if (!element || !(host instanceof HTMLElement)) {
      return;
    }
    const width = element.offsetWidth;
    const height = element.offsetHeight;
    const flipX =
      request.anchor.x + width + PICKER_MARGIN > host.clientWidth &&
      request.anchor.x - width >= PICKER_MARGIN;
    const flipY =
      request.anchor.y + height + PICKER_MARGIN > host.clientHeight &&
      request.anchor.y - height >= PICKER_MARGIN;
    const left = flipX ? request.anchor.x - width : request.anchor.x;
    const top = flipY ? request.anchor.y - height : request.anchor.y;
    setPlace({
      left: Math.max(PICKER_MARGIN, Math.min(left, host.clientWidth - width - PICKER_MARGIN)),
      origin: `${flipY ? "bottom" : "top"} ${flipX ? "right" : "left"}`,
      top: Math.max(PICKER_MARGIN, Math.min(top, host.clientHeight - height - PICKER_MARGIN)),
    });
  }, [request.anchor.x, request.anchor.y]);

  return (
    <div
      className={cn(
        "absolute z-30 transition-[opacity,scale] ease-out motion-reduce:transition-none",
        state === "open"
          ? "scale-100 opacity-100 duration-150 starting:scale-[0.96] starting:opacity-0"
          : "pointer-events-none scale-[0.96] opacity-0 duration-100",
        request.instant && "transition-none",
        className
      )}
      data-slot="workflow-canvas-picker"
      data-state={state}
      ref={ref}
      style={{
        left: place?.left ?? request.anchor.x,
        top: place?.top ?? request.anchor.y,
        transformOrigin: place?.origin ?? "top left",
        visibility: place ? undefined : "hidden",
      }}
    >
      {children}
    </div>
  );
};

interface History {
  past: WorkflowGraph[];
  future: WorkflowGraph[];
  merge: { key: string; at: number } | null;
}

const CanvasInner = ({
  autoLayout = false,
  graph: graphProp,
  onReady,
  initialViewport,
  renderBody,
  renderBelow,
  onStepOpen,
  defaultGraph,
  onGraphChange,
  runs,
  now,
  selectedIds,
  onSelectedChange,
  readOnly = false,
  allowCycles = false,
  wheel = "auto",
  followRun = true,
  renderIcon,
  picker,
  inspector,
  createStep,
  onRetry,
  label = "Workflow",
  className,
  classNames,
  style,
}: WorkflowCanvasProps) => {
  const flow = useReactFlow<StepNode, FlowEdge>();
  const baseId = useId();
  const readyCallback = useRef(onReady);
  readyCallback.current = onReady;
  const rootRef = useRef<HTMLDivElement>(null);
  const inspectorRef = useRef<HTMLDivElement>(null);

  const [inner, setInner] = useState(defaultGraph ?? EMPTY_GRAPH);
  const graph = graphProp ?? inner;
  const graphRef = useRef(graph);
  graphRef.current = graph;

  const history = useRef<History>({ future: [], merge: null, past: [] });
  const placed = useRef<Record<string, { x: number; y: number }>>({});
  const tween = useRef<number | null>(null);
  const userMoved = useRef(false);
  const lastUserMove = useRef(0);
  const dragging = useRef(false);

  const [nodes, setNodes, onNodesChange] = useNodesState<StepNode>([]);
  const [selectedEdges, setSelectedEdges] = useState<ReadonlySet<string>>(() => new Set());
  const [ready, setReady] = useState(false);
  const restored = useRef(false);
  useEffect(() => {
    if (ready && initialViewport && !restored.current) {
      restored.current = true;
      void flow.setViewport(initialViewport);
    }
  }, [ready, initialViewport, flow]);
  const [active, setActive] = useState(false);
  const [coarse, setCoarse] = useState(false);
  const [connecting, setConnecting] = useState<ReadonlySet<string> | null>(null);
  const [entered, setEntered] = useState<ReadonlyMap<string, number>>(() => new Map());
  const [leaving, setLeaving] = useState<ReadonlySet<string>>(() => new Set());
  const [hoveredEdge, setHoveredEdge] = useState<string | null>(null);
  const hoverTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [pickerRequest, setPickerRequest] = useState<PickerRequest | null>(null);
  const [notice, setNotice] = useState<{
    x: number;
    y: number;
    text: string;
    key: number;
    fading: boolean;
  } | null>(null);
  const [inspectorClosed, setInspectorClosed] = useState<string | null>(null);

  const onRetryRef = useRef(onRetry);
  onRetryRef.current = onRetry;
  const retryStep = useCallback((id: string) => {
    onRetryRef.current?.(id);
  }, []);
  const retry = onRetry ? retryStep : undefined;

  const initialized = useNodesInitialized();
  const canAdd = Boolean(picker) && !readOnly;

  const commit = useCallback(
    (next: WorkflowGraph, change: WorkflowChange, mergeKey?: string) => {
      const record = history.current;
      const current = graphRef.current;
      if (change !== "undo" && change !== "redo") {
        const at = Date.now();
        const merging =
          mergeKey !== undefined &&
          record.merge?.key === mergeKey &&
          at - record.merge.at < EDIT_MERGE_MS;
        if (!merging) {
          record.past = [...record.past, current].slice(-HISTORY_LIMIT);
        }
        record.future = [];
        record.merge = mergeKey === undefined ? null : { at, key: mergeKey };
      }
      graphRef.current = next;
      setInner(next);
      onGraphChange?.(next, change);
    },
    [onGraphChange]
  );

  const undo = useCallback(() => {
    const record = history.current;
    const previous = record.past.at(-1);
    if (!previous || dragging.current) {
      return;
    }
    record.past = record.past.slice(0, -1);
    record.future = [...record.future, graphRef.current];
    record.merge = null;
    commit(previous, "undo");
  }, [commit]);

  const redo = useCallback(() => {
    const record = history.current;
    const next = record.future.at(-1);
    if (!next || dragging.current) {
      return;
    }
    record.future = record.future.slice(0, -1);
    record.past = [...record.past, graphRef.current];
    record.merge = null;
    commit(next, "redo");
  }, [commit]);

  // Another workflow was loaded: its history is not this one's.
  const stepKey = graph.steps.map((step) => step.id).join("\n");
  const [seenKey, setSeenKey] = useState(stepKey);
  if (seenKey !== stepKey) {
    setSeenKey(stepKey);
    const before = new Set(seenKey.split("\n"));
    if (seenKey !== "" && !graph.steps.some((step) => before.has(step.id))) {
      history.current = { future: [], merge: null, past: [] };
      placed.current = {};
      userMoved.current = false;
    }
  }

  const cancelTween = useCallback(() => {
    if (tween.current !== null) {
      cancelAnimationFrame(tween.current);
      tween.current = null;
    }
  }, []);

  const markEntered = useCallback(
    (ids: readonly string[], delays?: ReadonlyMap<string, number>) => {
      const batch = new Map(ids.map((id) => [id, delays?.get(id) ?? 0]));
      setEntered(batch);
      // The class only has to be there for the entrance.
      setTimeout(
        () => {
          setEntered((current) => (current === batch ? new Map() : current));
        },
        Math.max(0, ...batch.values()) + 400
      );
    },
    []
  );

  const nodesRef = useRef(nodes);
  nodesRef.current = nodes;
  const leavingRef = useRef(leaving);
  leavingRef.current = leaving;
  // Steps a graph update removed, kept on the canvas while they fade.
  const ghosts = useRef(new Set<string>());

  useEffect(() => {
    if (tween.current !== null) {
      return;
    }
    const live = new Set(graph.steps.map((step) => step.id));
    const shown = nodesRef.current;
    const departing = shown
      .filter(
        (node) =>
          !live.has(node.id) &&
          node.data.placed &&
          !leavingRef.current.has(node.id) &&
          !ghosts.current.has(node.id)
      )
      .map((node) => node.id);
    // Another workflow replaces this one outright; only a change within a workflow fades.
    if (
      departing.length > 0 &&
      shown.some((node) => live.has(node.id)) &&
      !prefersReducedMotion()
    ) {
      for (const id of departing) {
        ghosts.current.add(id);
      }
      setLeaving((current) => new Set([...current, ...departing]));
      setTimeout(() => {
        for (const id of departing) {
          ghosts.current.delete(id);
        }
        const kept = new Set(graphRef.current.steps.map((step) => step.id));
        setNodes((all) => all.filter((node) => kept.has(node.id) || ghosts.current.has(node.id)));
        setLeaving((current) => new Set([...current].filter((id) => !departing.includes(id))));
      }, EXIT_MS);
    }
    setNodes((current) => {
      const byId = new Map(current.map((node) => [node.id, node]));
      const fading = current.filter((node) => !live.has(node.id) && ghosts.current.has(node.id));
      let changed = current.length !== graph.steps.length + fading.length;
      const next = graph.steps.map((step): StepNode => {
        const existing = byId.get(step.id);
        const position = step.position ?? placed.current[step.id];
        if (!existing) {
          changed = true;
          return {
            data: { placed: position !== undefined, step },
            id: step.id,
            position: position ?? { x: 0, y: 0 },
            type: "step",
          };
        }
        const moved =
          position !== undefined &&
          !existing.dragging &&
          !samePosition(position, existing.position);
        const isPlaced = existing.data.placed || position !== undefined;
        if (!moved && existing.data.step === step && existing.data.placed === isPlaced) {
          return existing;
        }
        changed = true;
        return {
          ...existing,
          data: { placed: isPlaced, step },
          position: moved && position ? position : existing.position,
        };
      });
      next.push(...fading);
      if (!changed && next.every((node, index) => node === current[index])) {
        return current;
      }
      return next;
    });
  }, [graph.steps, setNodes]);

  const fitCanvas = useCallback(
    (
      ms: number,
      whole = false,
      bounds?: { x: number; y: number; width: number; height: number }
    ) => {
      const root = rootRef.current;
      const box = bounds ?? flow.getNodesBounds(flow.getNodes());
      if (!root || box.width <= 0 || box.height <= 0) {
        return;
      }
      const width = root.clientWidth;
      const height = root.clientHeight;
      const roomX = Math.max(1, width - 2 * FIT_EDGE);
      const roomY = Math.max(1, height - 2 * FIT_EDGE);
      const fitted = Math.min(roomX / box.width, roomY / box.height, MAX_ZOOM);
      const zoom = Math.max(fitted, whole ? MIN_ZOOM : FIT_FLOOR);
      const x =
        box.width * zoom <= roomX + 1
          ? (width - box.width * zoom) / 2 - box.x * zoom
          : FIT_EDGE - box.x * zoom;
      const y =
        box.height * zoom <= roomY + 1
          ? (height - box.height * zoom) / 2 - box.y * zoom
          : FIT_EDGE - box.y * zoom;
      flow.setViewport({ x, y, zoom }, { duration: duration(ms), ease });
    },
    [flow]
  );

  const measuredSizes = useCallback((): WorkflowSizes => {
    const sizes: WorkflowSizes = {};
    for (const node of flow.getNodes()) {
      if (node.measured?.width && node.measured.height) {
        sizes[node.id] = {
          height: node.measured.height,
          width: node.measured.width,
        };
      }
    }
    return sizes;
  }, [flow]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: newly streamed step identities require a layout pass after measurement.
  useEffect(() => {
    if (!initialized) {
      return;
    }
    const current = graphRef.current;
    const missing = current.steps.filter((step) => !step.position && !placed.current[step.id]);
    if (missing.length > 0) {
      const sizes = measuredSizes();
      if (missing.length === current.steps.length) {
        Object.assign(placed.current, layoutWorkflow(current, sizes));
      } else {
        const taken = flow
          .getNodes()
          .filter((node) => !missing.some((step) => step.id === node.id));
        let bottom = Math.max(
          0,
          ...taken.map((node) => node.position.y + (node.measured?.height ?? STEP_HEIGHT))
        );
        for (const step of missing) {
          const feed = resolveEdges(current).find(({ target }) => target.id === step.id);
          const from = feed ? taken.find((node) => node.id === feed.source.id) : undefined;
          placed.current[step.id] = from
            ? {
                x: from.position.x + (from.measured?.width ?? STEP_WIDTH) + GAP_X,
                y: bottom + (bottom > 0 ? GAP_Y : 0),
              }
            : { x: 0, y: bottom + (bottom > 0 ? GAP_Y : 0) };
          bottom = placed.current[step.id].y + (sizes[step.id]?.height ?? STEP_HEIGHT);
        }
      }
      setNodes((all) =>
        all.map((node) => {
          const position = placed.current[node.id];
          return position && !node.data.placed
            ? { ...node, data: { ...node.data, placed: true }, position }
            : node;
        })
      );
      const delays = new Map<string, number>();
      for (const [index, step] of missing.entries()) {
        delays.set(step.id, Math.min(index * ENTER_STAGGER_MS, ENTER_STAGGER_MAX_MS));
      }
      // A line appears with the later of the two steps it joins.
      for (const edge of current.edges) {
        if (delays.has(edge.source) || delays.has(edge.target)) {
          delays.set(edge.id, Math.max(delays.get(edge.source) ?? 0, delays.get(edge.target) ?? 0));
        }
      }
      markEntered([...delays.keys()], delays);
    }
    if (!ready || (missing.length > 0 && !userMoved.current)) {
      const frame = requestAnimationFrame(() => {
        fitCanvas(ready ? REFIT_MS : 0);
        setReady(true);
      });
      return () => {
        cancelAnimationFrame(frame);
      };
    }
  }, [initialized, stepKey, fitCanvas, flow, markEntered, measuredSizes, ready, setNodes]);

  const measurements = nodes
    .map((node) => `${node.id}:${node.measured?.width}:${node.measured?.height}`)
    .join(";");
  // Reflow after inline expansion while keeping the viewport under the user's control.
  // biome-ignore lint/correctness/useExhaustiveDependencies: measurements are the layout invalidation key.
  useEffect(() => {
    if (!autoLayout || !initialized) return;
    const positions = layoutWorkflow(graphRef.current, measuredSizes());
    placed.current = positions;
    setNodes((all) =>
      all.map((node) =>
        samePosition(node.position, positions[node.id])
          ? node
          : { ...node, position: positions[node.id] }
      )
    );
  }, [autoLayout, initialized, measurements, measuredSizes, setNodes]);

  // A canvas that changes size refits, unless the view was moved by hand.
  useEffect(() => {
    const root = rootRef.current;
    if (!root || typeof ResizeObserver === "undefined") {
      return;
    }
    let frame = 0;
    let first = true;
    const observer = new ResizeObserver(() => {
      if (first) {
        first = false;
        return;
      }
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        if (!userMoved.current) {
          fitCanvas(0);
        }
      });
    });
    observer.observe(root);
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
    };
  }, [fitCanvas]);

  useEffect(() => {
    if (typeof window.matchMedia !== "function") {
      return;
    }
    const query = window.matchMedia("(pointer: coarse)");
    const read = () => {
      setCoarse(query.matches);
    };
    read();
    query.addEventListener("change", read);
    return () => {
      query.removeEventListener("change", read);
    };
  }, []);

  const selected = useMemo(
    () => nodes.filter((node) => node.selected).map((node) => node.id),
    [nodes]
  );
  const selectedKey = selected.join("\n");
  const reported = useRef(selectedKey);
  useEffect(() => {
    if (reported.current !== selectedKey) {
      reported.current = selectedKey;
      onSelectedChange?.(selectedKey === "" ? [] : selectedKey.split("\n"));
    }
  }, [selectedKey, onSelectedChange]);

  const wantedKey = selectedIds?.join("\n");
  useEffect(() => {
    if (wantedKey === undefined) {
      return;
    }
    const wanted = new Set(wantedKey === "" ? [] : wantedKey.split("\n"));
    setNodes((all) =>
      all.some((node) => Boolean(node.selected) !== wanted.has(node.id))
        ? all.map((node) =>
            Boolean(node.selected) === wanted.has(node.id)
              ? node
              : { ...node, selected: wanted.has(node.id) }
          )
        : all
    );
  }, [wantedKey, setNodes]);

  const select = useCallback(
    (ids: readonly string[]) => {
      const wanted = new Set(ids);
      setNodes((all) =>
        all.map((node) =>
          Boolean(node.selected) === wanted.has(node.id)
            ? node
            : { ...node, selected: wanted.has(node.id) }
        )
      );
      setSelectedEdges(new Set());
    },
    [setNodes]
  );

  const remove = useCallback(
    (stepIds: readonly string[], edgeIds: readonly string[]) => {
      const current = graphRef.current;
      const steps = new Set(stepIds);
      const edges = new Set(edgeIds);
      for (const edge of current.edges) {
        if (steps.has(edge.source) || steps.has(edge.target)) {
          edges.add(edge.id);
        }
      }
      if (steps.size === 0 && edges.size === 0) {
        return;
      }
      const finish = () => {
        const latest = graphRef.current;
        commit(
          {
            edges: latest.edges.filter((edge) => !edges.has(edge.id)),
            steps: latest.steps.filter((step) => !steps.has(step.id)),
          },
          steps.size > 0 ? "remove" : "disconnect"
        );
        setLeaving(new Set());
        setSelectedEdges(new Set());
      };
      if (prefersReducedMotion()) {
        finish();
        return;
      }
      setLeaving(new Set([...steps, ...edges]));
      setTimeout(finish, EXIT_MS);
    },
    [commit]
  );

  const toCanvas = useCallback((point: { x: number; y: number }) => {
    const box = rootRef.current?.getBoundingClientRect();
    return { x: point.x - (box?.left ?? 0), y: point.y - (box?.top ?? 0) };
  }, []);

  const clear = useCallback(
    (wanted: { x: number; y: number }) => {
      const spot = { ...wanted };
      const others = flow.getNodes();
      const hits = () =>
        others.some((node) => {
          const width = node.measured?.width ?? STEP_WIDTH;
          const height = node.measured?.height ?? STEP_HEIGHT;
          return (
            spot.x < node.position.x + width + 16 &&
            spot.x + STEP_WIDTH + 16 > node.position.x &&
            spot.y < node.position.y + height + 16 &&
            spot.y + STEP_HEIGHT + 16 > node.position.y
          );
        });
      let tries = 0;
      while (hits() && tries < 200) {
        spot.y += GAP_Y;
        tries += 1;
      }
      return spot;
    },
    [flow]
  );

  const portPoint = useCallback(
    (stepId: string, portId: string) => {
      const node = flow.getInternalNode(stepId);
      if (!node) {
        return null;
      }
      const handle = node.internals.handleBounds?.source?.find((entry) => entry.id === portId);
      return {
        right: node.internals.positionAbsolute.x + (node.measured.width ?? STEP_WIDTH),
        y: node.internals.positionAbsolute.y + (handle ? handle.y + handle.height / 2 : PORT_TOP),
      };
    },
    [flow]
  );

  const openPicker = useCallback((request: PickerRequest) => {
    setHoveredEdge(null);
    setPickerRequest(request);
  }, []);

  const contextFor = useCallback((stepId: string, portId: string): string => {
    const step = graphRef.current.steps.find((entry) => entry.id === stepId);
    if (!step) {
      return "";
    }
    const port = outputsOf(step).find((entry) => entry.id === portId);
    return port?.label ? `On ${port.label}, after ${nameOf(step)}` : `After ${nameOf(step)}`;
  }, []);

  const addFromPort = useCallback(
    (stepId: string, portId: string, button: HTMLElement, instant: boolean) => {
      const point = portPoint(stepId, portId);
      const box = button.getBoundingClientRect();
      const anchor = toCanvas({ x: box.right + 8, y: box.top - 6 });
      openPicker({
        anchor,
        context: contextFor(stepId, portId),
        from: { portId, stepId },
        instant,
        position: point ? clear({ x: point.right + GAP_X, y: point.y - PORT_TOP }) : undefined,
      });
    },
    [clear, openPicker, portPoint, toCanvas, contextFor]
  );

  const insertOnEdge = useCallback(
    (id: string, button: HTMLElement, instant: boolean) => {
      const box = button.getBoundingClientRect();
      const edge = graphRef.current.edges.find((entry) => entry.id === id);
      const source = graphRef.current.steps.find((step) => step.id === edge?.source);
      openPicker({
        anchor: toCanvas({ x: box.left - 8, y: box.bottom + 8 }),
        context: source ? `After ${nameOf(source)}` : undefined,
        edgeId: id,
        instant,
      });
    },
    [openPicker, toCanvas]
  );

  const addAtCentre = useCallback(
    (anchor: { x: number; y: number }, instant: boolean) => {
      const root = rootRef.current;
      // One step selected: the new one continues from it.
      const only = selected.length === 1 ? selected[0] : null;
      const step = graphRef.current.steps.find((entry) => entry.id === only);
      const free = step
        ? outputsOf(step).find(
            (port) =>
              !resolveEdges(graphRef.current).some(
                (entry) => entry.source.id === step.id && entry.sourcePort.id === port.id
              )
          )
        : undefined;
      const point = step && free ? portPoint(step.id, free.id) : null;
      if (step && free && point) {
        openPicker({
          anchor,
          context: contextFor(step.id, free.id),
          from: { portId: free.id, stepId: step.id },
          instant,
          position: clear({ x: point.right + GAP_X, y: point.y - PORT_TOP }),
        });
        return;
      }
      const box = root?.getBoundingClientRect();
      const centre = flow.screenToFlowPosition({
        x: (box?.left ?? 0) + (box?.width ?? 0) / 2,
        y: (box?.top ?? 0) + (box?.height ?? 0) / 2,
      });
      openPicker({
        anchor,
        instant,
        position: clear({
          x: Math.round(centre.x - STEP_WIDTH / 2),
          y: Math.round(centre.y - STEP_HEIGHT / 2),
        }),
      });
    },
    [clear, flow, openPicker, portPoint, selected, contextFor]
  );

  const addStep = useCallback(
    (item: WorkflowPickedStep, request: PickerRequest) => {
      const current = graphRef.current;
      const id = uniqueId(item.id, new Set(current.steps.map((step) => step.id)));
      const custom = createStep?.(item) ?? {};
      const base: WorkflowCanvasStep = {
        detail: item.kind === "tool" ? item.id : undefined,
        id,
        kind: item.kind,
        outputs:
          item.kind === "condition"
            ? [
                { id: "yes", label: "Yes" },
                { id: "no", label: "Otherwise" },
              ]
            : undefined,
        ref: item.kind === "tool" ? item.id : undefined,
        title: item.title,
        ...custom,
      };
      let steps = [...current.steps];
      let edges = [...current.edges];
      const added: string[] = [id];
      let position = request.position ?? clear({ x: 0, y: 0 });

      const cut = request.edgeId
        ? resolveEdges(current).find(({ edge }) => edge.id === request.edgeId)
        : undefined;
      if (cut) {
        // Make room: everything from the target onward moves one column right.
        const source = flow.getInternalNode(cut.source.id);
        const target = flow.getInternalNode(cut.target.id);
        const from = portPoint(cut.source.id, cut.sourcePort.id);
        if (source && target && from) {
          position = { x: from.right + GAP_X, y: from.y - PORT_TOP };
          const room = target.internals.positionAbsolute.x - position.x;
          const shift = Math.max(0, STEP_WIDTH + GAP_X - room);
          if (shift > 0) {
            const edgeX = target.internals.positionAbsolute.x;
            const now = new Map(flow.getNodes().map((node) => [node.id, node.position]));
            steps = steps.map((step) => {
              const at = now.get(step.id);
              return at && at.x >= edgeX
                ? { ...step, position: { x: at.x + shift, y: at.y } }
                : step;
            });
          }
        }
        edges = edges.filter((edge) => edge.id !== cut.edge.id);
        const first: Omit<WorkflowCanvasEdge, "id"> = {
          source: cut.source.id,
          sourcePort: cut.sourcePort.id,
          target: id,
        };
        const second: Omit<WorkflowCanvasEdge, "id"> = {
          source: id,
          sourcePort: outputsOf(base)[0]?.id,
          target: cut.target.id,
          targetPort: cut.targetPort.id,
        };
        if (inputsOf(base).length > 0) {
          edges.push({ ...first, id: edgeId(first) });
          added.push(edgeId(first));
        }
        if (outputsOf(base).length > 0) {
          edges.push({ ...second, id: edgeId(second) });
        }
      } else if (request.from && inputsOf(base).length > 0) {
        const link: Omit<WorkflowCanvasEdge, "id"> = {
          source: request.from.stepId,
          sourcePort: request.from.portId,
          target: id,
        };
        // Checked against the graph with the new step in it.
        const withStep = { edges, steps: [...steps, base] };
        if (canConnect(withStep, link, { allowCycles: true }) === null) {
          edges.push({ ...link, id: edgeId(link) });
          added.push(edgeId(link));
        }
      }

      steps.push({ ...base, position });
      markEntered(added);
      commit({ edges, steps }, "add");
      setInspectorClosed(null);
      // Select it once it is a node, so the inspector opens on it.
      requestAnimationFrame(() => {
        select([id]);
      });
    },
    [clear, commit, createStep, flow, markEntered, portPoint, select]
  );

  const say = useCallback(
    (message: string, client: { x: number; y: number }) => {
      const at = toCanvas(client);
      const key = Date.now();
      setNotice({ fading: false, key, text: message, ...at });
      setTimeout(() => {
        setNotice((current) => (current?.key === key ? { ...current, fading: true } : current));
      }, NOTICE_MS - 200);
      setTimeout(() => {
        setNotice((current) => (current?.key === key ? null : current));
      }, NOTICE_MS);
    },
    [toCanvas]
  );

  const connect = useCallback(
    (link: Omit<WorkflowCanvasEdge, "id">): string | null => {
      const current = graphRef.current;
      const reason = canConnect(current, link, { allowCycles });
      if (reason) {
        return reason;
      }
      const edge = { ...link, id: edgeId(link) };
      commit({ ...current, edges: [...current.edges, edge] }, "connect");
      return null;
    },
    [allowCycles, commit]
  );

  const onConnectEnd = useCallback(
    (event: MouseEvent | TouchEvent, state: FinalConnectionState) => {
      setConnecting(null);
      const from = state.fromHandle;
      const start = state.fromNode;
      if (!from || !start || state.isValid) {
        return;
      }
      const touch = "changedTouches" in event ? event.changedTouches[0] : event;
      const client = { x: touch.clientX, y: touch.clientY };
      // React Flow lets a line start at either end.
      const outgoing = from.type === "source";
      if (state.toNode?.id === start.id) {
        // A press on a port that went nowhere.
        return;
      }
      if (state.toNode) {
        const other = state.toNode.id;
        const link: Omit<WorkflowCanvasEdge, "id"> = outgoing
          ? {
              source: start.id,
              sourcePort: from.id ?? undefined,
              target: other,
              targetPort: state.toHandle?.id ?? undefined,
            }
          : {
              source: other,
              sourcePort: state.toHandle?.id ?? undefined,
              target: start.id,
              targetPort: from.id ?? undefined,
            };
        const reason = connect(link);
        if (reason) {
          say(reason, client);
        }
        return;
      }
      if (canAdd && outgoing && from.id) {
        const at = flow.screenToFlowPosition(client);
        openPicker({
          anchor: toCanvas(client),
          context: contextFor(start.id, from.id),
          from: { portId: from.id, stepId: start.id },
          instant: false,
          position: {
            x: Math.round(at.x),
            y: Math.round(at.y - PORT_TOP),
          },
        });
      }
    },
    [canAdd, connect, flow, openPicker, say, toCanvas, contextFor]
  );

  const commitPositions = useCallback(
    (moved: readonly StepNode[], change: WorkflowChange) => {
      const at = new Map(moved.map((node) => [node.id, node.position]));
      const current = graphRef.current;
      let changed = false;
      const steps = current.steps.map((step) => {
        const position = at.get(step.id);
        const before = step.position ?? placed.current[step.id];
        if (!position || samePosition(position, before)) {
          return step;
        }
        changed = true;
        return {
          ...step,
          position: { x: Math.round(position.x), y: Math.round(position.y) },
        };
      });
      if (changed) {
        commit({ ...current, steps }, change);
      }
    },
    [commit]
  );

  const tidy = useCallback(() => {
    cancelTween();
    const target = layoutWorkflow(graphRef.current, measuredSizes());
    const start = new Map(flow.getNodes().map((node) => [node.id, { ...node.position }]));
    const land = () => {
      tween.current = null;
      const current = graphRef.current;
      placed.current = {};
      commit(
        {
          ...current,
          steps: current.steps.map((step) =>
            target[step.id] ? { ...step, position: target[step.id] } : step
          ),
        },
        "tidy"
      );
    };
    const sizes = measuredSizes();
    const boxes = Object.entries(target).map(([id, position]) => ({
      ...position,
      height: sizes[id]?.height ?? STEP_HEIGHT,
      width: sizes[id]?.width ?? STEP_WIDTH,
    }));
    if (boxes.length > 0) {
      const left = Math.min(...boxes.map((box) => box.x));
      const top = Math.min(...boxes.map((box) => box.y));
      const right = Math.max(...boxes.map((box) => box.x + box.width));
      const bottom = Math.max(...boxes.map((box) => box.y + box.height));
      userMoved.current = false;
      fitCanvas(TIDY_MS, false, {
        height: bottom - top,
        width: right - left,
        x: left,
        y: top,
      });
    }
    const total = duration(TIDY_MS);
    if (total === 0) {
      setNodes((all) =>
        all.map((node) => (target[node.id] ? { ...node, position: target[node.id] } : node))
      );
      land();
      return;
    }
    const began = performance.now();
    const frame = (time: number) => {
      const progress = Math.min(1, (time - began) / total);
      const eased = ease(progress);
      setNodes((all) =>
        all.map((node) => {
          const from = start.get(node.id);
          const to = target[node.id];
          return from && to
            ? {
                ...node,
                position: {
                  x: from.x + (to.x - from.x) * eased,
                  y: from.y + (to.y - from.y) * eased,
                },
              }
            : node;
        })
      );
      if (progress < 1) {
        tween.current = requestAnimationFrame(frame);
      } else {
        land();
      }
    };
    tween.current = requestAnimationFrame(frame);
  }, [cancelTween, commit, fitCanvas, flow, measuredSizes, setNodes]);

  useEffect(() => cancelTween, [cancelTween]);

  const reveal = useCallback(
    (stepId: string, ms: number) => {
      const root = rootRef.current;
      const node = flow.getInternalNode(stepId);
      if (!root || !node) {
        return;
      }
      const view = flow.getViewport();
      const panel = inspectorRef.current;
      const wide = root.clientWidth >= WIDE_PX;
      const right = panel && wide ? panel.offsetLeft - 16 : root.clientWidth - 16;
      const bottom = panel && !wide ? panel.offsetTop - 16 : root.clientHeight - 16;
      const left = node.internals.positionAbsolute.x * view.zoom + view.x;
      const top = node.internals.positionAbsolute.y * view.zoom + view.y;
      const card = root.querySelector<HTMLElement>(
        `.react-flow__node[data-id="${CSS.escape(stepId)}"]`
      );
      const width = (node.data.step.width ?? node.measured.width ?? STEP_WIDTH) * view.zoom;
      const height = (card?.offsetHeight ?? node.measured.height ?? STEP_HEIGHT) * view.zoom;
      let dx = 0;
      let dy = 0;
      if (left + width > right) {
        dx = right - (left + width);
      }
      if (left + dx < 16) {
        dx = 16 - left;
      }
      if (top + height > bottom) {
        dy = bottom - (top + height);
      }
      if (top + dy < 16) {
        dy = 16 - top;
      }
      if (dx !== 0 || dy !== 0) {
        flow.setViewport(
          { x: view.x + dx, y: view.y + dy, zoom: view.zoom },
          { duration: duration(ms), ease }
        );
      }
    },
    [flow]
  );

  useEffect(() => {
    readyCallback.current?.({ ...flow, reveal: (id) => reveal(id, 300) });
  }, [flow, reveal]);

  const running = Object.entries(runs ?? {})
    .filter(([, run]) => run.status === "running")
    .map(([id]) => id)
    .join("\n");
  useEffect(() => {
    if (!followRun || running === "" || !ready) {
      return;
    }
    if (
      dragging.current ||
      connecting ||
      pickerRequest ||
      Date.now() - lastUserMove.current < FOLLOW_REST_MS
    ) {
      return;
    }
    reveal(running.split("\n")[0], 400);
    // Only a new running step moves the view, not the rest of what it reads.
  }, [running, followRun, ready, connecting, pickerRequest, reveal]);

  const edges = useMemo((): FlowEdge[] => {
    const all: FlowEdge[] = [];
    for (const { edge, source, sourcePort, target, targetPort } of resolveEdges(graph)) {
      const from = runs?.[source.id];
      const to = runs?.[target.id];
      const passed =
        from?.status === "done" && (from.taken === undefined || from.taken.includes(sourcePort.id));
      let state: EdgeState = "idle";
      if (passed) {
        state = to?.status === "running" ? "active" : "lit";
      } else if (from?.status === "done" || to?.status === "skipped") {
        state = "skipped";
      }
      all.push({
        data: { state },
        id: edge.id,
        selected: selectedEdges.has(edge.id),
        source: source.id,
        sourceHandle: sourcePort.id,
        target: target.id,
        targetHandle: targetPort.id,
        type: "flow",
      });
    }
    return all;
  }, [graph, runs, selectedEdges]);

  const onEdgesChange = useCallback((changes: EdgeChange<FlowEdge>[]) => {
    setSelectedEdges((current) => {
      let next: Set<string> | null = null;
      for (const change of changes) {
        if (change.type === "select" && current.has(change.id) !== change.selected) {
          next ??= new Set(current);
          if (change.selected) {
            next.add(change.id);
          } else {
            next.delete(change.id);
          }
        }
      }
      return next ?? current;
    });
  }, []);

  const onNodesChanged = useCallback(
    (changes: NodeChange<StepNode>[]) => {
      // Removal goes through `remove`, so it can be animated and undone.
      onNodesChange(changes.filter((change) => change.type !== "remove"));
    },
    [onNodesChange]
  );

  const connected = useMemo(
    () =>
      new Set(resolveEdges(graph).map(({ source, sourcePort }) => `${source.id}:${sourcePort.id}`)),
    [graph]
  );

  const holdEdge = useCallback((id: string | null) => {
    if (hoverTimer.current) {
      clearTimeout(hoverTimer.current);
    }
    // A short wait both ways: sweeping across lines must not flicker.
    hoverTimer.current = setTimeout(
      () => {
        setHoveredEdge(id);
      },
      id ? HOVER_IN_MS : HOVER_OUT_MS
    );
  }, []);

  useEffect(
    () => () => {
      if (hoverTimer.current) {
        clearTimeout(hoverTimer.current);
      }
    },
    []
  );

  const removeEdge = useCallback(
    (id: string) => {
      remove([], [id]);
    },
    [remove]
  );

  const bridge = useMemo(
    (): CanvasBridge => ({
      addFromPort,
      blocked: connecting ?? new Set<string>(),
      canAdd,
      connected,
      entered,
      holdEdge,
      hoveredEdge,
      insertOnEdge,
      leaving,
      onStepOpen,
      readOnly,
      removeEdge,
      renderBelow,
      renderBody,
      renderIcon,
      retry,
      stepClassName: classNames?.step,
    }),
    [
      addFromPort,
      canAdd,
      classNames?.step,
      connected,
      connecting,
      entered,
      holdEdge,
      hoveredEdge,
      insertOnEdge,
      leaving,
      readOnly,
      removeEdge,
      renderIcon,
      renderBody,
      renderBelow,
      onStepOpen,
      retry,
    ]
  );

  const runsValue = useMemo(() => ({ now, runs: runs ?? {} }), [now, runs]);

  const onlyId = selected.length === 1 ? selected[0] : null;
  const onlyStep = graph.steps.find((step) => step.id === onlyId) ?? null;
  const inspecting = Boolean(inspector) && selected.length > 0 && inspectorClosed !== selectedKey;
  const inspectorState = usePresence(inspecting, INSPECTOR_EXIT_MS);
  const count = selected.length;
  const showing = useMemo(
    () => (inspecting ? { count, step: onlyStep } : null),
    [inspecting, count, onlyStep]
  );
  const shown = useLast(showing);
  if (inspectorClosed !== null && inspectorClosed !== selectedKey) {
    setInspectorClosed(null);
  }

  useEffect(() => {
    if (!inspecting || !onlyId || dragging.current) {
      return;
    }
    // Wait for the panel to have a size, then make sure it covers nothing.
    const frame = requestAnimationFrame(() => {
      reveal(onlyId, 250);
    });
    return () => {
      cancelAnimationFrame(frame);
    };
  }, [inspecting, onlyId, reveal]);

  const editStep = useCallback(
    (id: string, patch: Partial<WorkflowCanvasStep>) => {
      const current = graphRef.current;
      const before = current.steps.find((step) => step.id === id);
      if (!before) {
        return;
      }
      const after: WorkflowCanvasStep = { ...before, ...patch, id };
      const outputs = new Set(outputsOf(after).map((port) => port.id));
      const inputs = new Set(inputsOf(after).map((port) => port.id));
      // A branch that was removed takes its line with it, in the same change.
      const kept = current.edges.filter((edge) => {
        if (edge.source === id) {
          return edge.sourcePort ? outputs.has(edge.sourcePort) : outputs.size > 0;
        }
        if (edge.target === id) {
          return edge.targetPort ? inputs.has(edge.targetPort) : inputs.size > 0;
        }
        return true;
      });
      commit(
        {
          edges: kept.length === current.edges.length ? current.edges : kept,
          steps: current.steps.map((step) => (step.id === id ? after : step)),
        },
        "edit",
        `edit:${id}`
      );
    },
    [commit]
  );

  const duplicate = useCallback(() => {
    const current = graphRef.current;
    const picked = new Set(selected);
    if (picked.size === 0) {
      return;
    }
    const taken = new Set(current.steps.map((step) => step.id));
    const renamed = new Map<string, string>();
    const at = new Map(flow.getNodes().map((node) => [node.id, node.position]));
    const copies = current.steps
      .filter((step) => picked.has(step.id))
      .map((step) => {
        const id = uniqueId(step.id, taken);
        taken.add(id);
        renamed.set(step.id, id);
        const position = at.get(step.id) ?? { x: 0, y: 0 };
        return {
          ...step,
          id,
          position: { x: position.x + 24, y: position.y + 24 },
        };
      });
    const links = current.edges
      .filter((edge) => picked.has(edge.source) && picked.has(edge.target))
      .map((edge) => {
        const link = {
          ...edge,
          source: renamed.get(edge.source) ?? edge.source,
          target: renamed.get(edge.target) ?? edge.target,
        };
        return { ...link, id: edgeId(link) };
      });
    const ids = copies.map((step) => step.id);
    markEntered(ids);
    commit(
      {
        edges: [...current.edges, ...links],
        steps: [...current.steps, ...copies],
      },
      "add"
    );
    requestAnimationFrame(() => {
      select(ids);
    });
  }, [commit, flow, markEntered, select, selected]);

  const focusStep = (id: string) => {
    const node = rootRef.current?.querySelector<HTMLElement>(
      `.react-flow__node[data-id="${CSS.escape(id)}"]`
    );
    node?.focus({ preventScroll: true });
  };

  const onKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const typing = isTyping(event.target);
    const inPanel =
      event.target instanceof Node && Boolean(inspectorRef.current?.contains(event.target));
    if (event.key === "Escape") {
      if (pickerRequest) {
        setPickerRequest(null);
        rootRef.current?.focus({ preventScroll: true });
        return;
      }
      if (inPanel && onlyId) {
        // Back to the step the panel belongs to.
        event.preventDefault();
        focusStep(onlyId);
        return;
      }
      setActive(false);
      return;
    }
    if (typing || event.defaultPrevented) {
      return;
    }
    const command = event.metaKey || event.ctrlKey;
    const key = event.key.toLowerCase();
    if (command && key === "z" && !readOnly) {
      event.preventDefault();
      if (event.shiftKey) {
        redo();
      } else {
        undo();
      }
      return;
    }
    if (command && key === "d" && !readOnly) {
      event.preventDefault();
      duplicate();
      return;
    }
    if (command || event.altKey || inPanel) {
      return;
    }
    if (key === "a" && canAdd && !pickerRequest) {
      event.preventDefault();
      const root = rootRef.current;
      addAtCentre(
        {
          x: (root?.clientWidth ?? 0) / 2 - 132,
          y: Math.max(16, (root?.clientHeight ?? 0) / 2 - 120),
        },
        true
      );
      return;
    }
    if (
      event.key === "Enter" &&
      onlyId &&
      event.target instanceof HTMLElement &&
      event.target.classList.contains("react-flow__node")
    ) {
      // Into the panel's first field. Escape comes back.
      const field = inspectorRef.current?.querySelector<HTMLElement>(
        "input, textarea, [role='combobox'], button"
      );
      if (field) {
        event.preventDefault();
        field.focus({ preventScroll: true });
      }
    }
  };

  // The wheel belongs to the page again once the pointer goes elsewhere.
  useEffect(() => {
    if (!active) {
      return;
    }
    const onPointerDown = (event: PointerEvent) => {
      const root = rootRef.current;
      if (root && event.target instanceof Node && !root.contains(event.target)) {
        setActive(false);
        setPickerRequest(null);
      }
    };
    document.addEventListener("pointerdown", onPointerDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
    };
  }, [active]);

  const capturing = wheel === "pan" || (wheel === "auto" && active);
  const pickerState = usePresence(pickerRequest !== null, PICKER_EXIT_MS);
  const lastRequest = useLast(pickerRequest);
  const empty = graph.steps.length === 0;
  const description = useMemo(() => describeWorkflow(graph), [graph]);

  const closePicker = () => {
    setPickerRequest(null);
  };

  return (
    <BridgeContext.Provider value={bridge}>
      <RunsContext.Provider value={runsValue}>
        <div
          aria-describedby={`${baseId}-description`}
          aria-label={label}
          className={cn(
            THEME_VARS,
            "@container relative isolate h-[30rem] min-h-80 w-full max-w-full min-w-0 overflow-hidden rounded-md bg-muted text-card-foreground  outline-none ",
            className,
            classNames?.root
          )}
          data-connecting={connecting ? "" : undefined}
          data-read-only={readOnly ? "" : undefined}
          data-slot="workflow-canvas"
          onKeyDown={onKeyDown}
          onPointerDownCapture={() => {
            setActive(true);
          }}
          ref={rootRef}
          role="region"
          style={style}
          tabIndex={-1}
        >
          <style>{FLOW_CSS}</style>
          <p className="sr-only" id={`${baseId}-description`}>
            {description}
          </p>

          <ReactFlow<StepNode, FlowEdge>
            className={cn(
              "transition-opacity duration-150 ease-out motion-reduce:transition-none",
              // Nothing shows until the steps are measured, placed and fitted.
              ready || empty ? "opacity-100" : "opacity-0",
              classNames?.flow
            )}
            connectionLineComponent={ConnectionLine}
            connectOnClick
            deleteKeyCode={readOnly ? null : DELETE_KEYS}
            edges={edges}
            edgesFocusable={!readOnly}
            edgeTypes={EDGE_TYPES}
            elevateNodesOnSelect
            isValidConnection={(link) =>
              canConnect(
                graphRef.current,
                {
                  source: link.source,
                  sourcePort: link.sourceHandle ?? undefined,
                  target: link.target,
                  targetPort: link.targetHandle ?? undefined,
                },
                { allowCycles }
              ) === null
            }
            maxZoom={MAX_ZOOM}
            minZoom={MIN_ZOOM}
            multiSelectionKeyCode={MULTI_SELECT_KEYS}
            nodeDragThreshold={2}
            nodes={nodes}
            nodesConnectable={!readOnly}
            nodesDraggable={!readOnly}
            nodeTypes={NODE_TYPES}
            onBeforeDelete={async ({ nodes: gone, edges: cut }) => {
              remove(
                gone.map((node) => node.id),
                cut.map((edge) => edge.id)
              );
              return await Promise.resolve(false);
            }}
            onConnect={(link) => {
              connect({
                source: link.source,
                sourcePort: link.sourceHandle ?? undefined,
                target: link.target,
                targetPort: link.targetHandle ?? undefined,
              });
            }}
            onConnectEnd={onConnectEnd}
            onConnectStart={(_, { nodeId, handleType }) => {
              if (!nodeId) {
                return;
              }
              // What this line may not end on: itself, and anything that
              // would make a loop.
              const current = graphRef.current;
              const blockedIds = new Set<string>([nodeId]);
              if (!allowCycles) {
                const lineage =
                  handleType === "source"
                    ? workflowUpstream(current, nodeId)
                    : current.steps.filter((step) =>
                        workflowUpstream(current, step.id).some((entry) => entry.id === nodeId)
                      );
                for (const step of lineage) {
                  blockedIds.add(step.id);
                }
              }
              setConnecting(blockedIds);
              setPickerRequest(null);
            }}
            onEdgeMouseEnter={(_, edge) => {
              holdEdge(edge.id);
            }}
            onEdgeMouseLeave={() => {
              holdEdge(null);
            }}
            onEdgesChange={onEdgesChange}
            onlyRenderVisibleElements={graph.steps.length > VIRTUALIZE_AFTER}
            onMoveStart={(event) => {
              // A move with an event behind it was made by hand.
              if (event) {
                userMoved.current = true;
                lastUserMove.current = Date.now();
              }
            }}
            onNodeDragStart={() => {
              dragging.current = true;
              cancelTween();
              setPickerRequest(null);
            }}
            onNodeDragStop={(_, __, moved) => {
              dragging.current = false;
              commitPositions(moved, "move");
            }}
            onNodesChange={onNodesChanged}
            onPaneClick={closePicker}
            onSelectionDragStart={() => {
              dragging.current = true;
              cancelTween();
            }}
            onSelectionDragStop={(_, moved) => {
              dragging.current = false;
              commitPositions(moved, "move");
            }}
            panOnDrag={wheel !== "auto" || active || !coarse}
            panOnScroll={capturing}
            preventScrolling={capturing}
            proOptions={PRO_OPTIONS}
            zoomOnDoubleClick={false}
            zoomOnPinch={capturing}
            zoomOnScroll={false}
          >
            <svg aria-hidden="true" className="pointer-events-none absolute inset-0 -z-1 size-full">
              <DotGrid id={`workflow-canvas-dots-${baseId.replace(NOT_ID, "")}`} />
            </svg>
          </ReactFlow>

          {empty ? (
            <div
              className={cn(
                "pointer-events-none absolute inset-0 z-10 flex flex-col items-center justify-center gap-3 p-4",
                classNames?.empty
              )}
              data-slot="workflow-canvas-empty"
            >
              <p className="text-xs leading-[1.45] text-pretty text-muted-foreground">
                {canAdd ? "Start with a step." : "This workflow has no steps yet."}
              </p>
              {canAdd && picker ? (
                <div className="pointer-events-auto max-w-full">
                  {picker({
                    autoFocus: false,
                    onClose: closePicker,
                    onPick: (item) => {
                      addStep(item, {
                        anchor: { x: 0, y: 0 },
                        instant: true,
                        position: { x: 0, y: 0 },
                      });
                      userMoved.current = false;
                    },
                  })}
                </div>
              ) : null}
            </div>
          ) : (
            <div
              className={cn(
                "absolute bottom-3 left-3 z-20 flex items-center gap-0.5 rounded-sm bg-card p-0.5 ",
                classNames?.toolbar
              )}
              data-slot="workflow-canvas-toolbar"
            >
              {canAdd ? (
                <button
                  className={cn(TOOL_BUTTON_CLASS, "pl-2")}
                  data-slot="workflow-canvas-add"
                  onClick={(event) => {
                    const box = event.currentTarget.getBoundingClientRect();
                    const anchor = toCanvas({ x: box.left, y: box.top - 8 });
                    if (pickerRequest) {
                      closePicker();
                    } else {
                      addAtCentre(anchor, event.detail === 0);
                    }
                  }}
                  type="button"
                >
                  <ComponentIcon
                    aria-hidden="true"
                    className="size-3.5"
                    icon={Add01Icon}
                    strokeWidth={2}
                  />
                  Add step
                </button>
              ) : null}
              <ZoomButton
                onFit={() => {
                  userMoved.current = false;
                  fitCanvas(300, true);
                }}
              />
              {readOnly ? null : (
                <button
                  className={TOOL_BUTTON_CLASS}
                  data-slot="workflow-canvas-tidy"
                  disabled={graph.steps.length < 2}
                  onClick={tidy}
                  type="button"
                >
                  Tidy
                </button>
              )}
            </div>
          )}

          {picker && lastRequest && pickerState !== "gone" ? (
            <PickerLayer
              className={classNames?.picker}
              // A new place is a new panel: it opens there, it does not slide.
              key={`${lastRequest.anchor.x}:${lastRequest.anchor.y}`}
              request={lastRequest}
              state={pickerState}
            >
              {picker({
                autoFocus: true,
                context: lastRequest.context,
                onClose: () => {
                  closePicker();
                  rootRef.current?.focus({ preventScroll: true });
                },
                onPick: (item) => {
                  addStep(item, lastRequest);
                  closePicker();
                  rootRef.current?.focus({ preventScroll: true });
                },
              })}
            </PickerLayer>
          ) : null}

          {inspector && shown && inspectorState !== "gone" ? (
            <div
              className={cn(
                "absolute inset-x-2 bottom-2 z-20 flex max-h-[60%] flex-col overflow-y-auto rounded-md transition-[opacity,translate] ease-out [scrollbar-width:none] motion-reduce:transition-none @[640px]:inset-x-auto @[640px]:top-2 @[640px]:right-2 @[640px]:max-h-none @[640px]:w-80",
                inspectorState === "open"
                  ? cn(
                      "translate-0 opacity-100 duration-200 starting:translate-y-2 starting:opacity-0 @[640px]:starting:translate-x-2 @[640px]:starting:translate-y-0",
                      EASE_CLASS
                    )
                  : "pointer-events-none translate-y-2 opacity-0 duration-150 @[640px]:translate-x-2 @[640px]:translate-y-0",
                classNames?.inspector
              )}
              data-slot="workflow-canvas-inspector"
              data-state={inspectorState}
              ref={inspectorRef}
            >
              {inspector({
                onChange: (patch) => {
                  if (shown.step) {
                    editStep(shown.step.id, patch);
                  }
                },
                onClose: () => {
                  setInspectorClosed(selectedKey);
                  if (onlyId) {
                    focusStep(onlyId);
                  }
                },
                readOnly,
                run: shown.step ? runs?.[shown.step.id] : undefined,
                selectedCount: shown.count,
                step: shown.step,
                upstream: shown.step ? workflowUpstream(graph, shown.step.id) : [],
              })}
            </div>
          ) : null}

          {notice ? (
            <div
              className={cn(
                "pointer-events-none absolute z-30 -translate-x-1/2 -translate-y-full rounded-sm bg-foreground px-2.5 py-1 text-xs leading-4 font-medium whitespace-nowrap text-background transition-opacity duration-200 ease-out motion-reduce:transition-none starting:opacity-0",
                notice.fading && "opacity-0"
              )}
              data-slot="workflow-canvas-notice"
              key={notice.key}
              role="status"
              style={{ left: notice.x, top: notice.y - 12 }}
            >
              {notice.text}
            </div>
          ) : null}
        </div>
      </RunsContext.Provider>
    </BridgeContext.Provider>
  );
};

const DotGrid = ({ id }: { id: string }) => {
  const [x, y, zoom] = useStore((store) => store.transform);
  const gap = 24 * zoom;
  return (
    <>
      <pattern
        height={gap}
        id={id}
        patternUnits="userSpaceOnUse"
        width={gap}
        x={x % gap}
        y={y % gap}
      >
        <circle
          className="fill-(--workflow-canvas-dot) opacity-50"
          cx={gap / 2}
          cy={gap / 2}
          r={Math.max(0.4, 0.65 * zoom)}
        />
      </pattern>
      <rect fill={`url(#${id})`} height="100%" width="100%" />
    </>
  );
};

export const WorkflowCanvas = (props: WorkflowCanvasProps) => (
  <ReactFlowProvider>
    <CanvasInner {...props} />
  </ReactFlowProvider>
);
