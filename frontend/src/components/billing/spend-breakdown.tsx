import { useMemo, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { motion, useReducedMotion } from "motion/react";

import api from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { LoadingState } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import { BillingAmount, formatBillingAmount, isGpuService } from "./billing-amount";

export function useBillingUsage(days: 7 | 30 | 90 = 30) {
  return useQuery({
    queryFn: () => api.billing.billingUsageRetrieve({ days }),
    queryKey: ["billing-usage", days],
    refetchInterval: 30000,
  });
}
const colors = [
  "var(--cat-1)",
  "var(--cat-2)",
  "var(--cat-3)",
  "var(--cat-4)",
  "var(--cat-5)",
  "var(--cat-6)",
];
const serviceColor = (service: string) => {
  const services = [
    "research",
    "finetuning-job",
    "inference",
    "scoring",
    "evaluation",
    "data-workshop",
    "assistant",
    "workspace",
    "inference-ft-model",
    "dedicated-inference",
  ];
  const position = services.indexOf(service);
  return colors[(position < 0 ? 5 : position) % colors.length];
};
const formatShare = (value: number, total: number) => {
  const percent = total > 0 ? (value / total) * 100 : 0;
  return percent > 0 && percent < 1 ? "<1%" : `${Math.round(percent)}%`;
};
const dayLabel = (day: string) =>
  new Date(`${day}T12:00:00Z`).toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
    timeZone: "UTC",
  });

