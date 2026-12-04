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
} from "react";

import type { Edge, EdgeProps, Node, NodeProps, Viewport } from "@xyflow/react";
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
import { cn } from "@/lib/utils";
import type {
  WorkflowStepKind,
  WorkflowStepPort,
  WorkflowStepPortInfo,
  WorkflowStepRun,
} from "./workflow-step";
import { WorkflowStep } from "./workflow-step";
import "@xyflow/react/dist/base.css";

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

export type WorkflowCanvasControls = Pick<
  import("@xyflow/react").ReactFlowInstance,
  "zoomIn" | "zoomOut" | "getViewport" | "setViewport"
> & {
  fitView: (options?: { padding?: number; duration?: number }) => Promise<boolean>;
  reveal: (id: string) => void;
};

export interface WorkflowCanvasProps {
  graph: WorkflowGraph;
  onReady?: (flow: WorkflowCanvasControls) => void;
  initialViewport?: Viewport;
  runs?: Record<string, WorkflowStepRun>;
  selectedIds?: readonly string[];
  renderIcon?: (step: WorkflowCanvasStep) => ReactNode;
  renderBody?: (step: WorkflowCanvasStep, connections?: ReactNode) => ReactNode;
  renderBelow?: (step: WorkflowCanvasStep) => ReactNode;
  onStepOpen?: (id: string) => void;
  label?: string;
  className?: string;
}
const THEME_VARS =
  "[--workflow-canvas-accent:var(--info)] [--workflow-canvas-line:var(--foreground)] [--workflow-canvas-running:var(--success)] [--workflow-canvas-dot:var(--border)]";

const FLOW_CSS = `
[data-slot="workflow-canvas"] .react-flow__node { cursor: grab; outline: none; }
[data-slot="workflow-canvas"][data-read-only] .react-flow__node { cursor: default; }
[data-slot="workflow-canvas"] .react-flow__node:focus-visible [data-slot="workflow-step"] { outline-color: var(--ring); }
[data-slot="workflow-canvas"] .react-flow__edge { outline: none; }
[data-slot="workflow-canvas"] .react-flow__handle {
  width: 10px; height: 10px; min-width: 0; min-height: 0; border: 0; border-radius: 9999px;
  background: var(--card); box-shadow: 0 0 0 1.5px var(--workflow-step-port);
  transition: scale 150ms ease-out, opacity 150ms ease-out, background-color 200ms ease-out, box-shadow 200ms ease-out;
}
[data-slot="workflow-canvas"] .react-flow__handle::after { content: ""; position: absolute; inset: -8px; border-radius: 9999px; }
[data-slot="workflow-canvas"] .react-flow__handle[data-taken] { background: var(--workflow-step-tone); box-shadow: 0 0 0 1.5px var(--workflow-step-tone); }
[data-slot="workflow-canvas"] .react-flow__selection,
[data-slot="workflow-canvas"] .react-flow__nodesselection-rect {
  border-radius: var(--radius); border: 1px solid var(--workflow-canvas-accent);
  background: color-mix(in oklab, var(--workflow-canvas-accent) 8%, transparent);
}
[data-slot="workflow-canvas"] .react-flow__attribution { background: transparent; font-size: 10px; opacity: 0.55; }
@keyframes workflow-canvas-dash { to { stroke-dashoffset: -100; } }
@media (prefers-reduced-motion: reduce) {
  [data-slot="workflow-canvas"] .react-flow__handle { transition: none; }
}
`;

const prefersReducedMotion = (): boolean =>
  typeof window !== "undefined" &&
  typeof window.matchMedia === "function" &&
  window.matchMedia("(prefers-reduced-motion: reduce)").matches;

const duration = (ms: number): number => (prefersReducedMotion() ? 0 : ms);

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

