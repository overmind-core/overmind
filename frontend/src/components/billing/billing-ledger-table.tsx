import { type ReactNode, useMemo, useState } from "react";

import { Link } from "@tanstack/react-router";
import type { ColumnDef } from "@tanstack/react-table";

import { CreditsAmount } from "@/components/ui/credits";
import { DataTable } from "@/components/ui/data-table";
import { DateTime } from "@/components/ui/datetime";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  type LedgerFilters,
  useBillingLedgerQuery,
  useCommercialBilling,
} from "@/hooks/use-billing-account";
import { useExperimentsQuery } from "@/hooks/use-experiments";
import { useProjectsList } from "@/hooks/use-projects";
import { PROSE, TITLE } from "@/lib/typography";
import { cn, formatOvermindCredits } from "@/lib/utils";
import type { BillingTelemetry } from "@/openapi";

const PAGE_SIZE = 10;
const ALL = "all";

const SERVICES = [
  ["finetuning-job", "Training"],
  ["evaluation", "Evaluation"],
  ["scoring", "Scoring"],
  ["inference", "Inference"],
  ["inference-ft-model", "Fine-tuned inference"],
  ["dedicated-inference", "Dedicated inference"],
  ["assistant", "Assistant"],
  ["workspace", "Assistant workspace"],
] as const;

const CAUSES: Record<string, string> = {
  api_key: "API key",
  assistant_thread: "Assistant",
  capability: "Capability",
  decision_performance: "Decision performance",
  dedicated_deployment: "Dedicated deployment",
  deployed_model: "Deployed model",
  eval_run: "Evaluation run",
  finetune_job: "Training job",
  native_evaluation: "Decision evaluation",
  signals: "Signals",
  span: "Span",
  trace: "Trace",
  training_preparation: "Training preparation",
  user: "Console",
  workspace_sandbox: "Workspace",
};

function amountCell(credits: number): { node: ReactNode; className: string } {
  const value = (
    <>
      {credits > 0 ? "+" : credits < 0 ? "−" : ""}
      <CreditsAmount usd={Math.abs(credits) / 100} />
    </>
  );
  if (credits > 0) return { className: "text-success", node: value };
  if (credits < 0) return { className: "text-foreground", node: value };
  return { className: "text-muted-foreground", node: value };
}

function Cause({ row }: { row: BillingTelemetry }) {
  if (!row.causeKind) return <span className="text-muted-foreground">—</span>;
  const label = `${CAUSES[row.causeKind] ?? row.causeKind} ${row.causeId?.slice(0, 8) ?? ""}`;
  const projectId = row.projectId ?? "";
  if (row.causeKind === "eval_run" && row.causeId && projectId)
    return (
      <Link
        className="font-medium text-foreground underline-offset-2 hover:underline"
        params={{ runId: row.causeId }}
        search={{ projectId }}
        to="/evaluations/runs/$runId"
      >
        {label}
      </Link>
    );
  if (row.causeKind === "finetune_job" && row.causeId && projectId)
    return (
      <Link
        className="font-medium text-foreground underline-offset-2 hover:underline"
        search={{ groupId: row.causeId, jobId: row.causeId, projectId }}
        to="/training"
      >
        {label}
      </Link>
    );
  return <span className="text-foreground">{label}</span>;
}

function Priced({ row }: { row: BillingTelemetry }) {
  if (row.quantity == null || row.unitCredits == null)
    return <span className="text-muted-foreground">{row.resource || "—"}</span>;
  return (
    <span className="text-muted-foreground" title={row.resource}>
      {Number(row.quantity).toLocaleString("en-US", { maximumFractionDigits: 1 })} {row.unit} ×{" "}
      {formatOvermindCredits(Number(row.unitCredits) / 100)} credits
    </span>
  );
}

const columns: ColumnDef<BillingTelemetry>[] = [
  {
    accessorKey: "timestamp",
    cell: ({ row }) => (
      <span className="text-muted-foreground">
        <DateTime value={row.original.timestamp} />
      </span>
    ),
    header: "When",
    meta: { orderingField: "timestamp" },
    minSize: 140,
    size: 170,
  },
  {
    accessorKey: "serviceLabel",
    cell: ({ row }) => (
      <span className="font-medium text-foreground">{row.original.serviceLabel}</span>
    ),
    header: "Service",
    meta: { orderingField: "service" },
    minSize: 110,
    size: 140,
  },
  {
    accessorKey: "causeKind",
    cell: ({ row }) => <Cause row={row.original} />,
    header: "Cause",
    minSize: 140,
    size: 180,
  },
  {
    accessorKey: "projectName",
    cell: ({ row }) => (
      <span className="text-muted-foreground">
        {row.original.projectName ?? (row.original.projectId ? "Deleted project" : "—")}
      </span>
    ),
    header: "Project",
    meta: { orderingField: "project__name" },
    minSize: 110,
    size: 140,
  },
  {
    accessorKey: "experimentId",
    cell: ({ row }) =>
      row.original.experimentId && row.original.projectId ? (
        <Link
          className="text-foreground underline-offset-2 hover:underline"
          params={{ experimentId: row.original.experimentId }}
          search={{ projectId: row.original.projectId }}
          to="/experiments/$experimentId"
        >
          Open
        </Link>
      ) : (
        <span className="text-muted-foreground">—</span>
      ),
    header: "Experiment",
    minSize: 90,
    size: 100,
  },
  {
    accessorKey: "actorEmail",
    cell: ({ row }) => (
      <span className="text-muted-foreground">{row.original.actorEmail ?? "—"}</span>
    ),
    header: "Started by",
    minSize: 120,
    size: 170,
  },
  {
    accessorKey: "quantity",
    cell: ({ row }) => <Priced row={row.original} />,
    header: "Quantity × price",
    minSize: 160,
    size: 220,
  },
  {
    accessorKey: "amount",
    cell: ({ row }) => {
      const amount = amountCell(Number(row.original.credits));
      return (
        <span className={cn("font-medium tabular-nums", amount.className)}>{amount.node}</span>
      );
    },
    header: "Credits",
    meta: { noTruncate: true, orderingField: "amount" },
    minSize: 100,
    size: 120,
  },
];

