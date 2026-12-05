// Adapted from AI SDK Agents workflow-canvas; source access recorded in NOTICE.md.

import type { ReactNode } from "react";
import {
  createContext,
  memo,
  useCallback,
  useContext,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";

import type { Edge, EdgeChange, EdgeProps, Node, NodeChange, NodeProps } from "@xyflow/react";
import {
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

import "@xyflow/react/dist/base.css";

import { cn } from "@/lib/utils";
import type {
  WorkflowStepKind,
  WorkflowStepPort,
  WorkflowStepPortInfo,
  WorkflowStepRun,
} from "./workflow-step";
import { WorkflowStep } from "./workflow-step";

export type {
  WorkflowStepKind,
  WorkflowStepPort,
  WorkflowStepRun,
  WorkflowStepStatus,
} from "./workflow-step";
export interface WorkflowCanvasStep {
  asset?: boolean;
  group?: boolean;
  unframed?: boolean;
  portLabels?: boolean;
  width?: number;
  id: string;
  kind: WorkflowStepKind;
  title?: string;
  detail?: string;
  inputs?: readonly WorkflowStepPort[];
  outputs?: readonly WorkflowStepPort[];
  position?: { x: number; y: number };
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

const DEFAULT_INPUTS: WorkflowStepPort[] = [{ id: "in" }];
const DEFAULT_OUTPUTS: WorkflowStepPort[] = [{ id: "out" }];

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

const STEP_WIDTH = 280;
const STEP_HEIGHT = 184;
const GAP_X = 72;
const GAP_Y = 28;

export type WorkflowSizes = Record<string, { width: number; height: number } | undefined>;

export const layoutWorkflow = (
  graph: WorkflowGraph,
  sizes: WorkflowSizes = {}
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
      cursor = y + size.height + GAP_Y;
      width = Math.max(width, size.width);
    }
    x += width + GAP_X;
  }
  return positions;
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

export type WorkflowCanvasControls = Pick<
  import("@xyflow/react").ReactFlowInstance,
  "zoomIn" | "zoomOut" | "getViewport" | "setViewport"
> & {
  fitView: (options?: { padding?: number; duration?: number }) => Promise<boolean>;
  reveal: (id: string) => void;
};

export interface WorkflowCanvasProps {
  graph: WorkflowGraph;
  initialViewport?: import("@xyflow/react").Viewport;
  label: string;
  onReady?: (flow: WorkflowCanvasControls) => void;
  runs?: Record<string, WorkflowStepRun>;
  selectedIds?: readonly string[];
  renderIcon?: (step: WorkflowCanvasStep) => ReactNode;
  renderBody?: (step: WorkflowCanvasStep, connections?: ReactNode) => ReactNode;
  renderBelow?: (step: WorkflowCanvasStep) => ReactNode;
  onStepOpen?: (id: string) => void;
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
const VIRTUALIZE_AFTER = 60;
const EXIT_MS = 160;
const ENTER_STAGGER_MS = 40;
const ENTER_STAGGER_MAX_MS = 240;
const REFIT_MS = 300;

const prefersReducedMotion = (): boolean =>
  typeof window !== "undefined" &&
  typeof window.matchMedia === "function" &&
  window.matchMedia("(prefers-reduced-motion: reduce)").matches;

const duration = (ms: number): number => (prefersReducedMotion() ? 0 : ms);

const samePosition = (
  a: { x: number; y: number } | undefined,
  b: { x: number; y: number } | undefined
): boolean => a?.x === b?.x && a?.y === b?.y;

type StepNodeData = { step: WorkflowCanvasStep; placed: boolean };
type StepNode = Node<StepNodeData, "step">;

type EdgeState = "idle" | "lit" | "active" | "skipped";
type FlowEdgeData = { state: EdgeState };
type FlowEdge = Edge<FlowEdgeData, "flow">;

interface CanvasBridge {
  renderIcon?: (step: WorkflowCanvasStep) => ReactNode;
  renderBody?: (step: WorkflowCanvasStep, connections?: ReactNode) => ReactNode;
  renderBelow?: (step: WorkflowCanvasStep) => ReactNode;
  onStepOpen?: (id: string) => void;
  entered: ReadonlyMap<string, number>;
  leaving: ReadonlySet<string>;
}

const BridgeContext = createContext<CanvasBridge | null>(null);
const RunsContext = createContext<{
  runs: Record<string, WorkflowStepRun>;
}>({ runs: {} });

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
  selected: boolean;
  placed: boolean;
  entering: boolean;
  enterDelay: number;
  leaving: boolean;
  bridge: CanvasBridge;
}

const StepCard = memo(
  ({ step, run, selected, placed, entering, enterDelay, leaving, bridge }: StepCardProps) => {
    const name = nameOf(step);
    const renderPort = (port: WorkflowStepPortInfo) => (
      <>
        <Handle
          data-taken={port.taken ? "" : undefined}
          id={port.id}
          isConnectable={false}
          position={port.side === "in" ? Position.Left : Position.Right}
          type={port.side === "in" ? "target" : "source"}
        />
      </>
    );

    if (step.group) {
      const connections = (
        <>
          {step.inputs?.map((port, index) => (
            <span
              className={cn("absolute left-0 size-0", step.unframed ? "top-1/2" : "top-5")}
              key={port.id}
              style={{
                marginTop:
                  (index - (step.unframed ? ((step.inputs?.length ?? 1) - 1) / 2 : 0)) * 14,
              }}
            >
              {renderPort({ ...port, side: "in", taken: false })}
            </span>
          ))}
          {step.outputs?.map((port, index) => (
            <span
              className={cn("absolute right-0 size-0", step.unframed ? "top-1/2" : "top-10")}
              key={port.id}
              style={{
                marginTop:
                  (index - (step.unframed ? ((step.outputs?.length ?? 1) - 1) / 2 : 0)) * 14,
              }}
            >
              {renderPort({ ...port, side: "out", taken: false })}
            </span>
          ))}
        </>
      );
      return (
        <div style={{ width: step.width ?? STEP_WIDTH }}>
          <div
            aria-label={name}
            className={cn(
              "relative transition-[opacity,scale] ease-out motion-reduce:transition-none",
              !step.unframed && "rounded-md border border-border p-3",
              !placed && "opacity-0",
              entering && ENTER_CLASS,
              leaving && LEAVE_CLASS
            )}
            data-slot={step.unframed ? "workflow-content" : "workflow-group"}
            role="group"
            style={{
              animationDelay: entering ? `${enterDelay}ms` : undefined,
              width: step.width ?? STEP_WIDTH,
            }}
          >
            {bridge.renderBody?.(step, step.unframed ? connections : undefined)}
            {!step.unframed && connections}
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
            leaving && LEAVE_CLASS
          )}
          classNames={step.asset ? { root: "bg-muted" } : undefined}
          detail={step.detail}
          icon={bridge.renderIcon?.(step)}
          inputs={step.inputs}
          kind={step.kind}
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
    a.entering === b.entering &&
    a.enterDelay === b.enterDelay &&
    a.leaving === b.leaving &&
    a.bridge.renderIcon === b.bridge.renderIcon &&
    a.bridge.renderBody === b.bridge.renderBody &&
    a.bridge.renderBelow === b.bridge.renderBelow &&
    a.bridge.onStepOpen === b.bridge.onStepOpen &&
    sameRun(a.run, b.run)
);
StepCard.displayName = "WorkflowCanvasStepCard";

const StepNodeView = ({ id, data, selected }: NodeProps<StepNode>) => {
  const bridge = useBridge();
  const { runs } = useContext(RunsContext);
  return (
    <StepCard
      bridge={bridge}
      enterDelay={bridge.entered.get(id) ?? 0}
      entering={bridge.entered.has(id)}
      leaving={bridge.leaving.has(id)}
      placed={data.placed}
      run={runs[id]}
      selected={selected}
      step={data.step}
    />
  );
};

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
    const [path] = getSmoothStepPath({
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
    return (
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
    );
  }
);
FlowEdgeView.displayName = "WorkflowCanvasEdge";

const NODE_TYPES = { step: StepNodeView };
const EDGE_TYPES = { flow: FlowEdgeView };
const PRO_OPTIONS = { hideAttribution: false };
const MULTI_SELECT_KEYS = ["Meta", "Control", "Shift"];
const NOT_ID = /[^a-zA-Z0-9_-]/g;

const CanvasInner = ({
  graph,
  initialViewport,
  label,
  onReady,
  renderBody,
  renderBelow,
  onStepOpen,
  runs,
  selectedIds,
  renderIcon,
}: WorkflowCanvasProps) => {
  const flow = useReactFlow<StepNode, FlowEdge>();
  const baseId = useId();
  const readyCallback = useRef(onReady);
  readyCallback.current = onReady;
  const rootRef = useRef<HTMLDivElement>(null);

  const graphRef = useRef(graph);
  graphRef.current = graph;

  const placed = useRef<Record<string, { x: number; y: number }>>({});
  const userMoved = useRef(false);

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
  const [entered, setEntered] = useState<ReadonlyMap<string, number>>(() => new Map());
  const [leaving, setLeaving] = useState<ReadonlySet<string>>(() => new Set());
  const initialized = useNodesInitialized();
  // Reset placement when a different workflow replaces this one.
  const stepKey = graph.steps.map((step) => step.id).join("\n");
  const [seenKey, setSeenKey] = useState(stepKey);
  if (seenKey !== stepKey) {
    setSeenKey(stepKey);
    const before = new Set(seenKey.split("\n"));
    if (seenKey !== "" && !graph.steps.some((step) => before.has(step.id))) {
      placed.current = {};
      userMoved.current = false;
    }
  }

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
    if (!initialized) return;
    const positions = layoutWorkflow(graphRef.current, measuredSizes());
    placed.current = positions;
    setNodes((all) =>
      all.map((node) =>
        samePosition(node.position, positions[node.id])
          ? node
          : { ...node, position: positions[node.id] }
      )
    );
  }, [initialized, measurements, measuredSizes, setNodes]);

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

  const reveal = useCallback(
    (stepId: string, ms: number) => {
      const root = rootRef.current;
      const node = flow.getInternalNode(stepId);
      if (!root || !node) {
        return;
      }
      const view = flow.getViewport();
      const right = root.clientWidth - 16;
      const bottom = root.clientHeight - 16;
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
      // The document owner removes nodes; graph updates retain their exit animation.
      onNodesChange(changes.filter((change) => change.type !== "remove"));
    },
    [onNodesChange]
  );

  const bridge = useMemo(
    (): CanvasBridge => ({ entered, leaving, onStepOpen, renderBelow, renderBody, renderIcon }),
    [entered, leaving, onStepOpen, renderBelow, renderBody, renderIcon]
  );
  const runsValue = useMemo(() => ({ runs: runs ?? {} }), [runs]);
  const empty = graph.steps.length === 0;
  const description = useMemo(() => describeWorkflow(graph), [graph]);

  return (
    <BridgeContext.Provider value={bridge}>
      <RunsContext.Provider value={runsValue}>
        <div
          aria-describedby={`${baseId}-description`}
          aria-label={label}
          className={cn(
            THEME_VARS,
            "@container relative isolate h-[30rem] min-h-80 w-full max-w-full min-w-0 overflow-hidden rounded-md bg-muted text-card-foreground  outline-none ",
            "h-full rounded-none bg-background"
          )}
          data-read-only=""
          data-slot="workflow-canvas"
          ref={rootRef}
          role="region"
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
              ready || empty ? "opacity-100" : "opacity-0"
            )}
            connectOnClick
            deleteKeyCode={null}
            edges={edges}
            edgesFocusable={false}
            edgeTypes={EDGE_TYPES}
            elevateNodesOnSelect
            maxZoom={MAX_ZOOM}
            minZoom={MIN_ZOOM}
            multiSelectionKeyCode={MULTI_SELECT_KEYS}
            nodeDragThreshold={2}
            nodes={nodes}
            nodesConnectable={false}
            nodesDraggable={false}
            nodeTypes={NODE_TYPES}
            onEdgesChange={onEdgesChange}
            onlyRenderVisibleElements={graph.steps.length > VIRTUALIZE_AFTER}
            onMoveStart={(event) => {
              // A move with an event behind it was made by hand.
              if (event) {
                userMoved.current = true;
              }
            }}
            onNodesChange={onNodesChanged}
            panOnDrag
            panOnScroll
            preventScrolling
            proOptions={PRO_OPTIONS}
            zoomOnDoubleClick={false}
            zoomOnPinch
            zoomOnScroll={false}
          >
            <svg aria-hidden="true" className="pointer-events-none absolute inset-0 -z-1 size-full">
              <DotGrid id={`workflow-canvas-dots-${baseId.replace(NOT_ID, "")}`} />
            </svg>
          </ReactFlow>

          {empty ? (
            <div
              className={cn(
                "pointer-events-none absolute inset-0 z-10 flex flex-col items-center justify-center gap-3 p-4"
              )}
              data-slot="workflow-canvas-empty"
            >
              <p className="text-xs leading-[1.45] text-pretty text-muted-foreground">
                This workflow has no steps yet.
              </p>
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