export function SpendBreakdown() {
  const [days, setDays] = useState<7 | 30 | 90>(30);
  const [selected, setSelected] = useState<string | null>(null);
  const [hovered, setHovered] = useState<string | null>(null);
  const [active, setActive] = useState<number | null>(null);
  const query = useBillingUsage(days);
  const reduce = useReducedMotion();
  const { groups, buckets, total } = useMemo(() => {
    const records = query.data?.records ?? [];
    const groups = [...new Set(records.map((r) => r.service))]
      .map((service) => ({
        id: service,
        label: records.find((r) => r.service === service)?.label ?? service,
        total: records
          .filter((r) => r.service === service)
          .reduce((sum, r) => sum + Number(r.spentUsd), 0),
      }))
      .sort((a, b) => b.total - a.total);
    const start = query.data?.fromDate;
    const buckets = Array.from({ length: query.data?.days ?? 0 }, (_, index) => {
      const date = new Date(start ?? 0);
      date.setUTCDate(date.getUTCDate() + index);
      const day = date.toISOString().slice(0, 10);
      const values = Object.fromEntries(
        groups.map((group) => [
          group.id,
          records
            .filter(
              (r) => r.service === group.id && new Date(r.day).toISOString().slice(0, 10) === day
            )
            .reduce((sum, r) => sum + Number(r.spentUsd), 0),
        ])
      );
      return { day, total: Object.values(values).reduce((a, b) => a + b, 0), values };
    });
    return { buckets, groups, total: groups.reduce((sum, g) => sum + g.total, 0) };
  }, [query.data]);
  const focus = groups.find((g) => g.id === selected);
  const lit = focus?.id ?? hovered;
  const column = active === null ? undefined : buckets[active];
  const amount = (id: string, value: number) => (column ? (column.values[id] ?? 0) : value);
  const figure = focus ? amount(focus.id, focus.total) : (column?.total ?? total);
  const gpuSpend = groups
    .filter((group) => isGpuService(group.id))
    .reduce((sum, group) => sum + amount(group.id, group.total), 0);
  const otherSpend = groups
    .filter((group) => !isGpuService(group.id))
    .reduce((sum, group) => sum + amount(group.id, group.total), 0);
  const peak = Math.max(0, ...buckets.map((b) => (focus ? b.values[focus.id] : b.total))) || 1;
  return (
    <Card aria-label="Spend by service" className="min-w-0 p-5">
      <header className="mb-5 flex items-center justify-between gap-3">
        <h2 className="text-base">Spend by service</h2>
        <div aria-label="Spend period" className="flex gap-1 rounded-md bg-muted p-1" role="group">
          {([7, 30, 90] as const).map((value) => (
            <Button
              aria-pressed={days === value}
              className={cn("px-2 text-xs", days === value && "bg-card")}
              key={value}
              onClick={() => {
                setDays(value);
                setActive(null);
                setSelected(null);
                setHovered(null);
              }}
              size="xs"
              variant="secondary"
            >
              {value}d
            </Button>
          ))}
        </div>
      </header>
      {query.isLoading ? (
        <LoadingState label="Loading usage" />
      ) : query.error ? (
        <Alert variant="destructive">
          Could not load usage.{" "}
          <Button onClick={() => void query.refetch()} variant="secondary">
            Retry
          </Button>
        </Alert>
      ) : (
        <>
          <div className="mb-5 flex flex-wrap items-baseline gap-3">
            {focus ? (
              <span className="text-3xl tabular-nums">
                <BillingAmount service={focus.id} usd={figure} />
              </span>
            ) : (
              <>
                {groups.some((group) => isGpuService(group.id)) && (
                  <span className="flex items-baseline gap-2">
                    <span className="text-3xl tabular-nums">
                      <BillingAmount service="finetuning-job" usd={gpuSpend} />
                    </span>
                    <span className="text-sm text-muted-foreground">GPU</span>
                  </span>
                )}
                {(groups.some((group) => !isGpuService(group.id)) || !groups.length) && (
                  <span className="flex items-baseline gap-2">
                    <span className="text-3xl tabular-nums">
                      <BillingAmount service="" usd={otherSpend} />
                    </span>
                    <span className="text-sm text-muted-foreground">Other services</span>
                  </span>
                )}
              </>
            )}
            <span className="text-sm text-muted-foreground">
              {focus?.label ?? "All services"} ·{" "}
              {column ? dayLabel(column.day) : `Last ${days} days`}
            </span>
          </div>
          <div
            className="flex h-48 items-end gap-1 border-b border-border/70"
            onPointerLeave={() => setActive(null)}
          >
            {buckets.map((bucket, index) => (
              <button
                aria-label={`${dayLabel(bucket.day)}: ${groups
                  .filter((group) => !focus || group.id === focus.id)
                  .map(
                    (group) =>
                      `${group.label} ${formatBillingAmount(group.id, bucket.values[group.id] ?? 0)}`
                  )
                  .join(", ")}`}
                className={cn(
                  "flex h-full min-w-0 flex-1 flex-col justify-end rounded-t-sm outline-none focus-visible:ring-1 focus-visible:ring-ring",
                  active === index && "bg-wash-raised"
                )}
                key={bucket.day}
                onBlur={() => setActive(null)}
                onFocus={() => setActive(index)}
                onKeyDown={(event) => {
                  if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
                    event.preventDefault();
                    const next =
                      event.key === "ArrowRight"
                        ? event.currentTarget.nextElementSibling
                        : event.currentTarget.previousElementSibling;
                    if (next instanceof HTMLElement) next.focus();
                  }
                }}
                onPointerEnter={() => setActive(index)}
                type="button"
              >
                {groups.map((group) => (
                  <motion.span
                    animate={{
                      height: `${((focus && focus.id !== group.id ? 0 : bucket.values[group.id]) / peak) * 100}%`,
                      opacity: lit && lit !== group.id ? 0.2 : 1,
                    }}
                    className="block w-full"
                    initial={false}
                    key={group.id}
                    style={{ backgroundColor: serviceColor(group.id) }}
                    transition={{ duration: reduce ? 0 : 0.25 }}
                  />
                ))}
              </button>
            ))}
          </div>
          <div className="mt-2 flex justify-between text-xs text-muted-foreground">
            <span>{buckets[0] && dayLabel(buckets[0].day)}</span>
            <span>UTC</span>
            <span>{buckets.at(-1) && dayLabel(buckets.at(-1)!.day)}</span>
          </div>
          {total === 0 && (
            <p className="py-4 text-sm text-muted-foreground">No recorded spend in this period.</p>
          )}
          <ul className="mt-4 max-h-64 space-y-1 overflow-y-auto">
            {groups.map((group) => (
              <li key={group.id}>
                <button
                  aria-pressed={selected === group.id}
                  className={cn(
                    "flex w-full items-center gap-3 rounded-md px-2 py-2 text-sm transition-colors hover:bg-wash-raised",
                    selected === group.id && "bg-muted"
                  )}
                  onBlur={() => setHovered(null)}
                  onClick={() => setSelected(selected === group.id ? null : group.id)}
                  onFocus={() => setHovered(group.id)}
                  onPointerEnter={() => setHovered(group.id)}
                  onPointerLeave={() => setHovered(null)}
                  type="button"
                >
                  <span
                    className="size-2 shrink-0 rounded-sm"
                    style={{ backgroundColor: serviceColor(group.id) }}
                  />
                  <span className="flex-1 text-left">{group.label}</span>
                  <span className="w-12 text-right text-muted-foreground">
                    {formatShare(amount(group.id, group.total), column?.total ?? total)}
                  </span>
                  <span className="w-24 text-right tabular-nums">
                    <BillingAmount service={group.id} usd={amount(group.id, group.total)} />
                  </span>
                </button>
              </li>
            ))}
          </ul>
        </>
      )}
    </Card>
  );
}
