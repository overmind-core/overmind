// Adapted from the supplied Tool UI table; Workshop owns filtering and pagination.
import { useMemo } from "react";

import { Button } from "@/components/ui/button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import { sortData } from "./utilities";

interface Column {
  key: string;
  label: string;
  align: "left" | "right";
}
interface Sort {
  by?: string;
  direction?: "asc" | "desc";
}

export function DataTable({
  columns,
  data: rawData,
  rowIdKey,
  sort,
  id,
  onSortChange,
}: {
  columns: Column[];
  data: Record<string, unknown>[];
  rowIdKey: string;
  sort: Sort;
  id: string;
  onSortChange: (next: Sort) => void;
}) {
  const data = useMemo(
    () =>
      sort.by && sort.direction ? sortData(rawData, sort.by, sort.direction, "en-US") : rawData,
    [rawData, sort.by, sort.direction]
  );
  const toggleSort = (key: string) => {
    const direction =
      sort.by !== key || !sort.direction ? "asc" : sort.direction === "asc" ? "desc" : undefined;
    onSortChange({ by: direction ? key : undefined, direction });
  };
  const label = columns.find((column) => column.key === sort.by)?.label ?? sort.by;
  const announcement =
    sort.by && sort.direction
      ? `Sorted by ${label}, ${sort.direction === "asc" ? "ascending" : "descending"}`
      : "";
  return (
    <div
      className="@container w-full min-w-0"
      data-layout="table"
      data-slot="data-table"
      data-tool-ui-id={id}
    >
      <div className="block">
        <div className="relative">
          <div className="bg-card relative w-full overflow-clip overflow-y-auto rounded-md border touch-pan-x">
            <Table>
              {columns.length > 0 && (
                <colgroup>
                  {columns.map((column) => (
                    <col key={column.key} />
                  ))}
                </colgroup>
              )}
              {data.length === 0 ? (
                <TableBody>
                  <TableRow className="bg-card h-24 text-center">
                    <TableCell aria-live="polite" colSpan={columns.length} role="status">
                      No data available
                    </TableCell>
                  </TableRow>
                </TableBody>
              ) : (
                <>
                  <TooltipProvider delayDuration={300}>
                    <TableHeader>
                      <TableRow className="hover:bg-transparent">
                        {columns.map((column, index) => (
                          <DataTableHead
                            column={column}
                            columnIndex={index}
                            key={column.key}
                            sort={sort}
                            toggleSort={toggleSort}
                            totalColumns={columns.length}
                          />
                        ))}
                      </TableRow>
                    </TableHeader>
                  </TooltipProvider>
                  <TableBody>
                    {data.map((row) => (
                      <TableRow key={String(row[rowIdKey])}>
                        {columns.map((column) => (
                          <TableCell
                            className={cn("px-5 py-3", column.align === "right" && "text-right")}
                            key={column.key}
                          >
                            {row[column.key] == null || row[column.key] === "" ? (
                              <span className="text-muted-foreground">—</span>
                            ) : (
                              String(row[column.key])
                            )}
                          </TableCell>
                        ))}
                      </TableRow>
                    ))}
                  </TableBody>
                </>
              )}
            </Table>
          </div>
        </div>
      </div>
      {announcement && (
        <div aria-live="polite" className="sr-only">
          {announcement}
        </div>
      )}
    </div>
  );
}

function SortIcon({ state }: { state?: "asc" | "desc" }) {
  let char = "⇅";
  let className = "opacity-20";

  if (state === "asc") {
    char = "↑";
    className = "";
  }

  if (state === "desc") {
    char = "↓";
    className = "";
  }

  return (
    <span aria-hidden className={cn("min-w-4 shrink-0 text-center", className)}>
      {char}
    </span>
  );
}

function DataTableHead({
  column,
  columnIndex,
  totalColumns,
  sort,
  toggleSort,
}: {
  column: Column;
  columnIndex: number;
  totalColumns: number;
  sort: Sort;
  toggleSort: (key: string) => void;
}) {
  const { by: sortBy, direction: sortDirection } = sort;
  const isFirstColumn = columnIndex === 0;
  const isLastColumn = columnIndex === totalColumns - 1;

  const isSorted = sortBy === column.key;
  const direction = isSorted ? sortDirection : undefined;

  const handleClick = () => {
    toggleSort(column.key);
  };

  const shouldShowTooltip = column.label.length > 15;
  const align = column.align;
  const alignClass = align === "right" ? "text-right" : undefined;
  const buttonAlignClass = cn(
    "min-w-0 gap-1 font-normal",
    align === "right" && "text-right",
    align === "left" && "text-left"
  );
  const labelAlignClass = align === "right" ? "text-right" : "text-left";

  return (
    <TableHead
      aria-sort={isSorted ? (direction === "asc" ? "ascending" : "descending") : undefined}
      className={cn(alignClass, isFirstColumn && "pl-1", isLastColumn && "pr-1")}
      scope="col"
    >
      <Button
        aria-label={
          `Sort by ${column.label}` +
          (isSorted && direction ? ` (${direction === "asc" ? "ascending" : "descending"})` : "")
        }
        className={cn(
          buttonAlignClass,
          "w-fit min-w-10 font-normal no-underline text-muted-foreground",
          isFirstColumn && "pl-4",
          isLastColumn && "pr-4"
        )}
        onClick={handleClick}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            handleClick();
          }
        }}
        size="xs"
        type="button"
        variant="link"
      >
        {shouldShowTooltip ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <span className={cn("truncate", labelAlignClass)}>
                <span className={labelAlignClass}>{column.label}</span>
              </span>
            </TooltipTrigger>
            <TooltipContent>
              <p>{column.label}</p>
            </TooltipContent>
          </Tooltip>
        ) : (
          <span className={cn("truncate", labelAlignClass)}>{column.label}</span>
        )}
        <SortIcon state={direction} />
      </Button>
    </TableHead>
  );
}
