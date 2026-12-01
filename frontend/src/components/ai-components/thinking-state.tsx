// Adapted from AI SDK Agents thinking-state; see NOTICE.md.

import type { CSSProperties, ReactNode } from "react";
import { useEffect, useState } from "react";

import type { ChatStatus, UIMessage } from "ai";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { ToolMark } from "@/components/tool-mark";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Icon as AppIcon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import { ComponentIcon } from "./component-icon";

const AlertCircleIcon = AppIcon.warning;
const ArrowDown01Icon = AppIcon.chevronDown;
const Tick02Icon = AppIcon.success;

export type ThinkingStatus = "working" | "done" | "settled" | "error";
export type ThinkingStepStatus = "pending" | "active" | "done" | "error";
export type ThinkingStateVariant = "panel" | "inline";

export interface ThinkingSource {
  id: string;
  title: string;
  url?: string;
  icon?: ReactNode;
}

export interface ThinkingStep {
  id: string;
  label: string;
  status?: ThinkingStepStatus;
  detail?: string;
  icon?: ReactNode;
  tool?: string;
  content?: ReactNode;
  collapsible?: boolean;
  stateLabel?: string;
  sources?: readonly ThinkingSource[];
}

export const formatElapsed = (ms: number): string => {
  const total = Number.isFinite(ms) ? Math.max(0, Math.floor(ms / 1000)) : 0;
  const seconds = total % 60;
  const minutes = Math.floor(total / 60) % 60;
  const hours = Math.floor(total / 3600);
  if (hours > 0) {
    return `${hours}h ${String(minutes).padStart(2, "0")}m`;
  }
  if (minutes > 0) {
    return `${minutes}m ${String(seconds).padStart(2, "0")}s`;
  }
  return `${seconds}s`;
};

export const sourceDomain = (url?: string): string | undefined => {
  if (!url) {
    return undefined;
  }
  try {
    return new URL(url).hostname.replace(/^www\./u, "");
  } catch {
    return undefined;
  }
};

export const toolLabel = (name: string): string => {
  const words = name
    .replaceAll(/([a-z0-9])([A-Z])/gu, "$1 $2")
    .replaceAll(/[_\-.]+/gu, " ")
    .trim()
    .toLowerCase();
  if (!words) {
    return "Tool";
  }
  return words.charAt(0).toUpperCase() + words.slice(1);
};

const DETAIL_LIMIT = 140;

const lastLine = (text: string): string | undefined => {
  const line = text
    .split("\n")
    .map((part) => part.trim())
    .reverse()
    .find((part) => part.length > 0);
  if (!line) {
    return undefined;
  }
  return line.length > DETAIL_LIMIT ? `${line.slice(0, DETAIL_LIMIT - 1).trimEnd()}…` : line;
};

export interface ThinkingStateLabels {
  thinking: string;
  sources: string;
  writing: string;
}

const DEFAULT_LABELS: ThinkingStateLabels = {
  sources: "Reading sources",
  thinking: "Thinking",
  writing: "Writing the answer",
};

export interface ThinkingStateSource {
  message: UIMessage | undefined;
  status: ChatStatus;
  toolLabels?: Record<string, string>;
  labels?: Partial<ThinkingStateLabels>;
}

export interface ThinkingStateSnapshot {
  status: ThinkingStatus;
  steps: ThinkingStep[];
}

type MessagePart = UIMessage["parts"][number];
type DraftStep = ThinkingStep & {
  kind: "reasoning" | "tool" | "sources" | "text";
};

const toolStepStatus = (state: string): ThinkingStepStatus => {
  if (state === "output-available") {
    return "done";
  }
  if (state === "output-error" || state === "output-denied") {
    return "error";
  }
  return "active";
};

