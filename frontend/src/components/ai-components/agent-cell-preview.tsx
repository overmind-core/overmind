import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { isVisibleDatasetColumn, type RowsPage, useRowsQuery } from "@/hooks/use-datasets";
import { cn } from "@/lib/utils";
import type { AgentTaskDetail } from "@/openapi";
import { FileDiff } from "./file-diff";

type Cell = {
  cell: string;
  dataset: string;
  dataset_name: string;
  title: string;
  produced?: boolean;
  training_input?: boolean;
};

export function activityCells(family: AgentTaskDetail[]) {
  const cells = new Map<string, Cell>();
  for (const task of family) {
    const rows = task.result?.data_cells;
    if (!Array.isArray(rows)) continue;
    for (const item of rows) {
      if (typeof item?.cell !== "string" || typeof item.dataset !== "string") continue;
      const previous = cells.get(item.cell);
      cells.set(item.cell, {
        ...item,
        produced: previous?.produced || item.produced,
        training_input: previous?.training_input || item.training_input,
      });
    }
  }
  return [...cells.values()];
}

const PAGE = 5;

function changes(page: RowsPage, fields: string[]) {
  const before: string[] = [];
  const after: string[] = [];
  for (const row of page.rows) {
    const mark = page.marks[String(row.source_row)];
    if (!mark) continue;
    for (const field of fields) {
      const label = `Source row ${row.source_row} · ${field} = `;
      if (!mark.added) {
        if (!mark.before || !Object.hasOwn(mark.before, field)) continue;
        before.push(label + JSON.stringify(mark.before[field]));
      }
      after.push(label + JSON.stringify(row[field]));
    }
  }
  return after.length ? { after: after.join("\n"), before: before.join("\n") } : null;
}

export function AgentCellPreview({ cell, onOpen }: { cell: Cell; onOpen: () => void }) {
  const [offset, setOffset] = useState(0);
  const { data, isError, isPlaceholderData, refetch } = useRowsQuery(cell.dataset, cell.cell, {
    diff: true,
    limit: PAGE,
    offset,
  });
  const fields = data?.columns.filter(isVisibleDatasetColumn).map((c) => c.name) ?? [];
  const diff = data && changes(data, fields);
  const range = data?.rows.length
    ? `Rows ${data.offset + 1}–${data.offset + data.rows.length}`
    : "";
  return (
    <Card className="min-w-0 overflow-hidden" data-slot="agent-cell">
      <button
        className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-wash-subtle focus-visible:ring-inset focus-visible:ring-2 focus-visible:ring-ring"
        onClick={onOpen}
        type="button"
      >
        <Icon.dataset className="size-4 shrink-0 text-info" />
        <span className="min-w-0 flex-1">
          <span className="block truncate text-sm font-medium">{cell.dataset_name}</span>
          <span className="block truncate text-xs text-muted-foreground">
            {cell.produced ? "Output cell" : "Existing cell"}
            {cell.training_input && " · Training input"} · {cell.title}
          </span>
        </span>
        {data && (
          <span className="text-xs tabular-nums text-muted-foreground">
            {data.total.toLocaleString()} rows
          </span>
        )}
        <Icon.chevronRight className="size-3.5 text-muted-foreground" />
      </button>
      {isError ? (
        <Button className="m-2" onClick={() => void refetch()} size="xs" variant="secondary">
          Retry cell preview
        </Button>
      ) : !data ? (
        <Skeleton className="m-3 h-20" />
      ) : (
        <>
          {data.rows.length > 0 && (
            <Table
              aria-label={cell.title}
              className="text-xs"
              containerClassName="border-t border-border/70"
            >
              <TableHeader>
                <TableRow>
                  {fields.map((field) => (
                    <TableHead className="h-7 px-3" key={field}>
                      {field}
                    </TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.rows.map((row) => {
                  const mark = data.marks[String(row.source_row)];
                  return (
                    <TableRow key={row._index}>
                      {fields.map((field) => {
                        const value = row[field];
                        const text = typeof value === "string" ? value : JSON.stringify(value);
                        const changed =
                          mark?.added || (mark?.before && Object.hasOwn(mark.before, field));
                        return (
                          <TableCell
                            className={cn(
                              "max-w-48 truncate px-3 py-1 tabular-nums",
                              changed && "bg-success/10 text-success"
                            )}
                            key={field}
                            title={text}
                          >
                            {text}
                          </TableCell>
                        );
                      })}
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
          {diff && <FileDiff {...diff} embedded file={range} key={data.offset} />}
          {data.total > PAGE && (
            <div className="flex items-center gap-1 border-t border-border/70 px-2 py-1 text-xs text-muted-foreground">
              <span className="mr-auto pl-1 tabular-nums">
                {range} of {data.total.toLocaleString()}
              </span>
              <Button
                aria-label="Previous rows"
                disabled={!offset || isPlaceholderData}
                onClick={() => setOffset(offset - PAGE)}
                size="icon-xs"
                variant="ghost"
              >
                <Icon.chevronLeft />
              </Button>
              <Button
                aria-label="Next rows"
                disabled={offset + PAGE >= data.total || isPlaceholderData}
                onClick={() => setOffset(offset + PAGE)}
                size="icon-xs"
                variant="ghost"
              >
                <Icon.chevronRight />
              </Button>
            </div>
          )}
        </>
      )}
    </Card>
  );
}
