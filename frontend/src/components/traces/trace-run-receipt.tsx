import { useState } from "react";

import { ModelProviderChip } from "@/components/model-provider-chip";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { count, formatCost, formatNumber } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import type { TraceReceiptCall } from "@/openapi";
import { useTraceData } from "./contexts/TraceDataContext";
import { InspectorSection } from "./inspector-section";

type TokenField =
  | "inputTokens"
  | "outputTokens"
  | "cacheReadTokens"
  | "cacheWriteTokens"
  | "reasoningTokens";

const TOKEN_ROWS: { field: TokenField; label: string; tone: string; always?: boolean }[] = [
  { always: true, field: "inputTokens", label: "Input", tone: "bg-cat-1" },
  { always: true, field: "outputTokens", label: "Output", tone: "bg-cat-2" },
  { field: "cacheReadTokens", label: "Cache read", tone: "bg-cat-3" },
  { field: "cacheWriteTokens", label: "Cache write", tone: "bg-cat-4" },
  { field: "reasoningTokens", label: "Reasoning", tone: "bg-cat-5" },
];

/** Sum of the reported values, or null when no call reported one. */
function total(
  calls: TraceReceiptCall[],
  pick: (call: TraceReceiptCall) => number | null | undefined
) {
  const values = calls.map(pick).filter((v): v is number => v != null);
  return { reported: values.length, sum: values.length ? values.reduce((a, b) => a + b, 0) : null };
}

const cost = (value: number | null) =>
  value == null ? null : value === 0 ? "$0.00" : formatCost(value);

function TokenBreakdown({ calls }: { calls: TraceReceiptCall[] }) {
  const input = total(calls, (c) => c.inputTokens).sum;
  const output = total(calls, (c) => c.outputTokens).sum;
  const split = input != null && output != null && input + output > 0;
  return (
    <div className="space-y-2">
      {split && (
        <div aria-hidden className="flex h-1.5 overflow-hidden rounded-full">
          <span className="bg-cat-1" style={{ width: `${(100 * input) / (input + output)}%` }} />
          <span className="flex-1 bg-cat-2" />
        </div>
      )}
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-xs">
        {TOKEN_ROWS.map(({ always, field, label, tone }) => {
          const { reported, sum } = total(calls, (c) => c[field]);
          if (!always && sum == null) return null;
          return (
            <div className="contents" key={field}>
              <dt className="flex items-center gap-2 text-muted-foreground">
                <span className={cn("size-2 rounded-xs", tone)} />
                {label}
              </dt>
              <dd
                className="text-right tabular-nums"
                title={`Reported by ${reported} of ${calls.length} calls`}
              >
                {sum == null ? (
                  <span className="text-muted-foreground">Not reported</span>
                ) : (
                  <>
                    {formatNumber(sum)}
                    {reported < calls.length && (
                      <span className="ml-1 text-muted-foreground">partial</span>
                    )}
                  </>
                )}
              </dd>
            </div>
          );
        })}
      </dl>
    </div>
  );
}

function UsageRow({
  calls,
  label,
  max,
  sub,
}: {
  calls: TraceReceiptCall[];
  label: React.ReactNode;
  max: number;
  sub: string;
}) {
  const [open, setOpen] = useState(false);
  const tokens = total(calls, (c) => c.totalTokens).sum;
  const spent = total(calls, (c) => c.totalCost).sum;
  const name = typeof label === "string" ? label : sub;
  return (
    <li>
      <button
        aria-label={`${open ? "Collapse" : "Expand"} ${name} usage`}
        className="flex w-full items-center gap-2 rounded-sm px-1 py-1.5 text-left text-xs hover:bg-wash-raised"
        onClick={() => setOpen(!open)}
        type="button"
      >
        <Icon.chevronRight
          aria-hidden
          className={cn("size-3 shrink-0 transition-transform", open && "rotate-90")}
        />
        <span className="min-w-0 flex-1">
          <span className="block truncate">{label}</span>
          <span className="block truncate text-muted-foreground">{sub}</span>
        </span>
        <span className="flex items-center gap-2 tabular-nums">
          {tokens == null ? "—" : formatNumber(tokens)}
          <span className="h-1 w-14 overflow-hidden rounded-full bg-muted">
            <span
              className="block h-full bg-cat-1"
              style={{ width: `${max && tokens ? (100 * tokens) / max : 0}%` }}
            />
          </span>
        </span>
        <span className="w-16 text-right tabular-nums">{cost(spent) ?? "—"}</span>
      </button>
      {open && (
        <div className="py-2 pl-6 motion-safe:animate-in motion-safe:fade-in-0">
          <TokenBreakdown calls={calls} />
        </div>
      )}
    </li>
  );
}