function FilterSelect({
  label,
  onChange,
  options,
  value,
}: {
  label: string;
  onChange: (value: string | undefined) => void;
  options: readonly (readonly [string, string])[];
  value: string | undefined;
}) {
  const id = `ledger-${label.toLowerCase()}`;
  return (
    <div className="min-w-40 space-y-1">
      <label className="text-xs text-muted-foreground" htmlFor={id}>
        {label}
      </label>
      <Select
        onValueChange={(next) => onChange(next === ALL ? undefined : next)}
        value={value ?? ALL}
      >
        <SelectTrigger aria-label={label} className="w-full" id={id}>
          <SelectValue>
            {options.find(([key]) => key === value)?.[1] ?? `All ${label.toLowerCase()}s`}
          </SelectValue>
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={ALL}>All {label.toLowerCase()}s</SelectItem>
          {options.map(([key, name]) => (
            <SelectItem key={key} value={key}>
              {name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
}

export function BillingLedgerTable({ className }: { className?: string }) {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(PAGE_SIZE);
  const [ordering, setOrdering] = useState<string | undefined>("-timestamp");
  const [filters, setFilters] = useState<LedgerFilters>({});
  const query = useBillingLedgerQuery(page, pageSize, ordering, filters);
  const { enabled: commercial } = useCommercialBilling();
  const projects = useProjectsList();
  const experiments = useExperimentsQuery(filters.project);

  const projectOptions = useMemo(
    () => (projects.data?.projects ?? []).map((project) => [project.id, project.name] as const),
    [projects.data]
  );
  const experimentOptions = useMemo(
    () =>
      (experiments.data?.pages.flat() ?? []).map(
        (experiment) => [experiment.id, experiment.name] as const
      ),
    [experiments.data]
  );
  const filter = (next: LedgerFilters) => {
    setFilters(next);
    setPage(1);
  };

  const emptyState = useMemo(
    () => (
      <EmptyState
        description={
          commercial
            ? "Credits added and spent show here once your projects use them."
            : "Usage shows here once your projects use compute."
        }
        icon={Icon.credits}
        size="section"
        title={commercial ? "No billing activity" : "No usage"}
      />
    ),
    [commercial]
  );

  // The table brings its own frame — no card wrapper, or it is a border around a border.
  return (
    <section aria-labelledby="usage-history-heading" className={cn("space-y-4", className)}>
      <div>
        <h3 className={TITLE.card} id="usage-history-heading">
          Usage history
        </h3>
        <p className={cn(PROSE, "mt-1 text-sm text-muted-foreground")}>
          Each charge is a provider's bill for your projects' work, at cost. 100 credits = $1.
        </p>
      </div>
      <div className="flex flex-wrap gap-3">
        <FilterSelect
          label="Project"
          onChange={(project) => filter({ ...filters, experiment: undefined, project })}
          options={projectOptions}
          value={filters.project}
        />
        {filters.project ? (
          <FilterSelect
            label="Experiment"
            onChange={(experiment) => filter({ ...filters, experiment })}
            options={experimentOptions}
            value={filters.experiment}
          />
        ) : null}
        <FilterSelect
          label="Service"
          onChange={(service) => filter({ ...filters, service })}
          options={SERVICES}
          value={filters.service}
        />
      </div>
      <DataTable
        columns={columns}
        data={query.data}
        emptyState={emptyState}
        error={query.error}
        getRowId={(row) => row.id}
        isLoading={query.isLoading}
        onOrderingChange={(next) => {
          setOrdering(next);
          setPage(1);
        }}
        onPageChange={setPage}
        onPageSizeChange={(s) => {
          setPage(1);
          setPageSize(s);
        }}
        onRetry={() => query.refetch()}
        ordering={ordering}
        page={page}
        pageSize={pageSize}
        storageKey="billing:ledger-cols"
      />
    </section>
  );
}
