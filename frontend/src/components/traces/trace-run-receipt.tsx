import { useEffect, useId, useState } from "react";

import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { ModelProviderChip } from "@/components/model-provider-chip";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { count, formatCost, formatNumber } from "@/lib/formatters";
import { cn } from "@/lib/utils";
import type { TraceReceiptCall } from "@/openapi";
import { useTraceData } from "./contexts/TraceDataContext";
import { InspectorSection } from "./inspector-section";

type Metric = Exclude<keyof TraceReceiptCall, "spanId" | "name" | "model">;
const tokenCategories = [
  { color: "bg-cat-1", key: "inputTokens", label: "Input" },
  { color: "bg-cat-2", key: "outputTokens", label: "Output" },
  { color: "bg-cat-3", key: "cacheReadTokens", label: "Cache read" },
  { color: "bg-cat-4", key: "cacheWriteTokens", label: "Cache write" },
  { color: "bg-cat-5", key: "reasoningTokens", label: "Reasoning" },
] as const;

function reportedUsage(calls: TraceReceiptCall[], key: Metric) {
  const values = calls.flatMap((call) => (call[key] == null ? [] : [call[key]]));
  return {
    partial: values.length > 0 && values.length < calls.length,
    reported: values.length,
    value: values.length ? values.reduce((sum, value) => sum + value, 0) : null,
  };
}

function cost(value: number) {
  return value === 0 ? "$0.00" : formatCost(value);
}

function ReceiptValue({ calls, metric }: { calls: TraceReceiptCall[]; metric: Metric }) {
  const { partial, reported, value } = reportedUsage(calls, metric);
  return (
    <span className="tabular-nums" title={`Reported by ${reported} of ${calls.length} calls`}>
      {value == null ? (
        <span className="text-muted-foreground">Not reported</span>
      ) : (
        <>
          {metric === "totalCost" ? cost(value) : formatNumber(value)}
          {partial && <span className="ml-1 text-muted-foreground">partial</span>}
        </>
      )}
    </span>
  );
}

function TokenBreakdown({ calls }: { calls: TraceReceiptCall[] }) {
  const input = reportedUsage(calls, "inputTokens").value;
  const output = reportedUsage(calls, "outputTokens").value;
  const reportedTotal = (input ?? 0) + (output ?? 0);
  return (
    <div className="space-y-2">
      {input != null && output != null && reportedTotal > 0 && (
        <div aria-hidden className="flex h-1.5 overflow-hidden rounded-xs bg-muted">
          <div className="bg-cat-1" style={{ width: `${(input / reportedTotal) * 100}%` }} />
          <div className="bg-cat-2" style={{ width: `${(output / reportedTotal) * 100}%` }} />
        </div>
      )}
      <dl className="space-y-1.5 text-xs">
        {tokenCategories
          .filter(({ key }) =>
            key === "inputTokens" || key === "outputTokens"
              ? true
              : calls.some((call) => call[key] != null)
          )
          .map(({ color, key, label }) => (
            <div className="flex items-baseline justify-between gap-3" key={key}>
              <dt className="flex items-center gap-2 text-muted-foreground">
                <span aria-hidden className={cn("size-1.5 shrink-0 rounded-xs", color)} />
                {label}
              </dt>
              <dd>
                <ReceiptValue calls={calls} metric={key} />
              </dd>
            </div>
          ))}
      </dl>
    </div>
  );
}

