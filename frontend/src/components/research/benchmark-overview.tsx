import { useQueries } from "@tanstack/react-query";

import api from "@/client";
import { ModelProviderChip } from "@/components/model-provider-chip";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Icon } from "@/components/ui/icons";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { benchmarkRows } from "./benchmark-rows";
import type { ExperimentBlock, ExperimentDocument } from "./document";

const partitionName = (value?: string) =>
  ({ development: "Development", final: "Final holdout", train: "Training" })[value ?? ""];

export function BenchmarkOverview({
  document,
  nodes,
  onSelect,
  onEdit,
}: {
  document: ExperimentDocument;
  nodes: ExperimentBlock[];
  onSelect: (id: string) => void;
  onEdit: (id: string) => void;
}) {
  const rows = benchmarkRows(document, nodes);
  const setIds = [...new Set(rows.flatMap((row) => (row.suite.id ? [row.suite.id] : [])))];
  const sets = useQueries({
    queries: setIds.map((id) => ({
      queryFn: () => api.evalSets.evalSetsRetrieve({ id }),
      queryKey: ["eval-set", id],
      staleTime: 30_000,
    })),
  });
  return (
    <div className="nodrag nopan nowheel space-y-2">
      <Table aria-label="Benchmark entries" className="min-w-0 table-fixed text-xs">
        <TableHeader>
          <TableRow className="border-0 hover:bg-transparent">
            <TableHead className="w-[38%] px-1 font-normal">Model</TableHead>
            <TableHead className="w-[26%] px-1 font-normal">Eval / benchmark set</TableHead>
            <TableHead className="w-[36%] px-1 font-normal">Dataset</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((row) => {
            const candidate = row.candidate;
            const model = candidate?.model ?? candidate?.title ?? "Not specified";
            const suite =
              (row.suite.id ? sets[setIds.indexOf(row.suite.id)]?.data?.name : undefined) ??
              row.suite.title;
            return (
              <TableRow className="border-0" key={row.key}>
                <TableCell className="px-1 py-1">
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <span
                        aria-label={`Model: ${model}${candidate?.kind === "trained" ? " (fine-tuned)" : ""}`}
                        className="flex min-w-0 flex-col justify-center gap-0.5"
                      >
                        {candidate?.model ? (
                          <ModelProviderChip
                            className="h-auto max-w-full border-0 bg-transparent p-0 text-xs"
                            compact
                            model={candidate.model}
                            showProviderName={false}
                          />
                        ) : (
                          <span className="max-w-full truncate">{model}</span>
                        )}
                        {candidate?.kind === "trained" && (
                          <span className="text-muted-foreground">Fine-tuned</span>
                        )}
                      </span>
                    </TooltipTrigger>
                    <TooltipContent>
                      {model}
                      {candidate?.kind === "trained" ? " · Fine-tuned" : ""}
                    </TooltipContent>
                  </Tooltip>
                </TableCell>
                <TableCell className="px-1 py-1">
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <Button
                        aria-label={`Benchmark: ${suite}`}
                        className="min-w-0 max-w-full justify-start"
                        onClick={() => onEdit(row.nodes[0])}
                        size="xs"
                        variant="secondary"
                      >
                        <Icon.eval className="text-muted-foreground" />
                        <span className="truncate">{suite}</span>
                      </Button>
                    </TooltipTrigger>
                    <TooltipContent>{suite}</TooltipContent>
                  </Tooltip>
                </TableCell>
                <TableCell className="px-1 py-1">
                  <div className="flex min-w-0 flex-col items-start gap-0.5">
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          aria-label={`Dataset: ${row.dataset.title}${partitionName(row.dataset.partition) ? ` · ${partitionName(row.dataset.partition)}` : ""}`}
                          className="min-w-0 max-w-full justify-start"
                          onClick={() =>
                            row.dataset.node ? onSelect(row.dataset.node) : onEdit(row.nodes[0])
                          }
                          size="xs"
                          variant="secondary"
                        >
                          <Icon.dataset className="text-muted-foreground" />
                          <span className="truncate">{row.dataset.title}</span>
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent>
                        {row.dataset.title}
                        {partitionName(row.dataset.partition)
                          ? ` · ${partitionName(row.dataset.partition)}`
                          : ""}
                      </TooltipContent>
                    </Tooltip>
                    {partitionName(row.dataset.partition) && (
                      <span className="flex items-center gap-1 text-muted-foreground">
                        {row.dataset.partition === "final" && <Icon.lock className="size-3" />}
                        {partitionName(row.dataset.partition)}
                      </span>
                    )}
                  </div>
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
      {nodes.length === 1 ? (
        <Button onClick={() => onEdit(nodes[0].id)} size="xs" variant="secondary">
          <Icon.settings />
          Settings
        </Button>
      ) : (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button size="xs" variant="secondary">
              <Icon.settings />
              Settings
              <Icon.chevronDown />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="start">
            {nodes.map((node) => (
              <DropdownMenuItem key={node.id} onSelect={() => onEdit(node.id)}>
                {node.title}
              </DropdownMenuItem>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );
}