const toolStep = (part: MessagePart, toolLabels: Record<string, string>): DraftStep | null => {
  const isDynamic = part.type === "dynamic-tool";
  if (!(isDynamic || part.type.startsWith("tool-"))) {
    return null;
  }
  if (!("toolCallId" in part && "state" in part)) {
    return null;
  }
  const name = isDynamic && "toolName" in part ? part.toolName : part.type.slice(5);
  const title = "title" in part ? part.title : undefined;
  const errorText = "errorText" in part ? part.errorText : undefined;
  return {
    detail: typeof errorText === "string" ? lastLine(errorText) : undefined,
    id: part.toolCallId,
    kind: "tool",
    label: toolLabels[name] ?? title ?? toolLabel(name),
    status: toolStepStatus(String(part.state)),
    tool: name,
  };
};

const sourceOf = (part: MessagePart): ThinkingSource | null => {
  if (part.type === "source-url") {
    return {
      id: part.sourceId,
      title: part.title ?? sourceDomain(part.url) ?? part.url,
      url: part.url,
    };
  }
  if (part.type === "source-document") {
    return { id: part.sourceId, title: part.title };
  }
  return null;
};

const readParts = (
  parts: readonly MessagePart[],
  labels: ThinkingStateLabels,
  toolLabels: Record<string, string>
): DraftStep[] => {
  const steps: DraftStep[] = [];
  for (const [index, part] of parts.entries()) {
    const last = steps.at(-1);
    const source = sourceOf(part);
    const tool = toolStep(part, toolLabels);
    if (part.type === "reasoning") {
      steps.push({
        detail: lastLine(part.text),
        id: `reasoning-${index}`,
        kind: "reasoning",
        label: labels.thinking,
        status: part.state === "streaming" ? "active" : "done",
      });
    } else if (tool) {
      steps.push(tool);
    } else if (source && last && (last.kind === "tool" || last.kind === "sources")) {
      last.sources = [...(last.sources ?? []), source];
    } else if (source) {
      steps.push({
        id: `sources-${index}`,
        kind: "sources",
        label: labels.sources,
        sources: [source],
        status: "done",
      });
    } else if (part.type === "text" && last?.kind !== "text") {
      steps.push({
        id: `text-${index}`,
        kind: "text",
        label: labels.writing,
        status: part.state === "done" ? "done" : "active",
      });
    }
  }
  return steps;
};

const settle = (step: DraftStep, status: ThinkingStatus, isLast: boolean): ThinkingStep => {
  const { kind: _kind, ...rest } = step;
  if (rest.status !== "active") {
    return rest;
  }
  if (status === "done") {
    return { ...rest, status: "done" };
  }
  if (status === "error") {
    return { ...rest, status: "error" };
  }
  // Only the newest step can still be running; earlier ones were superseded.
  return isLast ? rest : { ...rest, status: "done" };
};

export const thinkingStateFromMessage = ({
  message,
  status: chatStatus,
  toolLabels = {},
  labels,
}: ThinkingStateSource): ThinkingStateSnapshot => {
  let status: ThinkingStatus = "working";
  if (chatStatus === "ready") {
    status = "done";
  } else if (chatStatus === "error") {
    status = "error";
  }
  if (message?.role !== "assistant") {
    return { status, steps: [] };
  }
  const drafts = readParts(message.parts, { ...DEFAULT_LABELS, ...labels }, toolLabels);
  return {
    status,
    steps: drafts.map((step, index) => settle(step, status, index === drafts.length - 1)),
  };
};

export interface ThinkingStateClassNames {
  root?: string;
  header?: string;
  label?: string;
  timer?: string;
  steps?: string;
  step?: string;
  source?: string;
}

export interface ThinkingStateProps {
  variant?: ThinkingStateVariant;
  status?: ThinkingStatus;
  steps?: readonly ThinkingStep[];
  label?: string;
  startedAt?: number;
  durationMs?: number;
  showTimer?: boolean;
  defaultOpen?: boolean;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  collapseOnDone?: boolean;
  maxSources?: number;
  favicons?: boolean;
  className?: string;
  classNames?: ThinkingStateClassNames;
  style?: CSSProperties;
}

