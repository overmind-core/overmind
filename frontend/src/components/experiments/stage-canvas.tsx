import { type ReactNode, useEffect, useMemo, useRef } from "react";

import {
  Background,
  BackgroundVariant,
  type Edge,
  Handle,
  type Node,
  type NodeProps,
  Position,
  ReactFlow,
  type ReactFlowInstance,
  ReactFlowProvider,
  useNodesInitialized,
  useNodesState,
  useReactFlow,
} from "@xyflow/react";
import ELK from "elkjs/lib/elk.bundled.js";

import { notify } from "@/lib/notify";
import { binding, type FlowDocument } from "./flow";

import "@xyflow/react/dist/style.css";

type StageNode = Node<{ content: ReactNode; below: ReactNode }, "stage">;
const elk = new ELK();
const handle = "!size-2.5 !min-w-0 !rounded-sm !border !border-border !bg-card";

function StageFrame({ data }: NodeProps<StageNode>) {
  return (
    <div className="flex flex-col">
      <Handle
        className={handle}
        isConnectable={false}
        position={Position.Left}
        style={{ top: 22 }}
        type="target"
      />
      {data.content}
      <Handle
        className={handle}
        isConnectable={false}
        position={Position.Right}
        style={{ top: 40 }}
        type="source"
      />
      {data.below}
    </div>
  );
}
const NODE_TYPES = { stage: StageFrame };

export interface CanvasView {
  x: number;
  y: number;
  zoom: number;
}

function Canvas({
  flow,
  render,
  below,
  reveal,
  view,
  onView,
}: {
  flow: FlowDocument;
  render: (id: string) => ReactNode;
  below: (id: string) => ReactNode;
  /** A stage to bring into view, with a request count so the same one can be asked again. */
  reveal?: { id: string; request: number };
  view?: CanvasView;
  onView?: (instance: ReactFlowInstance<StageNode>) => void;
}) {
  const [nodes, setNodes, onNodesChange] = useNodesState<StageNode>([]);
  const instance = useReactFlow<StageNode>();
  const initialized = useNodesInitialized();
  const placed = useRef<string | null>(null);
  const edges = useMemo<Edge[]>(
    () =>
      flow.nodes.flatMap((node) =>
        Object.values(node.inputs)
          .flat()
          .map((ref) => {
            const source = binding(ref).node;
            return {
              id: `${ref}->${node.id}`,
              source,
              style: { stroke: "var(--muted-foreground)", strokeWidth: 1.25 },
              target: node.id,
              type: "smoothstep",
            };
          })
      ),
    [flow]
  );
  useEffect(() => {
    setNodes((existing) =>
      flow.nodes.map((node, index) => {
        const previous = existing.find((item) => item.id === node.id);
        // The previous node keeps its measured size: xyflow measures a node once, so a node
        // rebuilt without it stays hidden until its size happens to change.
        return {
          ...previous,
          ariaLabel: node.title,
          data: { below: below(node.id), content: render(node.id) },
          id: node.id,
          position: previous?.position ?? { x: index * 420, y: 0 },
          type: "stage" as const,
        };
      })
    );
  }, [flow, render, below, setNodes]);

  const layoutKey = JSON.stringify([
    nodes.map((node) => `${node.id}:${node.measured?.height ?? 0}`),
    edges.map((edge) => edge.id),
  ]);
  // biome-ignore lint/correctness/useExhaustiveDependencies: the layout key names every input that moves a stage.
  useEffect(() => {
    if (!initialized) return;
    const current = instance.getNodes();
    if (!current.length || current.some((node) => !node.measured?.height)) return;
    let cancelled = false;
    elk
      .layout({
        children: current.map((node) => ({
          height: node.measured?.height ?? 200,
          id: node.id,
          width: node.measured?.width ?? 340,
        })),
        edges: edges.map((edge) => ({
          id: edge.id,
          sources: [edge.source],
          targets: [edge.target],
        })),
        id: "experiment",
        layoutOptions: {
          "elk.algorithm": "layered",
          "elk.direction": "RIGHT",
          "elk.layered.spacing.nodeNodeBetweenLayers": "96",
          "elk.spacing.nodeNode": "48",
        },
      })
      .then((layout) => {
        if (cancelled) return;
        setNodes((latest) =>
          latest.map((node) => {
            const at = layout.children?.find((item) => item.id === node.id);
            return at ? { ...node, position: { x: at.x ?? 0, y: at.y ?? 0 } } : node;
          })
        );
        // The first layout opens at the top left; a stage added or removed later brings the
        // whole flow into view.
        const ids = current.map((node) => node.id).join(",");
        if (placed.current === null) void instance.setViewport(view ?? { x: 32, y: 32, zoom: 0.9 });
        else if (placed.current !== ids)
          // After the moved positions render, so the view fits where the stages now are.
          requestAnimationFrame(
            () => void instance.fitView({ duration: 200, maxZoom: 0.9, padding: 0.15 })
          );
        placed.current = ids;
      })
      .catch((error) => {
        if (!cancelled) notify.error(error, "Stage layout unavailable");
      });
    return () => {
      cancelled = true;
    };
  }, [initialized, layoutKey]);

  useEffect(() => {
    if (!reveal) return;
    const node = instance.getNode(reveal.id);
    if (node)
      void instance.setCenter(
        node.position.x + (node.measured?.width ?? 340) / 2,
        node.position.y + (node.measured?.height ?? 200) / 2,
        { duration: 250, zoom: instance.getZoom() }
      );
  }, [reveal, instance]);

  return (
    <ReactFlow<StageNode>
      aria-label="Experiment stages"
      colorMode="dark"
      deleteKeyCode={null}
      edges={edges}
      edgesReconnectable={false}
      maxZoom={1.4}
      minZoom={0.2}
      nodes={nodes}
      nodesConnectable={false}
      nodesDraggable={false}
      nodeTypes={NODE_TYPES}
      onInit={onView}
      onNodesChange={onNodesChange}
      panOnScroll
      proOptions={{ hideAttribution: true }}
      zoomOnDoubleClick={false}
    >
      <Background
        bgColor="var(--background)"
        color="var(--border)"
        gap={20}
        size={1}
        variant={BackgroundVariant.Dots}
      />
    </ReactFlow>
  );
}

/** The flow as a read-only graph of stage cards, laid out left to right. Structure changes
 *  come from stage settings and the experiment's agent, not from dragging. */
export function StageCanvas(props: Parameters<typeof Canvas>[0]) {
  return (
    <ReactFlowProvider>
      <Canvas {...props} />
    </ReactFlowProvider>
  );
}
