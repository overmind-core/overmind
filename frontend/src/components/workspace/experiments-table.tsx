import {
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import type { ColumnDef } from "@tanstack/react-table";

import api from "@/client";
import { EntityRef } from "@/components/entity-ref";
import { getModelProviderInfo, ModelProviderChip } from "@/components/model-provider-chip";
import { Badge } from "@/components/ui/badge";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { DataTable } from "@/components/ui/data-table";
import { DateTime } from "@/components/ui/datetime";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { ListToolbar } from "@/components/ui/list-toolbar";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { SearchInput } from "@/components/ui/search-input";
import { datasetDisplayName, useProjectDatasetsQuery } from "@/hooks/use-datasets";
import { notify } from "@/lib/notify";
import { newWorkspaceTab } from "@/lib/workspace-navigation";
import type { ExperimentList } from "@/openapi";

const RenameContext = createContext<{ id: string | null; stop: () => void }>({
  id: null,
  stop: () => {},
});

function ExperimentName({ experiment }: { experiment: ExperimentList }) {
  const { id, stop } = useContext(RenameContext);
  return id === experiment.id ? (
    <NameEditor experiment={experiment} onDone={stop} />
  ) : (
    <span className="truncate text-sm text-foreground">{experiment.name}</span>
  );
}

function NameEditor({ experiment, onDone }: { experiment: ExperimentList; onDone: () => void }) {
  const [name, setName] = useState(experiment.name);
  const inputRef = useRef<HTMLInputElement>(null);
  const openedAt = useRef(performance.now());
  const queryClient = useQueryClient();
  const rename = useMutation({
    mutationFn: (name: string) =>
      api.researchExperiments.researchExperimentsPartialUpdate({
        id: experiment.id,
        patchedExperimentRenameRequest: { name },
      }),
    onError: (error) => notify.error(error, "Rename failed"),
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: ["research-experiments", experiment.project],
      });
      void queryClient.invalidateQueries({ queryKey: ["research-experiment", experiment.id] });
      onDone();
    },
  });
  useEffect(() => {
    inputRef.current?.focus();
    inputRef.current?.select();
  }, []);
  const save = () => {
    if (rename.isPending) return;
    const trimmed = name.trim();
    if (!trimmed || trimmed === experiment.name) onDone();
    else rename.mutate(trimmed);
  };
  return (
    <input
      aria-label={`Rename ${experiment.name}`}
      className="h-7 min-w-0 w-full rounded-sm border border-border bg-wash-raised px-2 text-sm text-foreground focus:border-ring focus:outline-none"
      disabled={rename.isPending}
      maxLength={255}
      onBlur={(event) => {
        // Closing the row menu restores focus to its trigger after this input mounts.
        if (performance.now() - openedAt.current < 400 && event.relatedTarget) {
          event.currentTarget.focus();
          return;
        }
        save();
      }}
      onChange={(event) => setName(event.target.value)}
      onKeyDown={(event) => {
        if (event.key === "Enter") save();
        if (event.key === "Escape") onDone();
      }}
      ref={inputRef}
      value={name}
    />
  );
}