const DEFAULT_MAX_SOURCES = 4;
const TICK_MS = 250;
const COLLAPSE_MS = 900;
const EASE = [0.4, 0, 0.2, 1] as const;

const THEME_VARS =
  "[--thinking-state-done:var(--success)] [--thinking-state-error:var(--destructive)]";

const ENTER_CLASS =
  "fade-in-0 slide-in-from-bottom-2 animate-in fill-mode-both duration-300 ease-out motion-reduce:animate-none";

const useElapsed = ({
  durationMs,
  running,
  startedAt,
}: {
  durationMs: number | undefined;
  running: boolean;
  startedAt: number | undefined;
}): number => {
  const [elapsed, setElapsed] = useState(0);

  useEffect(() => {
    if (!running || startedAt === undefined || durationMs !== undefined) {
      return;
    }
    const origin = startedAt;
    const tick = () => {
      setElapsed(Math.max(0, Date.now() - origin));
    };
    tick();
    const timer = setInterval(tick, TICK_MS);
    return () => {
      clearInterval(timer);
      tick();
    };
  }, [durationMs, running, startedAt]);

  return durationMs ?? elapsed;
};

const stepStatus = (step: ThinkingStep): ThinkingStepStatus => step.status ?? "done";

const resolveLabel = ({
  elapsed,
  label,
  status,
  steps,
}: {
  elapsed: number;
  label: string | undefined;
  status: ThinkingStatus;
  steps: readonly ThinkingStep[];
}): string => {
  if (status === "error") {
    return label ?? "Stopped";
  }
  if (status === "done" || status === "settled") {
    if (label) {
      return label;
    }
    return elapsed >= 1000 ? `Thought for ${formatElapsed(elapsed)}` : "Done";
  }
  const running = [...steps].reverse().find((step) => stepStatus(step) === "active");
  return label ?? running?.label ?? DEFAULT_LABELS.thinking;
};

const DashedRing = ({ spinning }: { spinning: boolean }) =>
  spinning ? <Spinner size="sm" /> : <AppIcon.circle className="size-3.5" />;

const activeTool = (steps: readonly ThinkingStep[]): string | undefined =>
  [...steps].reverse().find((step) => stepStatus(step) === "active" && step.tool)?.tool;

const HeaderMark = ({ blinking, tool }: { blinking: boolean; tool?: string }) =>
  tool ? <ToolMark className="size-4" name={tool} /> : <ThinkingEye blinking={blinking} />;

const ThinkingEye = ({ blinking }: { blinking: boolean }) => (
  <img
    alt=""
    className="thinking-eye size-4 object-contain"
    data-slot="thinking-state-eye"
    height={16}
    src={blinking ? "/thinking-eye.gif?brand=2026-01" : "/favicon.png"}
    width={16}
  />
);

const GLYPH_TONE: Record<ThinkingStepStatus, string> = {
  active: "text-card-foreground",
  done: "text-(--thinking-state-done)",
  error: "text-(--thinking-state-error)",
  pending: "text-muted-foreground/70",
};

const StatusGlyph = ({ status, className }: { status: ThinkingStepStatus; className?: string }) => {
  const reduce = useReducedMotion();
  const settled = status === "done" || status === "error";
  return (
    <span
      className={cn(
        "relative inline-flex size-3.5 flex-none items-center justify-center",
        GLYPH_TONE[status],
        className
      )}
      data-slot="thinking-state-glyph"
      data-status={status}
    >
      <AnimatePresence initial={false} mode="popLayout">
        <motion.span
          animate={{ filter: "blur(0px)", opacity: 1, scale: 1 }}
          className="inline-flex size-full items-center justify-center"
          exit={{ filter: "blur(2px)", opacity: 0, scale: 0.4 }}
          initial={{ filter: "blur(2px)", opacity: 0, scale: 0.4 }}
          key={settled ? status : "ring"}
          transition={{ duration: reduce ? 0 : 0.25, ease: EASE }}
        >
          {settled ? (
            <ComponentIcon
              aria-hidden="true"
              className="size-full"
              icon={status === "done" ? Tick02Icon : AlertCircleIcon}
              strokeWidth={2.4}
            />
          ) : (
            <DashedRing spinning={status === "active"} />
          )}
        </motion.span>
      </AnimatePresence>
    </span>
  );
};