function ReceiptRow({
  calls,
  label,
  model,
  maxTokens,
}: {
  calls: TraceReceiptCall[];
  label: string;
  model: string | null;
  maxTokens: number;
}) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const reduceMotion = useReducedMotion();
  const tokens = reportedUsage(calls, "totalTokens").value;
  return (
    <li>
      <button
        aria-controls={id}
        aria-expanded={open}
        aria-label={`${open ? "Collapse" : "Expand"} ${label} usage`}
        className={cn(
          "grid w-full grid-cols-[minmax(0,1fr)_auto_auto] items-center gap-x-4 rounded-sm px-2 py-2 text-left text-xs transition-colors duration-150 hover:bg-wash-raised focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none",
          open && "bg-wash-raised"
        )}
        onClick={() => setOpen(!open)}
        type="button"
      >
        <span className="flex min-w-0 items-center gap-1.5">
          <Icon.chevronRight
            aria-hidden
            className={cn(
              "size-3 shrink-0 transition-transform duration-150 motion-reduce:transition-none",
              open && "rotate-90"
            )}
          />
          <span className="min-w-0">
            {model ? (
              <ModelProviderChip
                className="h-auto border-0 bg-transparent p-0 font-normal"
                model={model}
                showProviderName={false}
              />
            ) : (
              <span className="block truncate" title={label}>
                {label}
              </span>
            )}
            <span className="block text-muted-foreground">
              {model ? count(calls.length, "call") : (calls[0].model ?? "Model not reported")}
            </span>
          </span>
        </span>
        <span className="text-right text-muted-foreground">
          <ReceiptValue calls={calls} metric="totalTokens" />
          {tokens != null && maxTokens > 0 && (
            <span
              aria-hidden
              className="mt-1 ml-auto block h-1 w-14 overflow-hidden rounded-xs bg-muted"
            >
              <span
                className="block h-full rounded-xs bg-cat-1"
                style={{ width: `${(tokens / maxTokens) * 100}%` }}
              />
            </span>
          )}
        </span>
        <span className="min-w-14 text-right">
          <ReceiptValue calls={calls} metric="totalCost" />
        </span>
      </button>
      <AnimatePresence initial={false}>
        {open && (
          <motion.div
            animate={{ height: "auto", opacity: 1 }}
            className="overflow-hidden"
            exit={{ height: 0, opacity: 0 }}
            id={id}
            initial={{ height: 0, opacity: 0 }}
            transition={{ duration: reduceMotion ? 0 : 0.2, ease: [0.4, 0, 0.2, 1] }}
          >
            <div className="px-4 py-3">
              <TokenBreakdown calls={calls} />
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </li>
  );
}

export function TraceRunReceipt() {
  const { usage, receipt = [], traceId } = useTraceData();
  const [groupBy, setGroupBy] = useState("model");
  const [copyState, setCopyState] = useState("");
  const reduceMotion = useReducedMotion();
  const totalCost = usage?.totalCost;
  const totalTokens = usage?.totalTokens;
  const hasUsage = totalCost != null || totalTokens != null || usage?.cacheReadTokens != null;
  const models = new Map<string | null, TraceReceiptCall[]>();
  for (const call of receipt) {
    const calls = models.get(call.model) ?? [];
    calls.push(call);
    models.set(call.model, calls);
  }
  const modelCount = [...models.keys()].filter(Boolean).length;
  const groups =
    groupBy === "model"
      ? Array.from(models, ([model, calls]) => ({
          calls,
          key: model ?? "unknown",
          label: model ?? "Model not reported",
          model,
        }))
      : receipt.map((call, index) => ({
          calls: [call],
          key: call.spanId,
          label: `${index + 1}. ${call.name}`,
          model: null,
        }));
  const maxTokens = Math.max(
    0,
    ...groups.map(({ calls }) => reportedUsage(calls, "totalTokens").value ?? 0)
  );
  const priced = receipt.filter((call) => call.totalCost != null).length;

  useEffect(() => {
    if (!copyState) return;
    const timer = setTimeout(() => setCopyState(""), 1600);
    return () => clearTimeout(timer);
  }, [copyState]);

  return (
    <div className="max-h-[55dvh] shrink-0 overflow-y-auto border-t border-border/70 bg-background px-3">
      <InspectorSection defaultOpen={false} label="Run receipt">
        {hasUsage || receipt.length > 0 ? (
          <Card className="space-y-4 bg-wash-subtle p-3">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <div className="flex flex-wrap items-baseline gap-2 tabular-nums">
                {totalCost != null ? (
                  <strong aria-label="Recorded trace cost" className="text-lg font-semibold">
                    {cost(totalCost)}
                  </strong>
                ) : (
                  <span className="text-xs text-muted-foreground">Cost not reported</span>
                )}
                <span className="text-xs text-muted-foreground">
                  {totalTokens != null
                    ? `${formatNumber(totalTokens)} tokens`
                    : "Tokens not reported"}
                </span>
              </div>
              {receipt.length > 0 && (
                <span className="text-xs text-muted-foreground">
                  {count(receipt.length, "call")} ·{" "}
                  {modelCount > 0 ? count(modelCount, "model") : "Model not reported"}
                </span>
              )}
            </div>
            {receipt.length > 0 ? (
              <>
                <TokenBreakdown calls={receipt} />
                <Tabs onValueChange={setGroupBy} value={groupBy}>
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs font-medium">Where it went</span>
                    <TabsList aria-label="Receipt grouping" className="h-7 p-0.5">
                      <TabsTrigger className="px-2 py-0.5 text-xs" value="model">
                        By model
                      </TabsTrigger>
                      <TabsTrigger className="px-2 py-0.5 text-xs" value="call">
                        By call
                      </TabsTrigger>
                    </TabsList>
                  </div>
                  <TabsContent value={groupBy}>
                    <motion.div
                      animate={{ opacity: 1, y: 0 }}
                      initial={{ opacity: 0, y: reduceMotion ? 0 : 3 }}
                      key={groupBy}
                      transition={{ duration: reduceMotion ? 0 : 0.15 }}
                    >
                      <div
                        aria-hidden
                        className="flex justify-end gap-4 px-2 pb-1 text-xs text-muted-foreground"
                      >
                        <span>Tokens</span>
                        <span className="min-w-14 text-right">Cost</span>
                      </div>
                      <ul aria-label={groupBy === "model" ? "Usage by model" : "Usage by call"}>
                        {groups.map((group) => (
                          <ReceiptRow {...group} key={group.key} maxTokens={maxTokens} />
                        ))}
                      </ul>
                    </motion.div>
                  </TabsContent>
                </Tabs>
              </>
            ) : (
              <p className="text-xs text-muted-foreground">Call breakdown not reported.</p>
            )}
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-xs text-muted-foreground">
                {priced < receipt.length
                  ? `Costs reported for ${priced} of ${receipt.length} calls.`
                  : "Recorded costs"}
              </span>
              <Button
                aria-label="Copy receipt"
                onClick={async () => {
                  try {
                    await navigator.clipboard.writeText(
                      JSON.stringify({ calls: receipt, traceId, usage }, null, 2)
                    );
                    setCopyState("Copied");
                  } catch {
                    setCopyState("Copy failed");
                  }
                }}
                size="xs"
                variant="secondary"
              >
                <Icon.copy />
                {copyState || "Copy receipt"}
              </Button>
              <output aria-live="polite" className="sr-only">
                {copyState}
              </output>
            </div>
          </Card>
        ) : (
          <p className="py-2 text-xs text-muted-foreground">No token usage or cost reported.</p>
        )}
      </InspectorSection>
    </div>
  );
}