function SearchableFilter({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: string;
  options: { value: string; label: string; content?: ReactNode }[];
  onChange: (value: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const selected = options.find((option) => option.value === value);
  return (
    <Popover
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) setSearch("");
      }}
      open={open}
    >
      <PopoverTrigger asChild>
        <button
          aria-expanded={open}
          aria-label={`Filter by ${label.toLowerCase()}`}
          className="flex h-8 w-[180px] items-center justify-between gap-2 rounded-sm bg-control px-3 text-sm hover:bg-control-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/60"
          type="button"
        >
          <span className="min-w-0 truncate">{selected?.content ?? selected?.label}</span>
          <Icon.chevronDown
            aria-hidden
            className="size-4 shrink-0 text-muted-foreground opacity-50"
          />
        </button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-[260px] p-0">
        <Command label={label} shouldFilter={false}>
          <CommandInput
            aria-label={`Search ${label.toLowerCase()}s`}
            onValueChange={setSearch}
            placeholder={`Search ${label.toLowerCase()}s…`}
            value={search}
          />
          <CommandList className="max-h-64">
            <CommandEmpty>No matching {label.toLowerCase()}s</CommandEmpty>
            <CommandGroup>
              {options
                .filter((option) =>
                  `${option.label} ${option.value}`
                    .toLowerCase()
                    .includes(search.trim().toLowerCase())
                )
                .map((option) => (
                  <CommandItem
                    key={option.value}
                    onSelect={() => {
                      onChange(option.value);
                      setOpen(false);
                    }}
                    value={option.value}
                  >
                    <span className="min-w-0 flex-1 truncate">
                      {option.content ?? option.label}
                    </span>
                    {option.value === value && (
                      <Icon.success aria-label="Selected" className="size-4 shrink-0" />
                    )}
                  </CommandItem>
                ))}
            </CommandGroup>
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

export function ExperimentsTable({ projectId, active }: { projectId: string; active: boolean }) {
  const navigate = useNavigate();
  const [search, setSearch] = useState("");
  const [dataset, setDataset] = useState("all");
  const [model, setModel] = useState("all");
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<ExperimentList | null>(null);
  const queryClient = useQueryClient();
  const destroy = useMutation({
    mutationFn: (id: string) => api.researchExperiments.researchExperimentsDestroy({ id }),
    onSuccess: (_, id) => {
      setDeleteTarget(null);
      void queryClient.invalidateQueries({ queryKey: ["research-experiments", projectId] });
      void queryClient.invalidateQueries({ queryKey: ["research-experiment", id] });
    },
  });
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(25);
  const [ordering, setOrdering] = useState<string | undefined>("-lastRunAt");
  const datasets = useProjectDatasetsQuery(projectId, active);
  const query = useQuery({
    enabled: active,
    queryFn: async ({ signal }) => {
      const rows: ExperimentList[] = [];
      for (let page = 1; ; page++) {
        const result = await api.researchExperiments.researchExperimentsList(
          { page, pageSize: 100, project: projectId },
          { signal }
        );
        rows.push(...result.results);
        if (!result.next) return rows;
      }
    },
    queryKey: ["research-experiments", projectId, "table"],
    refetchInterval: active ? 30_000 : false,
  });
  const names = useMemo(
    () => new Map(datasets.data?.map((row) => [row.id, datasetDisplayName(row)])),
    [datasets.data]
  );
  const columns = useMemo<ColumnDef<ExperimentList>[]>(
    () => [
      {
        accessorKey: "name",
        cell: ({ row }) => <ExperimentName experiment={row.original} />,
        header: "Name",
        meta: { orderingField: "name" },
        minSize: 200,
        size: 300,
      },
      {
        accessorKey: "lastRunAt",
        cell: ({ row }) => (
          <DateTime
            className="whitespace-nowrap text-sm text-muted-foreground"
            value={row.original.lastRunAt}
          />
        ),
        header: "Last ran",
        meta: { orderingField: "lastRunAt" },
        size: 150,
      },
      {
        accessorKey: "createdAt",
        cell: ({ row }) => (
          <DateTime
            className="whitespace-nowrap text-sm text-muted-foreground"
            value={row.original.createdAt}
          />
        ),
        header: "Created",
        meta: { orderingField: "createdAt" },
        size: 150,
      },
      {
        cell: ({ row }) => {
          const ids = row.original.datasets;
          return ids.length ? (
            <div className="flex min-w-0 items-center gap-1.5 overflow-hidden whitespace-nowrap">
              {ids.slice(0, 2).map((id) => (
                <EntityRef
                  className="min-w-0"
                  id={id}
                  key={id}
                  kind="dataset"
                  name={names.get(id)}
                  projectId={projectId}
                />
              ))}
              {ids.length > 2 && (
                <Badge
                  className="h-6 shrink-0 px-1.5 font-mono leading-none tabular-nums"
                  title={`${ids.length - 2} more datasets`}
                  variant="neutral"
                >
                  +{ids.length - 2}
                </Badge>
              )}
            </div>
          ) : (
            "—"
          );
        },
        header: "Datasets",
        id: "datasets",
        meta: { noTruncate: true },
        minSize: 180,
        size: 240,
      },
      {
        cell: ({ row }) => {
          const models = row.original.models;
          return models.length ? (
            <div className="flex min-w-0 items-center gap-1.5 overflow-hidden whitespace-nowrap">
              {models.slice(0, 2).map((model) => (
                <ModelProviderChip className="min-w-0" compact key={model} model={model} />
              ))}
              {models.length > 2 && (
                <Badge
                  className="h-6 shrink-0 px-1.5 font-mono leading-none tabular-nums"
                  title={`${models.length - 2} more models`}
                  variant="neutral"
                >
                  +{models.length - 2}
                </Badge>
              )}
            </div>
          ) : (
            "—"
          );
        },
        header: "Models",
        id: "models",
        meta: { noTruncate: true },
        minSize: 180,
        size: 240,
      },
    ],
    [names, projectId]
  );
  const rows = query.data ?? [];
  const datasetIds = [...new Set(rows.flatMap((row) => row.datasets))].sort((a, b) =>
    (names.get(a) ?? a).localeCompare(names.get(b) ?? b)
  );
  const models = [...new Set(rows.flatMap((row) => row.models))].sort();
  const filtered = rows.filter(
    (row) =>
      row.name.toLowerCase().includes(search.trim().toLowerCase()) &&
      (dataset === "all" || row.datasets.includes(dataset)) &&
      (model === "all" || row.models.includes(model))
  );
  const key = ordering?.replace(/^-/, "") ?? "lastRunAt";
  filtered.sort((a, b) => {
    const va =
      key === "name"
        ? a.name
        : key === "createdAt"
          ? a.createdAt.getTime()
          : a.lastRunAt?.getTime();
    const vb =
      key === "name"
        ? b.name
        : key === "createdAt"
          ? b.createdAt.getTime()
          : b.lastRunAt?.getTime();
    if (va == null) return vb == null ? 0 : 1;
    if (vb == null) return -1;
    return (
      (typeof va === "string" && typeof vb === "string"
        ? va.localeCompare(vb)
        : Number(va) - Number(vb)) * (ordering?.startsWith("-") ? -1 : 1)
    );
  });
  const currentPage = Math.min(page, Math.max(1, Math.ceil(filtered.length / pageSize)));
  const hasFilters = !!search || dataset !== "all" || model !== "all";
  const clear = () => {
    setSearch("");
    setDataset("all");
    setModel("all");
    setPage(1);
  };
  return (
    <RenameContext.Provider value={{ id: renamingId, stop: () => setRenamingId(null) }}>
      <DataTable
        columns={columns}
        data={{
          count: filtered.length,
          results: filtered.slice((currentPage - 1) * pageSize, currentPage * pageSize),
        }}
        emptyState={
          <EmptyState
            className="min-h-0 flex-1"
            icon={Icon.history}
            size="section"
            title="No experiments yet"
          />
        }
        error={query.error}
        getRowId={(row) => row.id}
        hasActiveFilters={hasFilters}
        isLoading={query.isPending}
        onClearFilters={clear}
        onOrderingChange={(value) => {
          setOrdering(value);
          setPage(1);
        }}
        onPageChange={setPage}
        onPageSizeChange={(value) => {
          setPageSize(value);
          setPage(1);
        }}
        onRetry={() => query.refetch()}
        onRowClick={(row) =>
          void navigate({
            params: { experimentId: row.id },
            search: { projectId, workspaceTab: `/experiments:${row.id}` },
            to: "/experiments/$experimentId",
          })
        }
        onRowOpenInTab={(row) =>
          void navigate({
            params: { experimentId: row.id },
            search: { projectId, workspaceTab: newWorkspaceTab("/experiments") },
            to: "/experiments/$experimentId",
          })
        }
        ordering={ordering}
        page={currentPage}
        pageSize={pageSize}
        rowActions={(row) => [
          {
            icon: <Icon.edit aria-hidden />,
            label: "Rename",
            onSelect: () => setRenamingId(row.id),
          },
          {
            destructive: true,
            disabled: destroy.isPending && destroy.variables === row.id,
            icon: <Icon.delete aria-hidden />,
            label: "Delete experiment",
            onSelect: () => {
              destroy.reset();
              setDeleteTarget(row);
            },
          },
        ]}
        storageKey="home-experiments"
        toolbar={
          <ListToolbar
            filters={
              <>
                <SearchableFilter
                  label="Dataset"
                  onChange={(value) => {
                    setDataset(value);
                    setPage(1);
                  }}
                  options={[
                    { label: "All datasets", value: "all" },
                    ...datasetIds.map((id) => ({ label: names.get(id) ?? id, value: id })),
                  ]}
                  value={dataset}
                />
                <SearchableFilter
                  label="Model"
                  onChange={(value) => {
                    setModel(value);
                    setPage(1);
                  }}
                  options={[
                    { label: "All models", value: "all" },
                    ...models.map((name) => ({
                      content: <ModelProviderChip compact model={name} showProviderName={false} />,
                      label: getModelProviderInfo(name).modelLabel || name,
                      value: name,
                    })),
                  ]}
                  value={model}
                />
              </>
            }
            hasActiveFilters={hasFilters}
            onClearFilters={clear}
            search={
              <SearchInput
                className="min-w-[200px] flex-1"
                label="Search experiments"
                onChange={(event) => {
                  setSearch(event.target.value);
                  setPage(1);
                }}
                onClear={() => {
                  setSearch("");
                  setPage(1);
                }}
                placeholder="Search experiments"
                value={search}
              />
            }
          />
        }
      />
      <ConfirmDialog
        confirmLabel="Delete"
        description={
          deleteTarget ? `Delete “${deleteTarget.name}” from experiment history?` : undefined
        }
        destructive
        error={destroy.error}
        isPending={destroy.isPending}
        keepOpenOnError
        onConfirm={async () => {
          if (deleteTarget) await destroy.mutateAsync(deleteTarget.id);
        }}
        onOpenChange={(open) => {
          if (!open && !destroy.isPending) setDeleteTarget(null);
        }}
        open={!!deleteTarget}
        title="Delete experiment?"
      />
    </RenameContext.Provider>
  );
}