const RollingLabel = ({
  className,
  label,
  shimmer,
}: {
  className?: string;
  label: string;
  shimmer: boolean;
}) => {
  const reduce = useReducedMotion();
  return (
    <span
      className={cn("relative inline-flex min-w-0", className)}
      data-slot="thinking-state-label"
    >
      <AnimatePresence initial={false} mode="popLayout">
        <motion.span
          animate={{ filter: "blur(0px)", opacity: 1, y: 0 }}
          className={cn("block min-w-0 truncate", shimmer && "status-shimmer")}
          exit={{ filter: "blur(3px)", opacity: 0, y: "-0.5em" }}
          initial={{ filter: "blur(3px)", opacity: 0, y: "0.5em" }}
          key={label}
          transition={{ duration: reduce ? 0 : 0.28, ease: EASE }}
        >
          {label}
        </motion.span>
      </AnimatePresence>
    </span>
  );
};

const faviconUrl = (domain: string): string =>
  `https://www.google.com/s2/favicons?domain=${encodeURIComponent(domain)}&sz=32`;

const SourceMark = ({ favicons, source }: { favicons: boolean; source: ThinkingSource }) => {
  const [failed, setFailed] = useState(false);
  const domain = sourceDomain(source.url);
  const letter = (domain ?? source.title).trim().charAt(0);
  if (source.icon) {
    return (
      <span className="inline-flex size-4 flex-none items-center justify-center [&_svg]:size-3">
        {source.icon}
      </span>
    );
  }
  if (favicons && domain && !failed) {
    return (
      <img
        alt=""
        className="size-4 flex-none rounded-sm bg-card"
        height={16}
        loading="lazy"
        onError={() => {
          setFailed(true);
        }}
        src={faviconUrl(domain)}
        width={16}
      />
    );
  }
  return (
    <span
      aria-hidden="true"
      className="inline-flex size-4 flex-none items-center justify-center rounded-sm bg-card text-xs leading-none font-semibold text-muted-foreground  "
    >
      {letter}
    </span>
  );
};

const CHIP_CLASS =
  "inline-flex h-6 max-w-full min-w-0 items-center gap-1.5 rounded-sm bg-muted pr-2 pl-1 text-xs leading-4 text-card-foreground ";

const SourceChip = ({
  className,
  favicons,
  index,
  source,
}: {
  className?: string;
  favicons: boolean;
  index: number;
  source: ThinkingSource;
}) => {
  const reduce = useReducedMotion();
  const domain = sourceDomain(source.url);
  const content = (
    <>
      <SourceMark favicons={favicons} source={source} />
      <span className="min-w-0 truncate">{source.title}</span>
    </>
  );
  return (
    <motion.li
      animate={{ filter: "blur(0px)", opacity: 1, scale: 1 }}
      className="flex max-w-full min-w-0"
      data-slot="thinking-state-source"
      initial={{ filter: "blur(3px)", opacity: 0, scale: 0.94 }}
      transition={{
        delay: reduce ? 0 : Math.min(index, 6) * 0.04,
        duration: reduce ? 0 : 0.25,
        ease: EASE,
      }}
    >
      {source.url ? (
        <a
          className={cn(
            CHIP_CLASS,
            "transition-colors duration-150 ease-out hover:bg-control-hover focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none motion-reduce:transition-none  ",
            className
          )}
          href={source.url}
          rel="noreferrer"
          target="_blank"
          title={domain}
        >
          {content}
        </a>
      ) : (
        <span className={cn(CHIP_CLASS, className)}>{content}</span>
      )}
    </motion.li>
  );
};

