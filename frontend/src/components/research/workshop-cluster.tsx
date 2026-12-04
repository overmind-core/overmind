import { type ReactNode, useEffect, useRef, useState } from "react";

import { getSmoothStepPath, Position } from "@xyflow/react";

import { NotebookCellContent } from "@/components/datasets/notebook/cell";
import { partitionLabels } from "@/components/datasets/notebook/output";
import { downloadExport } from "@/hooks/use-datasets";
import { notify } from "@/lib/notify";
import type { DatasetPreparation } from "@/openapi";
import { workshopDeckOutput, workshopLevels } from "./workshop-graph";

export function WorkshopCluster({
  preparation,
  connections,
  cellWidth,
  collapsed = false,
  referencedCells = [],
}: {
  preparation: DatasetPreparation;
  connections?: ReactNode;
  cellWidth: number;
  collapsed?: boolean;
  referencedCells?: string[];
}) {
  const root = useRef<HTMLDivElement>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [paths, setPaths] = useState<{ id: string; path: string }[]>([]);
  const levels = workshopLevels(preparation);
  const top = workshopDeckOutput(preparation, referencedCells);
  const deck = [top, ...preparation.nodes.filter((entry) => entry !== top).reverse()].filter(
    (entry) => entry !== undefined
  );
  const topology = JSON.stringify(preparation.edges);
  const cellsKey = preparation.nodes.map((entry) => entry.cell.id).join(",");
  // biome-ignore lint/correctness/useExhaustiveDependencies: observe newly loaded cells and remeasure when their arrangement changes.
  useEffect(() => {
    const element = root.current;
    if (!element || collapsed) return;
    const measure = () => {
      const bounds = element.getBoundingClientRect();
      const scale = bounds.width / element.offsetWidth || 1;
      const cells = new Map(
        [...element.querySelectorAll<HTMLElement>("[data-cluster-cell]")].map((cell) => [
          cell.dataset.clusterCell,
          cell.querySelector<HTMLElement>("[data-cell-frame]")?.getBoundingClientRect(),
        ])
      );
      setPaths(
        (JSON.parse(topology) as DatasetPreparation["edges"]).flatMap((edge) => {
          const source = cells.get(edge.source),
            target = cells.get(edge.target);
          if (!source || !target) return [];
          const [path] = getSmoothStepPath({
            borderRadius: 12,
            sourcePosition: Position.Bottom,
            sourceX: (source.left + source.width / 2 - bounds.left) / scale,
            sourceY: (source.bottom - bounds.top) / scale,
            targetPosition: Position.Top,
            targetX: (target.left + target.width / 2 - bounds.left) / scale,
            targetY: (target.top - bounds.top) / scale,
          });
          return [{ id: `${edge.source}:${edge.target}`, path }];
        })
      );
    };
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    for (const cell of element.querySelectorAll("[data-cluster-cell]")) observer.observe(cell);
    measure();
    return () => observer.disconnect();
  }, [topology, cellsKey, collapsed, cellWidth]);
  return (
    <div
      aria-label={collapsed ? "Data Workshop cell deck" : "Data Workshop cell cluster"}
      className="workshop-cell-stack nodrag nopan"
      ref={root}
      style={{
        gap: collapsed ? 0 : "64px 32px",
        gridTemplateColumns: `repeat(${collapsed ? 1 : Math.max(1, ...levels.map((level) => level.length))}, ${cellWidth}px)`,
        paddingBottom: collapsed ? Math.min(2, Math.max(0, deck.length - 1)) * 6 : 0,
        paddingRight: collapsed ? Math.min(2, Math.max(0, deck.length - 1)) * 4 : 0,
      }}
    >
      {!collapsed && (
        <svg
          aria-hidden="true"
          className="pointer-events-none absolute inset-0 h-full w-full overflow-visible"
        >
          {paths.map((edge) => (
            <path
              d={edge.path}
              fill="none"
              key={edge.id}
              stroke="var(--border)"
              strokeWidth="1.5"
            />
          ))}
        </svg>
      )}
      {preparation.nodes.map((entry) => {
        const index = deck.indexOf(entry);
        const row = levels.findIndex((level) => level.includes(entry));
        const rear = collapsed && index > 0;
        return (
          <div
            aria-hidden={rear || undefined}
            data-cluster-cell={entry.cell.id}
            hidden={collapsed && index > 2}
            inert={rear || undefined}
            key={entry.cell.id}
            style={{
              gridColumn: collapsed ? 1 : levels[row].indexOf(entry) + 1,
              gridRow: collapsed ? 1 : row + 1,
              transform: collapsed ? `translate(${index * 4}px, ${index * 6}px)` : undefined,
              width: cellWidth,
              zIndex: collapsed ? deck.length - index : 1,
            }}
          >
            <NotebookCellContent
              actions={{
                onExport: (format) =>
                  void downloadExport(
                    entry.dataset,
                    entry.cell.id,
                    format,
                    `${entry.datasetName}-${entry.cell.version}`
                  ).catch((error) => notify.error(error, "Export failed")),
              }}
              active={entry === top}
              capabilities={[]}
              capabilityName=""
              cell={entry.cell}
              collapsed={collapsed}
              connections={entry === top ? connections : undefined}
              datasetId={entry.dataset}
              defaultTableOpen={false}
              editable={false}
              intent={entry.intent}
              onSelect={() => setSelected(entry.cell.id)}
              roleLabel={partitionLabels[entry.role] || entry.role}
              selected={selected === entry.cell.id}
              terminal={!preparation.edges.some((edge) => edge.source === entry.cell.id)}
            />
          </div>
        );
      })}
    </div>
  );
}
