import { useEffect, useLayoutEffect, useRef, useState } from "react";

import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";

type Phase =
  | "running"
  | "done"
  | "failed"
  | "idle"
  | "blocked"
  | "cancelled"
  | "unmet"
  | "exhausted";
export function NotifyWhenDone({
  phase,
  startedAt,
  completedAt,
  enabled,
  available,
  destination,
  pending,
  onChange,
  onConnect,
}: {
  phase: Phase;
  startedAt?: string;
  completedAt?: string | null;
  enabled: boolean;
  available: boolean;
  destination?: string;
  pending?: boolean;
  onChange: (enabled: boolean) => void;
  onConnect: () => void;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [clock, setClock] = useState(Date.now);
  const [width, setWidth] = useState<number>();
  const sizer = useRef<HTMLSpanElement>(null);
  const reduce = useReducedMotion();
  const running = phase === "running";
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => setClock(Date.now()), 5000);
    return () => clearInterval(timer);
  }, [running]);
  useLayoutEffect(() => {
    const element = sizer.current;
    if (!element) return;
    const measure = () => setWidth(element.offsetWidth);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const end = running ? clock : completedAt ? Date.parse(completedAt) : Number.NaN;
  const elapsed = startedAt ? end - Date.parse(startedAt) : Number.NaN;
  const minutes = Number.isFinite(elapsed) ? Math.max(0, Math.floor(elapsed / 60000)) : null;
  const duration =
    minutes === null
      ? null
      : minutes < 1
        ? "less than a minute"
        : minutes < 60
          ? `${minutes} min`
          : `${Math.floor(minutes / 60)} hr${minutes % 60 ? ` ${minutes % 60} min` : ""}`;
  const line = running
    ? minutes === null
      ? "Running"
      : minutes < 1
        ? "Just started"
        : `Running for ${duration}`
    : phase === "done"
      ? duration
        ? `Done in ${duration}`
        : "Done"
      : phase === "failed"
        ? duration
          ? `Failed after ${duration}`
          : "Failed"
        : {
            blocked: "Blocked",
            cancelled: "Cancelled",
            exhausted: "Limit reached",
            idle: "Not running",
            unmet: "Incomplete",
          }[phase];
  const label = enabled ? "Notifying in Slack" : "Notify me";
  const swap = reduce
    ? { animate: { opacity: 1 }, exit: { opacity: 0 }, initial: { opacity: 0 } }
    : {
        animate: { filter: "blur(0px)", opacity: 1, y: 0 },
        exit: { filter: "blur(2px)", opacity: 0, y: -4 },
        initial: { filter: "blur(2px)", opacity: 0, y: 4 },
      };
  return (
    <div
      className={cn(
        "inline-flex h-8 w-fit max-w-full min-w-0 items-center rounded-sm border border-border bg-card pl-3 text-card-foreground transition-[padding] duration-200 ease-[cubic-bezier(0.25,1,0.5,1)] motion-reduce:transition-none",
        running ? "pr-1" : "pr-3"
      )}
      data-slot="notify-when-done"
      data-state={phase}
      data-subscribed={enabled || undefined}
    >
      <span
        className="relative flex min-w-0 items-center gap-2 text-[13px] leading-5 text-muted-foreground"
        data-slot="notify-when-done-status"
      >
        <span className="relative inline-flex size-3.5 flex-none">
          <AnimatePresence initial={false} mode="popLayout">
            <motion.span
              animate={{ opacity: 1, scale: 1 }}
              className="inline-flex"
              exit={{ opacity: 0, scale: reduce ? 1 : 0.8 }}
              initial={{ opacity: 0, scale: reduce ? 1 : 0.8 }}
              key={phase}
              transition={{ duration: 0.2 }}
            >
              {running ? (
                <Spinner size="sm" />
              ) : phase === "done" ? (
                <Icon.success className="size-3.5 text-success" />
              ) : phase === "failed" ? (
                <Icon.close className="size-3.5 text-destructive" />
              ) : (
                <Icon.bell className="size-3.5" />
              )}
            </motion.span>
          </AnimatePresence>
        </span>
        <span className="min-w-0 truncate tabular-nums">{line}</span>
      </span>
      <span
        aria-hidden={!running || undefined}
        className={cn(
          "flex flex-none overflow-hidden transition-[width,opacity,margin] duration-200 ease-[cubic-bezier(0.25,1,0.5,1)] motion-reduce:transition-none",
          running ? "ml-2 opacity-100" : "ml-0 opacity-0"
        )}
        inert={!running}
        style={{ width: running ? width : 0 }}
      >
        <DropdownMenu
          onOpenChange={(next) => {
            if (next && !enabled && available) {
              onChange(true);
              return;
            }
            setMenuOpen(next);
          }}
          open={menuOpen}
        >
          <DropdownMenuTrigger
            aria-label={enabled ? `${label}. Change how` : "Notify me when it's done"}
            className={cn(
              "relative inline-flex h-6 w-full cursor-pointer items-center justify-start overflow-hidden rounded-sm border-0 p-0 text-xs leading-none font-medium whitespace-nowrap transition-[background-color,color,scale] duration-150 ease-out active:scale-[0.96] motion-reduce:transition-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none disabled:opacity-50",
              enabled
                ? "bg-info/10 text-info hover:bg-info/20"
                : "bg-foreground/6 text-card-foreground hover:bg-foreground/10"
            )}
            data-slot="notify-when-done-trigger"
            disabled={pending}
          >
            <span
              className="inline-flex h-6 w-max flex-none items-center gap-1.5 px-2.5"
              ref={sizer}
            >
              <Icon.bell className="size-3 flex-none" />
              <span className="relative inline-flex">
                <AnimatePresence initial={false} mode="popLayout">
                  <motion.span
                    key={label}
                    {...swap}
                    transition={{ duration: 0.2, ease: [0.25, 1, 0.5, 1] }}
                  >
                    {label}
                  </motion.span>
                </AnimatePresence>
              </span>
              {enabled && <Icon.chevronDown className="-mr-0.5 size-3 flex-none opacity-70" />}
            </span>
          </DropdownMenuTrigger>
          <DropdownMenuContent
            align="end"
            className="w-60 rounded-xl bg-card p-1 text-card-foreground ring-0"
            sideOffset={6}
          >
            <DropdownMenuLabel className="px-2 pt-1.5 pb-1 text-xs leading-4 font-normal text-muted-foreground">
              When it&apos;s done, notify me
            </DropdownMenuLabel>
            <DropdownMenuCheckboxItem
              checked={enabled}
              className="h-8 gap-2 rounded-lg text-[13px] leading-none"
              disabled={!available || pending}
              onCheckedChange={onChange}
              onSelect={(event) => event.preventDefault()}
            >
              <img
                alt=""
                className="size-3.5"
                src="https://a.slack-edge.com/80588/marketing/img/icons/icon_slack_hash_colored.png"
              />
              <span>Slack</span>
              <span className="min-w-0 truncate text-xs text-muted-foreground">{destination}</span>
            </DropdownMenuCheckboxItem>
            {!available && (
              <DropdownMenuItem className="h-8 rounded-lg text-[13px]" onSelect={onConnect}>
                Connect Slack
              </DropdownMenuItem>
            )}
            {enabled && (
              <>
                <DropdownMenuSeparator className="mx-1 my-1" />
                <DropdownMenuItem
                  className="h-8 gap-2 rounded-lg px-2 text-[13px]"
                  onSelect={() => {
                    onChange(false);
                    setMenuOpen(false);
                  }}
                >
                  <Icon.close className="size-3.5" />
                  Turn off
                </DropdownMenuItem>
              </>
            )}
          </DropdownMenuContent>
        </DropdownMenu>
      </span>
      <output aria-live="polite" className="sr-only">
        {running ? null : line}
      </output>
    </div>
  );
}