const SourceList = ({
  className,
  favicons,
  max,
  sources,
}: {
  className?: string;
  favicons: boolean;
  max: number;
  sources: readonly ThinkingSource[];
}) => {
  const [expanded, setExpanded] = useState(false);
  const limit = Math.max(0, max);
  const shown = expanded ? sources : sources.slice(0, limit);
  const hidden = sources.length - shown.length;
  return (
    <ul
      className="m-0 flex min-w-0 list-none flex-wrap gap-1 p-0"
      data-slot="thinking-state-sources"
    >
      {shown.map((source, index) => (
        <SourceChip
          className={className}
          favicons={favicons}
          index={index}
          key={source.id}
          source={source}
        />
      ))}
      {hidden > 0 ? (
        <li className="flex">
          <button
            className="inline-flex h-6 cursor-pointer items-center rounded-sm border-0 bg-transparent px-2 text-xs leading-4 text-muted-foreground tabular-nums transition-colors duration-150 ease-out hover:bg-accent hover:text-card-foreground focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none motion-reduce:transition-none "
            onClick={() => {
              setExpanded(true);
            }}
            type="button"
          >
            +{hidden} more
          </button>
        </li>
      ) : null}
    </ul>
  );
};

const STEP_LABEL_TONE: Record<ThinkingStepStatus, string> = {
  active: "text-card-foreground",
  done: "text-card-foreground",
  error: "text-card-foreground",
  pending: "text-muted-foreground",
};

const ThinkingStepRow = ({
  classNames,
  favicons,
  isFirst,
  isLast,
  maxSources,
  step,
}: {
  classNames?: ThinkingStateClassNames;
  favicons: boolean;
  isFirst: boolean;
  isLast: boolean;
  maxSources: number;
  step: ThinkingStep;
}) => {
  const reduce = useReducedMotion();
  const status = stepStatus(step);
  const sources = step.sources ?? [];
  const title = (
    <>
      <span className={cn("min-w-0 flex-1", status === "active" && "status-shimmer")}>
        {step.label}
      </span>
      {step.stateLabel && <span className="shrink-0 text-muted-foreground">{step.stateLabel}</span>}
    </>
  );
  const row = cn("flex min-h-6 items-center gap-2 text-xs leading-5", STEP_LABEL_TONE[status]);
  return (
    <motion.li
      animate={{
        filter: "blur(0px)",
        height: "auto",
        opacity: 1,
        // Clip only while growing, so focus rings on sources are not cut off.
        transitionEnd: { overflow: "visible" },
      }}
      className="relative"
      data-slot="thinking-state-step"
      data-status={status}
      initial={{
        filter: "blur(4px)",
        height: 0,
        opacity: 0,
        overflow: "hidden",
      }}
      transition={{ duration: reduce ? 0 : 0.3, ease: EASE }}
    >
      <div className={cn("flex min-w-0 gap-2", classNames?.step)}>
        <span className="flex w-6 flex-none flex-col items-center">
          <span
            aria-hidden
            className={cn("h-[3px] w-px shrink-0 bg-foreground/12", isFirst && "invisible")}
          />
          {step.tool || step.icon ? (
            <span className="relative flex size-5 items-center justify-center rounded-sm bg-wash-raised text-muted-foreground">
              {step.tool ? <ToolMark name={step.tool} /> : step.icon}
              {(status === "active" || status === "error") && (
                <StatusGlyph
                  className="absolute -right-1 -bottom-1 rounded-xs bg-card"
                  status={status}
                />
              )}
            </span>
          ) : (
            <StatusGlyph status={status} />
          )}
          {isLast ? null : <span aria-hidden="true" className="w-px flex-1 bg-foreground/12" />}
        </span>
        <div className={cn("flex min-w-0 flex-1 flex-col gap-1.5", !isLast && "pb-2.5")}>
          {step.content && step.collapsible ? (
            <Collapsible defaultOpen={status === "active" || status === "error"}>
              <CollapsibleTrigger
                className={cn(
                  row,
                  "group w-full rounded-sm text-left hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring"
                )}
              >
                {title}
                <AppIcon.chevronDown
                  aria-hidden
                  className="size-3 shrink-0 -rotate-90 text-muted-foreground transition-transform group-data-[state=open]:rotate-0 motion-reduce:transition-none"
                />
              </CollapsibleTrigger>
              <CollapsibleContent className="pt-1.5">{step.content}</CollapsibleContent>
            </Collapsible>
          ) : (
            <>
              <div className={row}>{title}</div>
              {step.content}
            </>
          )}
          {step.detail ? (
            <p
              className={cn(
                "-mt-1 line-clamp-2 text-xs leading-4 break-words text-pretty",
                status === "error" ? "text-(--thinking-state-error)" : "text-muted-foreground"
              )}
            >
              {step.detail}
            </p>
          ) : null}
          {sources.length > 0 ? (
            <SourceList
              className={classNames?.source}
              favicons={favicons}
              max={maxSources}
              sources={sources}
            />
          ) : null}
        </div>
      </div>
    </motion.li>
  );
};