function Receipt() {
  const { receipt = [], traceId, usage } = useTraceData();
  const [grouping, setGrouping] = useState("model");
  const [copied, setCopied] = useState<string | null>(null);
  const models = new Map<string | null, TraceReceiptCall[]>();
  for (const call of receipt) models.set(call.model, [...(models.get(call.model) ?? []), call]);
  const modelCount = [...models.keys()].filter(Boolean).length;
  const priced = receipt.filter((c) => c.totalCost != null).length;
  const groups =
    grouping === "model"
      ? [...models].map(([model, calls]) => ({
          calls,
          key: model ?? "",
          label: model ? <ModelProviderChip compact model={model} /> : "Model not reported",
          sub: count(calls.length, "call"),
        }))
      : receipt.map((call, i) => ({
          calls: [call],
          key: call.spanId,
          label: `${i + 1}. ${call.name}`,
          sub: call.model ?? "Model not reported",
        }));
  const max = Math.max(0, ...groups.map((g) => total(g.calls, (c) => c.totalTokens).sum ?? 0));

  if (!receipt.length && usage?.totalTokens == null && usage?.totalCost == null)
    return <p className="text-xs text-muted-foreground">No token usage or cost reported.</p>;

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(
        JSON.stringify({ calls: receipt, traceId, usage }, null, 2)
      );
      setCopied("Copied");
    } catch {
      setCopied("Copy failed");
    }
    setTimeout(() => setCopied(null), 1600);
  };

  return (
    <Card className="gap-4 bg-wash-subtle p-3">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 text-xs">
        {usage?.totalCost == null ? (
          <span className="text-muted-foreground">Cost not reported</span>
        ) : (
          <strong aria-label="Recorded trace cost" className="text-lg font-medium tabular-nums">
            {cost(usage.totalCost)}
          </strong>
        )}
        <span className="text-muted-foreground">
          {usage?.totalTokens == null
            ? "Tokens not reported"
            : `${formatNumber(usage.totalTokens)} tokens`}
        </span>
        <span className="ml-auto text-muted-foreground">
          {count(receipt.length, "call")} ·{" "}
          {modelCount ? count(modelCount, "model") : "Model not reported"}
        </span>
      </div>
      {receipt.length ? (
        <>
          <TokenBreakdown calls={receipt} />
          <Tabs onValueChange={setGrouping} value={grouping}>
            <TabsList aria-label="Receipt grouping">
              <TabsTrigger value="model">By model</TabsTrigger>
              <TabsTrigger value="call">By call</TabsTrigger>
            </TabsList>
          </Tabs>
          <div>
            <div className="flex justify-end gap-2 px-1 pb-1 text-xs text-muted-foreground">
              <span>Tokens</span>
              <span className="w-16 text-right">Cost</span>
            </div>
            <ul aria-label={grouping === "model" ? "Usage by model" : "Usage by call"}>
              {groups.map((group) => (
                <UsageRow
                  calls={group.calls}
                  key={group.key}
                  label={group.label}
                  max={max}
                  sub={group.sub}
                />
              ))}
            </ul>
          </div>
        </>
      ) : (
        <p className="text-xs text-muted-foreground">Call breakdown not reported.</p>
      )}
      <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
        <span>
          {priced < receipt.length
            ? `Costs reported for ${priced} of ${receipt.length} calls.`
            : "Recorded costs"}
        </span>
        <Button onClick={copy} size="xs" variant="secondary">
          <Icon.copy />
          {copied ?? "Copy receipt"}
        </Button>
        <output aria-live="polite" className="sr-only">
          {copied}
        </output>
      </div>
    </Card>
  );
}

export function TraceRunReceipt() {
  return (
    <div className="max-h-[55dvh] shrink-0 overflow-y-auto border-t px-3">
      <InspectorSection defaultOpen={false} label="Run receipt">
        <Receipt />
      </InspectorSection>
    </div>
  );
}
