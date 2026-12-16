import type { ReactNode } from "react";

import type { MetricSeries } from "@/components/finetuning/loss-chart";
import {
  type MetricKind,
  MetricSummary,
  MetricSummaryValues,
} from "@/components/finetuning/metric-summary";
import { Card } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/utils";

export function MonitorChartCard({
  title,
  subtitle,
  description,
  children,
  emptyHint,
  isLoading,
  className,
  headerValue,
  summary,
  values,
}: {
  title: string;
  subtitle?: string;
  description?: string;
  children: ReactNode;
  emptyHint: string;
  help: string;
  isLoading?: boolean;
  className?: string;
  headerValue?: ReactNode;
  summary?: { series: MetricSeries[]; kind: MetricKind; terminal?: boolean };
  values?: { label: string; value: ReactNode }[];
}) {
  const hasContent = children != null && children !== false && children !== true;
  return (
    <Card
      className={cn(
        "flex min-w-0 flex-col has-[[data-slot=quality-trend]]:grid has-[[data-slot=quality-trend]]:grid-cols-[minmax(0,1fr)_auto] has-[[data-slot=quality-trend]]:items-center",
        className
      )}
    >
      <div
        className={cn(
          "flex min-h-11 min-w-0 flex-wrap items-center gap-x-2 gap-y-1 px-4 py-3",
          headerValue && "flex-wrap"
        )}
      >
        <h3 className="shrink-0 text-sm leading-none">{title}</h3>
        {subtitle && (
          <span className="truncate text-xs leading-none text-muted-foreground">{subtitle}</span>
        )}
        {headerValue && <div className="ml-auto min-w-0">{headerValue}</div>}
      </div>
      {description && <p className="px-3 pt-3 text-xs text-muted-foreground">{description}</p>}
      {isLoading ? (
        <Skeleton className="h-52 rounded-none" />
      ) : hasContent ? (
        children
      ) : (
        <div className="flex h-52 items-center justify-center px-3 text-center text-sm text-muted-foreground">
          {emptyHint}
        </div>
      )}
      {summary && !isLoading && <MetricSummary {...summary} />}
      {values && !isLoading && <MetricSummaryValues values={values} />}
    </Card>
  );
}
