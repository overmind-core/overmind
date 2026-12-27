import { DeployedModelStatusBadge } from "@/components/inference/status-badge";
import { Badge } from "@/components/ui/badge";
import { domainStatus, type StatusTone, TONE_BADGE_VARIANT } from "@/lib/colors";
import { cn } from "@/lib/utils";
import type { InferenceLiveStats } from "@/openapi";

export type LiveState = "live" | "warming" | "dormant" | "unknown";

/** `recentlyActive` outranks the runner counts: for web_server workers HTTP
    traffic bypasses the input queue, so the counts read zero mid-inference. */
function deriveLiveState(live: InferenceLiveStats | undefined): LiveState {
  if (!live) return "unknown";
  if (live.recentlyActive) return "live";
  if (live.warming) return "warming";
  if (!live.available || live.numTotalRunners == null) return "unknown";
  if ((live.numTotalRunners ?? 0) > 0) return "live";
  return "dormant";
}

const LIVE_TONE: Record<LiveState, StatusTone> = {
  dormant: domainStatus("dormant"),
  live: domainStatus("live"),
  unknown: "neutral",
  warming: domainStatus("warming"),
};
const LIVE_LABEL: Record<LiveState, string> = {
  dormant: "Asleep",
  live: "Warm",
  unknown: "Unknown",
  warming: "Warming",
};

export function ServingStatusBadge({
  status,
  live,
  compact = false,
}: {
  status: string;
  live: InferenceLiveStats | undefined;
  compact?: boolean;
}) {
  if (status !== "ready")
    return (
      <DeployedModelStatusBadge
        className={compact ? "h-6 w-auto border-transparent px-2 font-normal" : undefined}
        status={status}
      />
    );
  const state = deriveLiveState(live);
  return (
    <Badge
      className={cn(
        "justify-center whitespace-nowrap font-normal tracking-normal",
        compact && "border-transparent",
        !compact && "w-24"
      )}
      size={compact ? "chip" : "default"}
      title={`Deployment ready. Worker ${LIVE_LABEL[state].toLowerCase()}.`}
      variant={TONE_BADGE_VARIANT[LIVE_TONE[state]]}
    >
      {LIVE_LABEL[state]}
    </Badge>
  );
}

export function EndpointStatus({
  label,
  state,
}: {
  label: string;
  state: "online" | "busy" | "asleep" | "offline" | "error";
}) {
  return (
    <span
      className="inline-flex shrink-0 items-center gap-2 border-l border-border pl-3 text-xs font-normal text-muted-foreground"
      role="status"
    >
      <span
        aria-hidden="true"
        className={cn("size-1.5 shrink-0 rounded-xs", {
          "bg-destructive": state === "error",
          "bg-foreground motion-safe:animate-pulse": state === "busy",
          "bg-success": state === "online",
          "border border-muted-foreground": state === "offline",
          "border border-warning": state === "asleep",
        })}
      />
      {label}
    </span>
  );
}

export function ServingStatusIndicator({
  status,
  live,
}: {
  status: string;
  live: InferenceLiveStats | undefined;
}) {
  const state = deriveLiveState(live);
  return (
    <EndpointStatus
      label={status === "ready" ? LIVE_LABEL[state] : status}
      state={
        status === "failed"
          ? "error"
          : status === "deleted" || status === "archived"
            ? "offline"
            : status !== "ready" || state === "warming"
              ? "busy"
              : state === "live"
                ? "online"
                : state === "dormant"
                  ? "asleep"
                  : "offline"
      }
    />
  );
}
