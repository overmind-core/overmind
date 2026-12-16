// Adapted from AI SDK Agents trigger-list; see NOTICE.md.

import { useEffect, useId, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import type { AgentSubscription, SubscriptionCreateSourceEnum } from "@/openapi";

const MINUTE_MS = 60_000;
const HOUR_MS = 3_600_000;
const DAY_MS = 86_400_000;

function formatUntil(time: Date | null | undefined, now: number): string {
  if (!time) return "";
  const at = time.getTime();
  if (Number.isNaN(at)) return "";
  const wait = at - now;
  if (wait <= 0) return "due";
  if (wait < MINUTE_MS) return "in under 1m";
  if (wait < HOUR_MS) return `in ${Math.ceil(wait / MINUTE_MS)}m`;
  if (wait < DAY_MS) return `in ${Math.round(wait / HOUR_MS)}h`;
  const days = Math.round(wait / DAY_MS);
  return days < 7
    ? `in ${days}d`
    : time.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}

function formatInterval(seconds: number | null | undefined): string {
  if (!seconds || seconds <= 0) return "Scheduled";
  if (seconds < 3600) {
    const mins = Math.round(seconds / 60);
    return `Every ${mins}m`;
  }
  if (seconds < 86400) {
    const hours = Math.round(seconds / 3600);
    return `Every ${hours}h`;
  }
  const days = Math.round(seconds / 86400);
  return `Every ${days}d`;
}

function sourceDetail(trigger: AgentSubscription): string {
  if (trigger.source === "schedule") return formatInterval(trigger.everySeconds);
  if (trigger.source === "webhook") return `/api/agent-subscriptions/${trigger.id}/events/`;
  const filters = trigger.filters && typeof trigger.filters === "object" ? trigger.filters : null;
  const entries = filters ? Object.entries(filters).filter(([, v]) => v != null && v !== "") : [];
  if (entries.length > 0) {
    return entries.map(([k, v]) => `${k}: ${String(v)}`).join(" · ");
  }
  return "On project signal";
}

function TriggerKindWell({ source }: { source: string }) {
  if (source === "schedule") {
    return (
      <span className="inline-flex size-7 shrink-0 items-center justify-center rounded-sm bg-cat-4/10 text-cat-4">
        <Icon.history aria-hidden className="size-3.5" />
      </span>
    );
  }
  if (source === "webhook") {
    return (
      <span className="inline-flex size-7 shrink-0 items-center justify-center rounded-sm bg-cat-1/10 text-cat-1">
        <Icon.integrations aria-hidden className="size-3.5" />
      </span>
    );
  }
  return (
    <span className="inline-flex size-7 shrink-0 items-center justify-center rounded-sm bg-cat-2/10 text-cat-2">
      <Icon.zap aria-hidden className="size-3.5" />
    </span>
  );
}

export interface TriggerListProps {
  triggers: AgentSubscription[];
  agentEnabled: boolean;
  onToggle: (trigger: AgentSubscription, enabled: boolean) => Promise<void>;
  onCreate: (input: {
    source: SubscriptionCreateSourceEnum;
    objective: string;
    everySeconds?: number;
  }) => Promise<void>;
  onTakeOwnership?: (trigger: AgentSubscription) => Promise<void>;
  onRunManual?: (text: string) => Promise<void>;
  manualRunning?: boolean;
  className?: string;
}

export function TriggerList({
  triggers,
  agentEnabled,
  onToggle,
  onCreate,
  onTakeOwnership,
  onRunManual,
  manualRunning = false,
  className,
}: TriggerListProps) {
  const [now, setNow] = useState(Date.now);
  const [addingSource, setAddingSource] = useState<SubscriptionCreateSourceEnum | null>(null);
  const [goal, setGoal] = useState("");
  const [minutes, setMinutes] = useState("60");
  const [saving, setSaving] = useState(false);
  const [togglingId, setTogglingId] = useState<string | null>(null);
  const [takingId, setTakingId] = useState<string | null>(null);
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [manualOpen, setManualOpen] = useState(false);
  const [manualText, setManualText] = useState("");
  const [createError, setCreateError] = useState<string | null>(null);
  const goalId = useId();
  const minutesId = useId();
  const manualId = useId();

  const hasSchedules = triggers.some((t) => t.source === "schedule" && t.enabled && t.nextAt);
  useEffect(() => {
    if (!hasSchedules) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) setNow(Date.now());
    }, 30_000);
    return () => window.clearInterval(timer);
  }, [hasSchedules]);

  const activeCount = triggers.filter((t) => t.enabled).length;
  const unowned = triggers.find((t) => !t.owner);
  const failedRow = Object.entries(rowErrors)[0];

  const handleToggle = async (trigger: AgentSubscription, checked: boolean) => {
    setTogglingId(trigger.id);
    setRowErrors((prev) => {
      const next = { ...prev };
      delete next[trigger.id];
      return next;
    });
    try {
      await onToggle(trigger, checked);
    } catch (err) {
      setRowErrors((prev) => ({
        ...prev,
        [trigger.id]: err instanceof Error ? err.message : "Could not update trigger.",
      }));
    } finally {
      setTogglingId(null);
    }
  };

  const handleCreate = async () => {
    if (!addingSource || !goal.trim() || saving) return;
    setSaving(true);
    setCreateError(null);
    try {
      await onCreate({
        ...(addingSource === "schedule"
          ? { everySeconds: Math.max(60, Number(minutes) * 60) }
          : {}),
        objective: goal.trim(),
        source: addingSource,
      });
      setGoal("");
      setAddingSource(null);
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : "Could not create trigger.");
    } finally {
      setSaving(false);
    }
  };

  const handleTakeOwnership = async (trigger: AgentSubscription) => {
    if (!onTakeOwnership) return;
    setTakingId(trigger.id);
    try {
      await onTakeOwnership(trigger);
      setRowErrors((prev) => {
        const next = { ...prev };
        delete next[trigger.id];
        return next;
      });
    } catch (err) {
      setRowErrors((prev) => ({
        ...prev,
        [trigger.id]: err instanceof Error ? err.message : "Could not take ownership.",
      }));
    } finally {
      setTakingId(null);
    }
  };

  const handleManualSubmit = async () => {
    if (!onRunManual || !manualText.trim() || manualRunning) return;
    await onRunManual(manualText.trim());
    setManualText("");
    setManualOpen(false);
  };

  return (
    <section
      aria-label="Triggers"
      className={cn(
        "min-w-0 overflow-hidden rounded-md border border-border/70 bg-wash-subtle text-card-foreground",
        className
      )}
      data-slot="trigger-list"
    >
      <div className="space-y-1 border-b border-border/60 px-3.5 py-3">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-xs text-foreground">
            <Icon.zap aria-hidden className="size-3.5 text-muted-foreground" />
            <span>Triggers</span>
          </div>
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button size="xs" type="button" variant="secondary">
                <Icon.add aria-hidden />
                Add trigger
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem onSelect={() => setAddingSource("schedule")}>
                <Icon.history aria-hidden className="size-3.5" />
                Schedule
              </DropdownMenuItem>
              <DropdownMenuItem onSelect={() => setAddingSource("signal")}>
                <Icon.zap aria-hidden className="size-3.5" />
                Project signal
              </DropdownMenuItem>
              <DropdownMenuItem onSelect={() => setAddingSource("webhook")}>
                <Icon.integrations aria-hidden className="size-3.5" />
                Webhook
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
        <p className="text-xs leading-4 text-muted-foreground">
          {!agentEnabled ? (
            <span className="text-warning">Agent is paused — triggers will not start runs.</span>
          ) : (
            <>
              <span>{activeCount} on.</span>
              {unowned && (
                <span className="text-warning"> {unowned.name} needs an active owner to fire.</span>
              )}
              {!unowned && failedRow && <span className="text-destructive"> {failedRow[1]}</span>}
            </>
          )}
        </p>
      </div>

      {addingSource && (
        <form
          className="space-y-3 border-b border-border/60 bg-wash-subtle px-3.5 py-3"
          onSubmit={(event) => {
            event.preventDefault();
            void handleCreate();
          }}
        >
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs text-foreground">
              New{" "}
              {addingSource === "schedule"
                ? "schedule"
                : addingSource === "webhook"
                  ? "webhook"
                  : "signal"}{" "}
              trigger
            </span>
            <Button
              aria-label="Close new trigger form"
              onClick={() => {
                setAddingSource(null);
                setCreateError(null);
              }}
              size="icon-xs"
              type="button"
              variant="ghost"
            >
              <Icon.close />
            </Button>
          </div>
          {addingSource === "schedule" && (
            <div className="space-y-1.5">
              <Label className="text-xs" htmlFor={minutesId}>
                Interval in minutes
              </Label>
              <Input
                id={minutesId}
                min={1}
                onChange={(event) => setMinutes(event.target.value)}
                size="sm"
                type="number"
                value={minutes}
              />
            </div>
          )}
          <div className="space-y-1.5">
            <Label className="text-xs" htmlFor={goalId}>
              Task when triggered
            </Label>
            <Textarea
              className="min-h-16 text-xs md:text-xs"
              id={goalId}
              onChange={(event) => setGoal(event.target.value)}
              placeholder="Describe the objective this agent should run…"
              value={goal}
            />
          </div>
          {createError && (
            <p className="text-xs text-destructive" role="alert">
              {createError}
            </p>
          )}
          <div className="flex justify-end gap-2">
            <Button
              onClick={() => {
                setAddingSource(null);
                setCreateError(null);
              }}
              size="xs"
              type="button"
              variant="secondary"
            >
              Cancel
            </Button>
            <Button disabled={!goal.trim() || saving} size="xs" type="submit">
              {saving ? <Spinner size="sm" /> : <Icon.add aria-hidden />}
              Create trigger
            </Button>
          </div>
        </form>
      )}

      <ul className="m-0 divide-y divide-border/60 p-0 list-none">
        {triggers.length === 0 && !addingSource && (
          <li className="px-3.5 py-3 text-xs text-muted-foreground">
            No automatic triggers yet. Add a schedule, signal, or webhook above.
          </li>
        )}
        {triggers.map((trigger) => {
          const detail = sourceDetail(trigger);
          const fact =
            trigger.enabled && agentEnabled
              ? trigger.source === "schedule"
                ? formatUntil(trigger.nextAt, now)
                : "Listening"
              : "Off";
          const isOpen = expandedId === trigger.id;
          const rowError = rowErrors[trigger.id];
          const needsOwner = !trigger.owner;
          return (
            <li className="px-3.5 py-2.5" data-slot="trigger-row" key={trigger.id}>
              <div className="flex min-w-0 items-center gap-2.5">
                <TriggerKindWell source={trigger.source} />
                <button
                  aria-expanded={isOpen}
                  className="flex min-w-0 flex-1 cursor-pointer items-baseline gap-2 rounded-xs text-left focus-visible:ring-2 focus-visible:ring-ring/60 focus-visible:outline-none"
                  onClick={() => setExpandedId(isOpen ? null : trigger.id)}
                  type="button"
                >
                  <span
                    className={cn(
                      "truncate text-xs",
                      trigger.enabled && agentEnabled ? "text-foreground" : "text-muted-foreground"
                    )}
                  >
                    {trigger.name}
                  </span>
                  <span className="min-w-0 flex-1 truncate text-xs text-muted-foreground">
                    {detail}
                  </span>
                </button>
                {fact && <span className="shrink-0 text-xs text-muted-foreground">{fact}</span>}
                <Switch
                  aria-label={`Toggle ${trigger.name}`}
                  checked={trigger.enabled}
                  disabled={togglingId === trigger.id}
                  onCheckedChange={(checked) => void handleToggle(trigger, checked)}
                  size="sm"
                />
              </div>

              {(needsOwner || rowError) && (
                <div className="mt-1.5 flex items-center justify-between gap-2 pl-9.5 text-xs">
                  <span className={needsOwner ? "text-warning" : "text-destructive"}>
                    {rowError ?? "Owner access was lost — take ownership to resume."}
                  </span>
                  {needsOwner && onTakeOwnership ? (
                    <Button
                      disabled={takingId === trigger.id}
                      onClick={() => void handleTakeOwnership(trigger)}
                      size="xs"
                      type="button"
                      variant="secondary"
                    >
                      {takingId === trigger.id ? <Spinner size="sm" /> : null}
                      Take over
                    </Button>
                  ) : rowError ? (
                    <Button
                      onClick={() => void handleToggle(trigger, !trigger.enabled)}
                      size="xs"
                      type="button"
                      variant="secondary"
                    >
                      Retry
                    </Button>
                  ) : null}
                </div>
              )}

              <div
                className={cn(
                  "grid transition-[grid-template-rows,opacity] ease-out motion-reduce:transition-none",
                  isOpen
                    ? "grid-rows-[1fr] opacity-100 duration-200"
                    : "grid-rows-[0fr] opacity-0 duration-150"
                )}
                inert={!isOpen}
              >
                <div className="min-h-0 overflow-hidden">
                  <p className="mt-2 rounded-sm bg-wash-subtle px-2.5 py-2 pl-3 text-xs leading-4 text-muted-foreground">
                    {trigger.objective}
                  </p>
                </div>
              </div>
            </li>
          );
        })}

        {onRunManual && (
          <li className="bg-wash-subtle px-3.5 py-2.5">
            <div className="flex items-center justify-between gap-2.5">
              <div className="flex min-w-0 items-center gap-2.5">
                <span className="inline-flex size-7 shrink-0 items-center justify-center rounded-sm bg-wash-raised text-muted-foreground">
                  <Icon.play aria-hidden className="size-3.5" />
                </span>
                <span className="truncate text-xs text-foreground">Run manually</span>
              </div>
              <Button
                aria-expanded={manualOpen}
                disabled={!agentEnabled}
                onClick={() => setManualOpen((open) => !open)}
                size="xs"
                type="button"
                variant="secondary"
              >
                {manualOpen ? "Close" : "Run"}
              </Button>
            </div>
            <div
              className={cn(
                "grid transition-[grid-template-rows,opacity] ease-out motion-reduce:transition-none",
                manualOpen
                  ? "grid-rows-[1fr] opacity-100 duration-200"
                  : "grid-rows-[0fr] opacity-0 duration-150"
              )}
              inert={!manualOpen}
            >
              <div className="min-h-0 overflow-hidden">
                <form
                  className="mt-2.5 space-y-2 pl-9.5"
                  onSubmit={(event) => {
                    event.preventDefault();
                    void handleManualSubmit();
                  }}
                >
                  <Label className="sr-only" htmlFor={manualId}>
                    Manual task prompt
                  </Label>
                  <Textarea
                    className="min-h-16 text-xs md:text-xs"
                    id={manualId}
                    onChange={(event) => setManualText(event.target.value)}
                    placeholder="Give this agent a task to start now…"
                    value={manualText}
                  />
                  <div className="flex justify-end">
                    <Button disabled={!manualText.trim() || manualRunning} size="xs" type="submit">
                      {manualRunning ? <Spinner size="sm" /> : <Icon.send aria-hidden />}
                      Start run
                    </Button>
                  </div>
                </form>
              </div>
            </div>
          </li>
        )}
      </ul>
    </section>
  );
}