type StepNode = Node<{ step: WorkflowCanvasStep; placed: boolean }, "step">;
type EdgeState = "idle" | "lit" | "active" | "skipped";
type FlowEdge = Edge<{ state: EdgeState }, "flow">;
const CanvasContext = createContext<WorkflowCanvasProps | null>(null);
const StepNodeView = ({ id, data, selected }: NodeProps<StepNode>) => {
  const bridge = useContext(CanvasContext)!;
  const { step, placed } = data;
  const run = bridge.runs?.[id];
  const name = nameOf(step);
  const now = undefined;
  const renderPort = (port: WorkflowStepPortInfo) => (
    <Handle
      data-taken={port.taken ? "" : undefined}
      id={port.id}
      isConnectable={false}
      position={port.side === "in" ? Position.Left : Position.Right}
      type={port.side === "in" ? "target" : "source"}
    />
  );
  if (step.group) {
    const connections = (
      <>
        {step.inputs?.map((port, index) => (
          <span
            className={cn("absolute left-0 size-0", step.unframed ? "top-1/2" : "top-5")}
            key={port.id}
            style={{
              marginTop: (index - (step.unframed ? ((step.inputs?.length ?? 1) - 1) / 2 : 0)) * 14,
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
              marginTop: (index - (step.unframed ? ((step.outputs?.length ?? 1) - 1) / 2 : 0)) * 14,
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
            !placed && "opacity-0"
          )}
          data-slot={step.unframed ? "workflow-content" : "workflow-group"}
          role="group"
          style={{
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
          !placed && "opacity-0"
        )}
        classNames={step.asset ? { root: "bg-muted" } : undefined}
        detail={step.detail}
        icon={bridge.renderIcon?.(step)}
        inputs={step.inputs}
        kind={step.kind}
        now={now}
        onSelect={bridge.onStepOpen ? () => bridge.onStepOpen?.(step.id) : undefined}
        outputs={step.outputs}
        portLabels={step.portLabels}
        renderPort={renderPort}
        run={run}
        selected={selected}
        style={{
          width: step.width,
        }}
        title={step.title}
      >
        {bridge.renderBody?.(step)}
      </WorkflowStep>
      {bridge.renderBelow?.(step)}
    </div>
  );
};
const FlowEdgeView = memo(
  ({
    sourceX,
    sourceY,
    targetX,
    targetY,
    sourcePosition,
    targetPosition,
    data,
    selected,
  }: EdgeProps<FlowEdge>) => {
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

    return (
      <g
        className={cn(
          "transition-opacity duration-200 ease-out motion-reduce:transition-none",
          state === "skipped" && "opacity-45"
        )}
        data-slot="workflow-canvas-edge"
        data-state={state}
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
              : "stroke-(--workflow-canvas-line) [stroke-width:1.5]"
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
const MIN_ZOOM = 0.25;
const MAX_ZOOM = 1;

function CanvasInner(props: WorkflowCanvasProps) {
  const { graph, runs, selectedIds, initialViewport, label, className } = props;
  const flow = useReactFlow<StepNode, FlowEdge>();
  const root = useRef<HTMLDivElement>(null);
  const baseId = useId();
  const [nodes, setNodes, onNodesChange] = useNodesState<StepNode>([]);
  const initialized = useNodesInitialized();
  const userMoved = useRef(false);
  const fitted = useRef(false);
  const placedIds = useRef(new Set<string>());
  const latest = useRef(props);
  latest.current = props;

  useEffect(() => {
    setNodes((current) => {
      const byId = new Map(current.map((node) => [node.id, node]));
      return graph.steps.map((step) => {
        const previous = byId.get(step.id);
        return {
          ...previous,
          data: { placed: previous?.data.placed ?? false, step },
          id: step.id,
          position: previous?.position ?? { x: 0, y: 0 },
          selected: selectedIds?.includes(step.id) ?? false,
          type: "step",
        };
      });
    });
  }, [graph.steps, selectedIds, setNodes]);

  const measurements = nodes
    .map((node) => `${node.id}:${node.measured?.width}:${node.measured?.height}`)
    .join(";");
  // Width and height change when a nested notebook or result opens; relayout without stealing the viewport.
  // biome-ignore lint/correctness/useExhaustiveDependencies: measurements invalidate the geometry read from ReactFlow.
  useEffect(() => {
    if (!initialized) return;
    const sizes = Object.fromEntries(
      flow
        .getNodes()
        .map((node) => [
          node.id,
          node.measured?.width && node.measured.height
            ? { height: node.measured.height, width: node.measured.width }
            : undefined,
        ])
    );
    if (graph.steps.some((step) => !sizes[step.id])) return;
    const positions = layoutWorkflow(graph, sizes);
    setNodes((current) =>
      current.map((node) => {
        const position = positions[node.id];
        if (
          !position ||
          (node.data.placed && node.position.x === position.x && node.position.y === position.y)
        )
          return node;
        return { ...node, data: { ...node.data, placed: true }, position };
      })
    );
    const ids = new Set(graph.steps.map((step) => step.id));
    const added = graph.steps.some((step) => !placedIds.current.has(step.id));
    if (!fitted.current && initialViewport) {
      fitted.current = true;
      placedIds.current = ids;
      void flow.setViewport(initialViewport);
    } else if (!fitted.current || (added && !userMoved.current)) {
      const frame = requestAnimationFrame(() => {
        const initial = !fitted.current;
        fitted.current = true;
        placedIds.current = ids;
        void flow.fitView({
          duration: initial ? 0 : duration(300),
          maxZoom: MAX_ZOOM,
          minZoom: 0.65,
          padding: 0.18,
        });
      });
      return () => cancelAnimationFrame(frame);
    } else {
      placedIds.current = ids;
    }
  }, [initialized, measurements, graph, flow, initialViewport, setNodes]);

  const reveal = useCallback(
    (id: string) => {
      const node = flow.getInternalNode(id);
      const element = root.current;
      if (!node || !element) return;
      const view = flow.getViewport();
      const left = node.internals.positionAbsolute.x * view.zoom + view.x;
      const top = node.internals.positionAbsolute.y * view.zoom + view.y;
      const width = (node.data.step.width ?? node.measured.width ?? STEP_WIDTH) * view.zoom;
      const height = (node.measured.height ?? STEP_HEIGHT) * view.zoom;
      const dx = Math.max(16 - left, Math.min(0, element.clientWidth - 16 - left - width));
      const dy = Math.max(16 - top, Math.min(0, element.clientHeight - 16 - top - height));
      if (dx || dy)
        void flow.setViewport(
          { ...view, x: view.x + dx, y: view.y + dy },
          { duration: duration(300) }
        );
    },
    [flow]
  );

  useEffect(() => {
    latest.current.onReady?.({ ...flow, reveal });
  }, [flow, reveal]);

  useEffect(() => {
    if (!root.current || typeof ResizeObserver === "undefined") return;
    let first = true;
    const observer = new ResizeObserver(() => {
      if (!first && fitted.current && !userMoved.current)
        void flow.fitView({ maxZoom: MAX_ZOOM, minZoom: 0.65, padding: 0.18 });
      first = false;
    });
    observer.observe(root.current);
    return () => observer.disconnect();
  }, [flow]);

  const edges = useMemo<FlowEdge[]>(
    () =>
      resolveEdges(graph).map(({ edge, source, sourcePort, target, targetPort }) => {
        const from = runs?.[source.id];
        const to = runs?.[target.id];
        const passed =
          from?.status === "done" &&
          (from.taken === undefined || from.taken.includes(sourcePort.id));
        const state: EdgeState = passed
          ? to?.status === "running"
            ? "active"
            : "lit"
          : from?.status === "done" || to?.status === "skipped"
            ? "skipped"
            : "idle";
        return {
          data: { state },
          id: edge.id,
          source: source.id,
          sourceHandle: sourcePort.id,
          target: target.id,
          targetHandle: targetPort.id,
          type: "flow",
        };
      }),
    [graph, runs]
  );

  return (
    <CanvasContext.Provider value={props}>
      <div
        aria-describedby={`${baseId}-description`}
        aria-label={label}
        className={cn(
          THEME_VARS,
          "relative isolate h-full min-h-0 w-full overflow-hidden bg-background text-card-foreground",
          className
        )}
        data-read-only=""
        data-slot="workflow-canvas"
        ref={root}
        role="region"
      >
        <style>{FLOW_CSS}</style>
        <p className="sr-only" id={`${baseId}-description`}>
          {describeWorkflow(graph)}
        </p>
        <ReactFlow<StepNode, FlowEdge>
          defaultViewport={initialViewport}
          deleteKeyCode={null}
          edges={edges}
          edgesFocusable={false}
          edgeTypes={EDGE_TYPES}
          maxZoom={MAX_ZOOM}
          minZoom={MIN_ZOOM}
          nodes={nodes}
          nodesConnectable={false}
          nodesDraggable={false}
          nodeTypes={NODE_TYPES}
          onlyRenderVisibleElements={graph.steps.length > 60}
          onMoveStart={(event) => {
            if (event) userMoved.current = true;
          }}
          onNodesChange={onNodesChange}
          panOnScroll
          preventScrolling
          zoomOnDoubleClick={false}
          zoomOnPinch
          zoomOnScroll={false}
        >
          <svg aria-hidden="true" className="pointer-events-none absolute inset-0 -z-1 size-full">
            <DotGrid id={`workflow-canvas-${baseId.replace(/[^a-zA-Z0-9_-]/g, "")}`} />
          </svg>
        </ReactFlow>
        {!graph.steps.length && (
          <p className="pointer-events-none absolute inset-0 flex items-center justify-center text-xs text-muted-foreground">
            This workflow has no steps yet.
          </p>
        )}
      </div>
    </CanvasContext.Provider>
  );
}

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
