import { useEffect, useState } from "react";

import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Switch } from "@/components/ui/switch";
import { cn } from "@/lib/utils";

export interface TriggerListItem {
  id: string;
  title: string;
  detail?: string;
  enabled: boolean;
  lastStartedAt?: Date | null;
}

function ago(at: Date, now: number) {
  const minutes = Math.max(0, Math.floor((now - at.getTime()) / 60000));
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  if (minutes < 1440) return `${Math.floor(minutes / 60)}h ago`;
  const days = Math.floor(minutes / 1440);
  if (days === 1) return "yesterday";
  return days < 7
    ? `${days}d ago`
    : at.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}

export function TriggerList({
  triggers,
  disabled,
  pending,
  onOpen,
  onAdd,
  onToggle,
}: {
  triggers: TriggerListItem[];
  disabled?: boolean;
  pending?: string;
  onOpen: (id: string) => void;
  onAdd: () => void;
  onToggle: (id: string, enabled: boolean) => void;
}) {
  const reduce = useReducedMotion();
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => {
      if (!document.hidden) setNow(Date.now());
    }, 30000);
    return () => clearInterval(timer);
  }, []);
  const count = triggers.filter((trigger) => trigger.enabled).length;
  return (
    <section
      aria-label="Triggers"
      className="@container/trigger-list flex w-full min-w-0 flex-col gap-2.5 rounded-2xl bg-card p-3 text-card-foreground"
      data-slot="trigger-list"
    >
      <div className="flex h-6 min-w-0 items-center gap-2">
        <span className="inline-flex size-6 flex-none items-center justify-center rounded-md bg-muted text-muted-foreground">
          <Icon.zap className="size-3.5" />
        </span>
        <div className="min-w-0 flex-1 truncate text-[13px] leading-tight font-medium tracking-[-0.01em]">
          Triggers
        </div>
        {triggers.length > 0 && (
          <Button
            className="-mr-1 h-6 flex-none rounded-full px-2 text-muted-foreground hover:text-card-foreground"
            disabled={disabled}
            onClick={onAdd}
            size="sm"
            variant="ghost"
          >
            <Icon.add className="size-3.5" />
            Add trigger
          </Button>
        )}
      </div>
      <output
        aria-live="polite"
        className="block pr-1 pl-0.5 text-[13px] leading-[18px] text-muted-foreground"
      >
        {triggers.length ? `${count} on.` : "No triggers configured."}
      </output>
      <ul className="m-0 -mx-1 flex max-h-[22rem] min-w-0 list-none flex-col gap-px overflow-y-auto p-0 px-1">
        <AnimatePresence initial={false}>
          {triggers.map((trigger) => (
            <motion.li
              animate={{ height: "auto", opacity: 1 }}
              className="min-w-0 overflow-clip"
              exit={{ height: 0, opacity: 0 }}
              initial={{ height: 0, opacity: 0 }}
              key={trigger.id}
              transition={{ duration: reduce ? 0 : 0.22, ease: [0.25, 1, 0.5, 1] }}
            >
              <div
                className="grid min-w-0 grid-cols-[minmax(0,1fr)_auto] rounded-xl transition-colors has-[[data-slot=trigger-list-open]:hover]:bg-foreground/4 has-[[data-slot=trigger-list-open]:focus-visible]:bg-foreground/4"
                data-slot="trigger-list-row"
              >
                <button
                  className="col-start-1 flex min-h-11 min-w-0 cursor-pointer items-center gap-2.5 rounded-xl border-0 bg-transparent px-2 py-2 text-left focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset focus-visible:outline-none"
                  data-slot="trigger-list-open"
                  onClick={() => onOpen(trigger.id)}
                  type="button"
                >
                  <span
                    className={cn(
                      "inline-flex size-7 flex-none items-center justify-center rounded-lg bg-info/10 text-info",
                      !trigger.enabled && "opacity-50 grayscale"
                    )}
                  >
                    <Icon.zap className="size-4" />
                  </span>
                  <span
                    className={cn(
                      "min-w-0 flex-1 truncate text-[13px] leading-5 font-medium tracking-[-0.01em]",
                      !trigger.enabled && "text-muted-foreground"
                    )}
                  >
                    {trigger.title}
                    {trigger.detail && (
                      <span className="ml-1.5 font-normal tracking-normal text-muted-foreground">
                        {trigger.detail}
                      </span>
                    )}
                  </span>
                  {trigger.lastStartedAt && (
                    <span className="flex-none text-xs leading-4 whitespace-nowrap text-muted-foreground tabular-nums @max-[17rem]/trigger-list:hidden">
                      {ago(trigger.lastStartedAt, now)}
                    </span>
                  )}
                </button>
                <span className="col-start-2 flex h-11 items-center pr-2.5 pl-1">
                  <Switch
                    aria-label={trigger.title}
                    checked={trigger.enabled}
                    disabled={disabled || pending !== undefined}
                    onCheckedChange={(enabled) => onToggle(trigger.id, enabled)}
                    size="sm"
                  />
                </span>
              </div>
            </motion.li>
          ))}
        </AnimatePresence>
        {!triggers.length && (
          <li>
            <button
              className="flex min-h-11 w-full cursor-pointer items-center gap-2.5 rounded-xl px-2 py-2 text-left text-[13px] leading-5 font-medium hover:bg-foreground/4 focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
              disabled={disabled}
              onClick={onAdd}
              type="button"
            >
              <span className="inline-flex size-7 items-center justify-center rounded-lg bg-info/10 text-info">
                <Icon.zap className="size-4" />
              </span>
              <span className="flex-1">Add an app event</span>
              <Icon.add className="size-3.5 text-muted-foreground" />
            </button>
          </li>
        )}
      </ul>
    </section>
  );
}