const Timer = ({
  className,
  elapsed,
  visible,
}: {
  className?: string;
  elapsed: number;
  visible: boolean;
}) => (
  <span
    aria-hidden="true"
    className={cn(
      "flex-none text-xs leading-4 text-muted-foreground tabular-nums transition-opacity duration-200 ease-out motion-reduce:transition-none",
      visible ? "opacity-100" : "opacity-0",
      className
    )}
    data-slot="thinking-state-timer"
  >
    {formatElapsed(elapsed)}
  </span>
);

const usePanelOpen = ({
  collapseOnDone,
  defaultOpen,
  onOpenChange,
  open,
  status,
}: {
  collapseOnDone: boolean;
  defaultOpen: boolean;
  onOpenChange: ((open: boolean) => void) | undefined;
  open: boolean | undefined;
  status: ThinkingStatus;
}) => {
  const [uncontrolled, setUncontrolled] = useState(defaultOpen);
  const [touched, setTouched] = useState(false);
  const isOpen = open ?? uncontrolled;

  useEffect(() => {
    if (!collapseOnDone || touched || status !== "done") {
      return;
    }
    const timer = setTimeout(() => {
      setUncontrolled(false);
      onOpenChange?.(false);
    }, COLLAPSE_MS);
    return () => {
      clearTimeout(timer);
    };
  }, [collapseOnDone, onOpenChange, status, touched]);

  const toggle = () => {
    setTouched(true);
    if (open === undefined) {
      setUncontrolled(!isOpen);
    }
    onOpenChange?.(!isOpen);
  };

  return { isOpen, toggle };
};

