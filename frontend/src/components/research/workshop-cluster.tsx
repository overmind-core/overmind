import { useEffect, useRef, useState } from "react";

import { getSmoothStepPath, Position } from "@xyflow/react";

import { outputNodes } from "@/components/datasets/notebook/output";
import type { DatasetPreparation } from "@/openapi";
import { ExperimentWorkshopCell } from "./workshop-cell";
import { workshopDeckOutput, workshopLevels } from "./workshop-graph";

export function WorkshopCluster({
  preparation,
  cellWidth,
  collapsed = false,
  referencedCells = [],
}: {
  preparation: DatasetPreparation;
  cellWidth: number;
  collapsed?: boolean;
  referencedCells?: string[];
}) {
  const root = useRef<HTMLDivElement>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [paths, setPaths] = useState<{ id: string; path: string }[]>([]);
  const outputs = outputNodes(preparation.nodes, preparation.selected ?? undefined);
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
      const cells = new Map(
        [...element.querySelectorAll<HTMLElement>("[data-cluster-cell]")].map((cell) => [
          cell.dataset.clusterCell,
          cell,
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
            sourceX: source.offsetLeft + source.offsetWidth / 2,
            sourceY: source.offsetTop + source.offsetHeight,
            targetPosition: Position.Top,
            targetX: target.offsetLeft + target.offsetWidth / 2,
            targetY: target.offsetTop,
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
        paddingBottom: collapsed ? Math.max(0, deck.length - 1) * 22 : 0,
        paddingRight: collapsed ? Math.max(0, deck.length - 1) * 6 : 0,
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
            inert={rear || undefined}
            key={entry.cell.id}
            style={{
              gridColumn: collapsed ? 1 : levels[row].indexOf(entry) + 1,
              gridRow: collapsed ? 1 : row + 1,
              transform: collapsed ? `translate(${index * 6}px, ${index * 22}px)` : undefined,
              width: cellWidth,
              zIndex: collapsed ? deck.length - index : 1,
            }}
          >
            <ExperimentWorkshopCell
              active={outputs.some((output) => output.cell.id === entry.cell.id)}
              entry={entry}
              onSelect={() => setSelected(entry.cell.id)}
              selected={selected === entry.cell.id}
              terminal={!preparation.edges.some((edge) => edge.source === entry.cell.id)}
            />
          </div>
        );
      })}
    </div>
  );
}