export const ThinkingState = ({
  variant = "panel",
  status = "working",
  steps = [],
  label,
  startedAt,
  durationMs,
  showTimer = false,
  defaultOpen = true,
  open,
  onOpenChange,
  collapseOnDone = false,
  maxSources = DEFAULT_MAX_SOURCES,
  favicons = false,
  className,
  classNames,
  style,
}: ThinkingStateProps) => {
  const reduce = useReducedMotion();
  const working = status === "working";
  const elapsed = useElapsed({ durationMs, running: working, startedAt });
  const { isOpen, toggle } = usePanelOpen({
    collapseOnDone,
    defaultOpen,
    onOpenChange,
    open,
    status,
  });
  const text = resolveLabel({ elapsed, label, status, steps });
  const blinking = working && !reduce;
  const tool = working ? activeTool(steps) : undefined;

  if (variant === "inline") {
    return (
      <span
        className={cn(
          THEME_VARS,
          ENTER_CLASS,
          "inline-flex h-7 max-w-full min-w-0 items-center gap-1.5 rounded-sm bg-transparent pr-2.5 text-xs leading-5 text-card-foreground ",
          className,
          classNames?.root
        )}
        data-slot="thinking-state"
        data-status={status}
        data-variant="inline"
        style={style}
      >
        <HeaderMark blinking={blinking} tool={tool} />
        <output aria-live="polite" className={cn("flex min-w-0 font-medium", classNames?.label)}>
          <RollingLabel label={text} shimmer={working} />
        </output>
        {showTimer && (startedAt !== undefined || durationMs !== undefined) && working ? (
          <Timer className={classNames?.timer} elapsed={elapsed} visible />
        ) : null}
      </span>
    );
  }

  const hasSteps = steps.length > 0;
  return (
    <section
      aria-label="Assistant activity"
      className={cn(
        THEME_VARS,
        ENTER_CLASS,
        "flex w-full max-w-full min-w-0 flex-col rounded-md bg-card p-3 text-card-foreground  transition-shadow duration-150 ease-out ",
        className,
        classNames?.root
      )}
      data-slot="thinking-state"
      data-state={isOpen ? "open" : "closed"}
      data-status={status}
      data-variant="panel"
      style={style}
    >
      <button
        aria-expanded={hasSteps ? isOpen : undefined}
        aria-label={text}
        className={cn(
          "relative flex h-6 w-full min-w-0 items-center gap-2 rounded-md border-0 bg-transparent p-0 text-left after:absolute after:-inset-1.5 after:content-[''] focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none ",
          hasSteps ? "cursor-pointer" : "cursor-default",
          classNames?.header
        )}
        data-slot="thinking-state-header"
        disabled={!hasSteps}
        onClick={toggle}
        type="button"
      >
        <span className="inline-flex size-6 flex-none items-center justify-center rounded-md bg-muted ">
          <HeaderMark blinking={blinking} tool={tool} />
        </span>
        <output
          aria-live="polite"
          className={cn("flex min-w-0 flex-1 text-xs leading-5 font-medium ", classNames?.label)}
        >
          <RollingLabel label={text} shimmer={working} />
        </output>
        {showTimer && (startedAt !== undefined || durationMs !== undefined) ? (
          <Timer className={classNames?.timer} elapsed={elapsed} visible={working} />
        ) : null}
        {hasSteps ? (
          <ComponentIcon
            aria-hidden="true"
            className={cn(
              "size-3 flex-none text-muted-foreground transition-transform duration-150 ease-out motion-reduce:transition-none",
              isOpen ? "rotate-0" : "-rotate-90"
            )}
            icon={ArrowDown01Icon}
            strokeWidth={2}
          />
        ) : null}
      </button>
      <AnimatePresence initial={false}>
        {isOpen && hasSteps ? (
          <motion.div
            animate={{ height: "auto", opacity: 1 }}
            className="overflow-hidden"
            exit={{ height: 0, opacity: 0 }}
            initial={{ height: 0, opacity: 0 }}
            key="steps"
            transition={{ duration: reduce ? 0 : 0.25, ease: EASE }}
          >
            <ul
              className={cn("m-0 flex list-none flex-col p-0 pt-3", classNames?.steps)}
              data-slot="thinking-state-steps"
            >
              {steps.map((step, index) => (
                <ThinkingStepRow
                  classNames={classNames}
                  favicons={favicons}
                  isFirst={index === 0}
                  isLast={index === steps.length - 1}
                  key={step.id}
                  maxSources={maxSources}
                  step={step}
                />
              ))}
            </ul>
          </motion.div>
        ) : null}
      </AnimatePresence>
    </section>
  );
};
