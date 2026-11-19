// Adapted from AI SDK Agents tool-call-card; source access recorded in NOTICE.md.

import type { CSSProperties, ReactNode } from "react";
import { useEffect, useId, useRef, useState } from "react";

import type { DynamicToolUIPart, ToolUIPart } from "ai";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { Icon as AppIcon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import { ComponentIcon, type IconSvgElement } from "./component-icon";

const AlertCircleIcon = AppIcon.warning;
const ArrowDown01Icon = AppIcon.chevronDown;
const Loading03Icon = AppIcon.loader;
const ShieldKeyIcon = AppIcon.lock;
const Tick02Icon = AppIcon.success;
const UnavailableIcon = AppIcon.close;

export type ToolCallStatus = "streaming" | "running" | "approval" | "done" | "error" | "denied";

export interface ToolCall {
  detail?: ReactNode;
  icon?: ReactNode;
  id: string;
  name: string;
  title?: string;
  status: ToolCallStatus;
  input?: unknown;
  output?: unknown;
  errorText?: string;
  approvalId?: string;
  reason?: string;
  startedAt?: number;
  durationMs?: number;
}

export type ToolCallPart = ToolUIPart | DynamicToolUIPart;

export type ToolCallTiming = Pick<ToolCall, "startedAt" | "durationMs">;

const TOOL_PREFIX = "tool-";

export const isToolCallPart = (part: { type: string }): part is ToolCallPart =>
  part.type === "dynamic-tool" || part.type.startsWith(TOOL_PREFIX);

export const toolCallStatus = (part: ToolCallPart): ToolCallStatus => {
  if (part.state === "input-streaming") {
    return "streaming";
  }
  if (part.state === "approval-requested") {
    return "approval";
  }
  if (part.state === "approval-responded") {
    return part.approval.approved ? "running" : "denied";
  }
  if (part.state === "output-available") {
    return part.preliminary ? "running" : "done";
  }
  if (part.state === "output-error") {
    return "error";
  }
  if (part.state === "output-denied") {
    return "denied";
  }
  return "running";
};

export const toolCallFromPart = (part: ToolCallPart, timing?: ToolCallTiming): ToolCall => ({
  approvalId: part.approval?.id,
  durationMs: timing?.durationMs,
  errorText: part.errorText,
  id: part.toolCallId,
  input: part.input,
  name: part.type === "dynamic-tool" ? part.toolName : part.type.slice(TOOL_PREFIX.length),
  output: part.output,
  reason: part.approval?.reason ?? part.approval?.requestReason,
  startedAt: timing?.startedAt,
  status: toolCallStatus(part),
  title: part.title,
});

export const toolCallsFromMessage = (message: { parts: readonly { type: string }[] }): ToolCall[] =>
  message.parts.filter(isToolCallPart).map((part) => toolCallFromPart(part));

const ACTIVE: ReadonlySet<ToolCallStatus> = new Set(["streaming", "running"]);

export const isToolCallActive = (status: ToolCallStatus): boolean => ACTIVE.has(status);

export const formatDuration = (ms: number): string => {
  const value = Number.isFinite(ms) ? Math.max(0, ms) : 0;
  if (value < 9950) {
    return `${(value / 1000).toFixed(1)}s`;
  }
  const seconds = Math.round(value / 1000);
  if (seconds < 60) {
    return `${seconds}s`;
  }
  const rest = String(seconds % 60).padStart(2, "0");
  return `${Math.floor(seconds / 60)}m ${rest}s`;
};

export interface ToolCallBody {
  text: string;
  json: boolean;
}

const looksLikeJson = (text: string): boolean => text.startsWith("{") || text.startsWith("[");

export const toolCallBody = (value: unknown): ToolCallBody => {
  if (value === undefined) {
    return { json: false, text: "" };
  }
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!looksLikeJson(trimmed)) {
      return { json: false, text: value };
    }
    try {
      return {
        json: true,
        text: JSON.stringify(JSON.parse(trimmed), null, 2),
      };
    } catch {
      return { json: false, text: value };
    }
  }
  try {
    const text = JSON.stringify(value, null, 2);
    return text === undefined ? { json: false, text: String(value) } : { json: true, text };
  } catch {
    return { json: false, text: String(value) };
  }
};

const previewValue = (value: unknown): string => {
  if (typeof value === "string") {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return "[…]";
  }
  if (value !== null && typeof value === "object") {
    return "{…}";
  }
  return String(value);
};

const previewText = (input: unknown): string => {
  if (input === undefined) {
    return "";
  }
  if (typeof input === "string") {
    return input.replaceAll(/\s+/gu, " ").trim();
  }
  if (Array.isArray(input)) {
    return `${input.length} ${input.length === 1 ? "item" : "items"}`;
  }
  if (input !== null && typeof input === "object") {
    return Object.entries(input)
      .filter(([, value]) => value !== undefined)
      .map(([key, value]) => `${key}: ${previewValue(value)}`)
      .join(", ");
  }
  return String(input);
};

export const toolCallPreview = (input: unknown, max = 96): string => {
  const text = previewText(input);
  return text.length > max ? `${text.slice(0, max - 1).trimEnd()}…` : text;
};

export type ToolCallTokenKind = "key" | "string" | "number" | "literal" | "punctuation" | "plain";

export interface ToolCallToken {
  kind: ToolCallTokenKind;
  offset: number;
  text: string;
}

const JSON_TOKEN =
  /"(?:[^"\\]|\\.)*"?|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|\b(?:true|false|null)\b|[{}[\],:]/gu;
const KEY_SUFFIX = /\s*:/uy;

const jsonTokenKind = (value: string, source: string, end: number): ToolCallTokenKind => {
  if (value.startsWith('"')) {
    KEY_SUFFIX.lastIndex = end;
    return KEY_SUFFIX.test(source) ? "key" : "string";
  }
  if (value === "true" || value === "false" || value === "null") {
    return "literal";
  }
  if (value.length === 1 && "{}[],:".includes(value)) {
    return "punctuation";
  }
  return "number";
};

export const tokenizeJson = (source: string): ToolCallToken[] => {
  const tokens: ToolCallToken[] = [];
  let cursor = 0;
  for (const match of source.matchAll(JSON_TOKEN)) {
    const [value] = match;
    const offset = match.index;
    if (offset > cursor) {
      tokens.push({
        kind: "plain",
        offset: cursor,
        text: source.slice(cursor, offset),
      });
    }
    cursor = offset + value.length;
    tokens.push({
      kind: jsonTokenKind(value, source, cursor),
      offset,
      text: value,
    });
  }
  if (cursor < source.length) {
    tokens.push({ kind: "plain", offset: cursor, text: source.slice(cursor) });
  }
  return tokens;
};

export interface ToolCallGroupSummary {
  status: ToolCallStatus;
  title: string;
  detail: string;
}

const countLabel = (count: number): string => `${count} ${count === 1 ? "tool" : "tools"}`;

const displayName = (call: ToolCall): string => call.title ?? call.name;

export const toolCallGroupSummary = (calls: readonly ToolCall[]): ToolCallGroupSummary => {
  const active = calls.filter((call) => isToolCallActive(call.status));
  const waiting = calls.filter((call) => call.status === "approval");
  const failed = calls.filter((call) => call.status === "error").length;
  const denied = calls.filter((call) => call.status === "denied").length;
  if (active.length > 0) {
    const settled = calls.length - active.length - waiting.length;
    return {
      detail: `${settled} of ${calls.length} done`,
      status: "running",
      title: "Running tools",
    };
  }
  if (waiting.length > 0) {
    return {
      detail: waiting.map(displayName).join(", "),
      status: "approval",
      title: "Waiting for approval",
    };
  }
  const title = `Ran ${countLabel(calls.length)}`;
  if (failed > 0) {
    return { detail: `${failed} failed`, status: "error", title };
  }
  if (denied > 0) {
    return { detail: `${denied} denied`, status: "denied", title };
  }
  return {
    detail: [...new Set(calls.map(displayName))].join(", "),
    status: "done",
    title: calls.length === 0 ? "No tools ran" : title,
  };
};

export type ToolCallSummary = string | ((call: ToolCall) => string | undefined);

export interface ToolCallClassNames {
  root?: string;
  header?: string;
  list?: string;
  row?: string;
  name?: string;
  summary?: string;
  duration?: string;
  detail?: string;
  section?: string;
  code?: string;
  actions?: string;
}

interface ToolCallActions {
  summary?: ToolCallSummary;
  onRetry?: (call: ToolCall) => void;
  onApprove?: (call: ToolCall) => void;
  onDeny?: (call: ToolCall) => void;
}

export interface ToolCallCardProps extends ToolCallActions {
  part?: ToolCallPart;
  call?: ToolCall;
  defaultOpen?: boolean;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  className?: string;
  classNames?: ToolCallClassNames;
  style?: CSSProperties;
}

export interface ToolCallGroupProps extends ToolCallActions {
  parts?: readonly ToolCallPart[];
  calls?: readonly ToolCall[];
  defaultOpen?: boolean;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  className?: string;
  classNames?: ToolCallClassNames;
  style?: CSSProperties;
}

const COPIED_MS = 1600;
const TICK_MS = 100;
const HIGHLIGHT_LIMIT = 40_000;
const EASE = [0.4, 0, 0.2, 1] as const;

const ENTER_CLASS =
  "fade-in-0 slide-in-from-bottom-2 animate-in fill-mode-both duration-300 ease-out motion-reduce:animate-none";

const THEME_VARS =
  "[--tool-call-done:var(--success)] [--tool-call-error:var(--destructive)] [--tool-call-approval:var(--warning)] [--tool-call-key:var(--cat-1)] [--tool-call-string:var(--cat-2)] [--tool-call-number:var(--cat-3)] [--tool-call-literal:var(--cat-4)]";

const ROOT_CLASS =
  "flex w-full max-w-full min-w-0 flex-col rounded-md bg-card p-2 text-card-foreground  transition-shadow duration-150 ease-out ";

const STATUS_META: Record<
  ToolCallStatus,
  { icon: IconSvgElement; label: string; tone: string; well: string }
> = {
  approval: {
    icon: ShieldKeyIcon,
    label: "Needs approval",
    tone: "text-(--tool-call-approval)",
    well: "bg-[color-mix(in_oklab,var(--tool-call-approval)_14%,transparent)]",
  },
  denied: {
    icon: UnavailableIcon,
    label: "Denied",
    tone: "text-muted-foreground",
    well: "bg-accent",
  },
  done: {
    icon: Tick02Icon,
    label: "Finished",
    tone: "text-(--tool-call-done)",
    well: "bg-[color-mix(in_oklab,var(--tool-call-done)_12%,transparent)]",
  },
  error: {
    icon: AlertCircleIcon,
    label: "Failed",
    tone: "text-(--tool-call-error)",
    well: "bg-[color-mix(in_oklab,var(--tool-call-error)_12%,transparent)]",
  },
  running: {
    icon: Loading03Icon,
    label: "Running",
    tone: "text-muted-foreground",
    well: "bg-accent",
  },
  streaming: {
    icon: Loading03Icon,
    label: "Preparing",
    tone: "text-muted-foreground",
    well: "bg-accent",
  },
};

const TOKEN_CLASS: Record<ToolCallTokenKind, string | undefined> = {
  key: "text-(--tool-call-key)",
  literal: "text-(--tool-call-literal)",
  number: "text-(--tool-call-number)",
  plain: undefined,
  punctuation: "text-muted-foreground",
  string: "text-(--tool-call-string)",
};

interface Stopwatch {
  since: number | null;
  elapsed: number;
}

const resolveWatch = (call: ToolCall): Stopwatch | undefined => {
  if (call.durationMs !== undefined) {
    return { elapsed: call.durationMs, since: null };
  }
  if (call.startedAt !== undefined && isToolCallActive(call.status)) {
    return { elapsed: 0, since: call.startedAt };
  }
  return undefined;
};

const Elapsed = ({ className, watch }: { className?: string; watch: Stopwatch | undefined }) => {
  const since = watch?.since ?? null;
  const [now, setNow] = useState<number | null>(null);
  useEffect(() => {
    if (since === null) {
      return;
    }
    const tick = () => {
      setNow(Date.now());
    };
    const first = setTimeout(tick, 0);
    const timer = setInterval(tick, TICK_MS);
    return () => {
      clearTimeout(first);
      clearInterval(timer);
    };
  }, [since]);
  if (!watch || (since === null && watch.elapsed <= 0)) {
    return null;
  }
  const live = since !== null && now !== null ? Math.max(0, now - since) : 0;
  return (
    <span
      className={cn("flex-none text-xs leading-4 text-muted-foreground tabular-nums", className)}
      data-slot="tool-call-duration"
    >
      {formatDuration(watch.elapsed + live)}
    </span>
  );
};

const Shimmer = ({ children, className }: { children: ReactNode; className?: string }) => {
  const reduce = useReducedMotion();
  if (reduce) {
    return <span className={className}>{children}</span>;
  }
  return (
    <motion.span
      animate={{ backgroundPosition: ["100% 0", "-100% 0"] }}
      className={cn(
        "bg-[linear-gradient(90deg,var(--muted-foreground)_35%,var(--card-foreground)_50%,var(--muted-foreground)_65%)] bg-size-[200%_100%] bg-clip-text text-transparent",
        className
      )}
      transition={{
        duration: 1.6,
        ease: "linear",
        repeat: Number.POSITIVE_INFINITY,
      }}
    >
      {children}
    </motion.span>
  );
};

const StatusIcon = ({ status }: { status: ToolCallStatus }) => {
  const reduce = useReducedMotion();
  const meta = STATUS_META[status];
  const spinning = isToolCallActive(status);
  return (
    <span
      className={cn(
        "relative inline-flex size-5 flex-none items-center justify-center rounded-md transition-colors duration-200 ease-out motion-reduce:transition-none",
        meta.well,
        meta.tone
      )}
      data-slot="tool-call-status"
      data-status={status}
    >
      <AnimatePresence initial={false} mode="popLayout">
        <motion.span
          animate={{ filter: "blur(0px)", opacity: 1, scale: 1 }}
          className="absolute inset-0 inline-flex items-center justify-center"
          exit={{ filter: "blur(4px)", opacity: 0, scale: 0.25 }}
          initial={{ filter: "blur(4px)", opacity: 0, scale: 0.25 }}
          key={spinning ? "active" : status}
          transition={reduce ? { duration: 0 } : { bounce: 0, duration: 0.3, type: "spring" }}
        >
          {spinning ? (
            <Spinner size="sm" />
          ) : (
            <ComponentIcon aria-hidden="true" className="size-3" icon={meta.icon} />
          )}
        </motion.span>
      </AnimatePresence>
    </span>
  );
};

const Chevron = ({ open }: { open: boolean }) => (
  <ComponentIcon
    aria-hidden="true"
    className={cn(
      "size-3 flex-none text-muted-foreground transition-transform duration-150 ease-out motion-reduce:transition-none",
      open ? "rotate-0" : "-rotate-90"
    )}
    icon={ArrowDown01Icon}
    strokeWidth={2}
  />
);

const ActionButton = ({
  slot,
  variant,
  onClick,
  children,
}: {
  slot: string;
  variant: "ghost" | "primary";
  onClick: () => void;
  children: string;
}) => (
  <button
    className={cn(
      "relative z-0 inline-flex h-6 flex-none cursor-pointer items-center rounded-sm border-0 px-2.5 text-xs leading-none font-medium transition-transform duration-150 ease-out after:absolute after:inset-x-0 after:-inset-y-2 after:content-[''] focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none active:scale-[0.96] motion-reduce:transition-none ",
      "before:absolute before:inset-0 before:-z-1 before:rounded-sm before:transition-colors before:duration-150 before:ease-out before:content-['']",
      variant === "ghost" && "text-card-foreground before:bg-accent hover:before:bg-foreground/10",
      variant === "primary" &&
        "text-primary-foreground before:bg-primary hover:before:bg-primary/90"
    )}
    data-slot={slot}
    onClick={onClick}
    type="button"
  >
    {children}
  </button>
);

const CopyButton = ({ label, text }: { label: string; text: string }) => {
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(
    () => () => {
      if (timer.current) {
        clearTimeout(timer.current);
      }
    },
    []
  );
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      return;
    }
    setCopied(true);
    if (timer.current) {
      clearTimeout(timer.current);
    }
    timer.current = setTimeout(() => {
      setCopied(false);
    }, COPIED_MS);
  };
  return (
    <>
      <button
        aria-label={`Copy ${label.toLowerCase()}`}
        className="relative inline-flex h-5 flex-none cursor-pointer items-center rounded-md border-0 bg-transparent px-1.5 text-xs leading-none font-medium text-muted-foreground transition-[background-color,color,transform] duration-150 ease-out after:absolute after:-inset-1 after:content-[''] hover:bg-accent hover:text-card-foreground focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none active:scale-[0.96] motion-reduce:transition-none "
        data-slot="tool-call-copy"
        onClick={() => {
          void copy();
        }}
        type="button"
      >
        {copied ? "Copied" : "Copy"}
      </button>
      <span className="sr-only" role="status">
        {copied ? `Copied ${label.toLowerCase()}` : ""}
      </span>
    </>
  );
};

const CodeText = ({ body }: { body: ToolCallBody }) => {
  if (!body.json || body.text.length > HIGHLIGHT_LIMIT) {
    return body.text;
  }
  return tokenizeJson(body.text).map((token) => (
    <span className={TOKEN_CLASS[token.kind]} key={token.offset}>
      {token.text}
    </span>
  ));
};

const ToolCallSection = ({
  body,
  classNames,
  label,
  placeholder,
  tone,
}: {
  body: ToolCallBody;
  classNames?: ToolCallClassNames;
  label: string;
  placeholder?: string;
  tone?: "error";
}) => (
  <div
    className={cn("flex min-w-0 flex-col rounded-md bg-muted ", classNames?.section)}
    data-slot="tool-call-section"
  >
    <div className="flex h-7 items-center justify-between gap-2 pr-1 pl-2">
      <span className="text-xs leading-none font-medium text-muted-foreground">{label}</span>
      {body.text ? <CopyButton label={label} text={body.text} /> : null}
    </div>
    {body.text ? (
      <pre
        className={cn(
          "m-0 max-h-60 overflow-auto px-2 pb-2 font-mono text-xs leading-4 wrap-break-word whitespace-pre-wrap",
          tone === "error" ? "text-(--tool-call-error)" : "text-card-foreground",
          classNames?.code
        )}
        data-slot="tool-call-code"
      >
        <CodeText body={body} />
      </pre>
    ) : (
      <div className="px-2 pb-2 text-xs leading-4 text-muted-foreground">
        {placeholder ? <Shimmer>{placeholder}</Shimmer> : "Nothing returned"}
      </div>
    )}
  </div>
);

const resultSection = (
  call: ToolCall
): { body: ToolCallBody; label: string; placeholder?: string } | null => {
  if (call.status === "error") {
    return {
      body: { json: false, text: call.errorText ?? "The tool call failed." },
      label: "Error",
    };
  }
  if (call.status === "denied") {
    return {
      body: { json: false, text: call.reason ?? "Denied before it ran." },
      label: "Result",
    };
  }
  if (call.status === "approval") {
    return null;
  }
  return {
    body: toolCallBody(call.output),
    label: "Result",
    placeholder: call.status === "done" ? undefined : "Running…",
  };
};

const ToolCallDetail = ({
  call,
  classNames,
  id,
  onApprove,
  onDeny,
}: {
  call: ToolCall;
  classNames?: ToolCallClassNames;
  id: string;
  onApprove?: (call: ToolCall) => void;
  onDeny?: (call: ToolCall) => void;
}) => {
  const reduce = useReducedMotion();
  const result = resultSection(call);
  const decides = call.status === "approval" && (onApprove || onDeny);
  return (
    <motion.div
      animate={{ height: "auto", opacity: 1 }}
      className="overflow-hidden"
      exit={{ height: 0, opacity: 0 }}
      id={id}
      initial={{ height: 0, opacity: 0 }}
      transition={{ duration: reduce ? 0 : 0.2, ease: EASE }}
    >
      <div
        className={cn("flex flex-col gap-1.5 pt-1.5", classNames?.detail)}
        data-slot="tool-call-detail"
      >
        {call.detail ?? (
          <>
            {call.input != null && (
              <ToolCallSection
                body={toolCallBody(call.input)}
                classNames={classNames}
                label="Input"
              />
            )}
            {call.output != null && result && (
              <ToolCallSection
                body={result.body}
                classNames={classNames}
                label={result.label}
                tone={call.status === "error" ? "error" : undefined}
              />
            )}
            {call.errorText && <p className="text-xs text-error">{call.errorText}</p>}
          </>
        )}
        {call.status === "approval" ? (
          <div
            className={cn("flex min-h-6 min-w-0 items-center gap-1.5 p-0.5", classNames?.actions)}
            data-slot="tool-call-approval"
          >
            <span className="min-w-0 flex-1 text-xs leading-4 text-pretty text-muted-foreground">
              {call.reason ?? "Runs once you approve it."}
            </span>
            {decides && onDeny ? (
              <ActionButton
                onClick={() => {
                  onDeny(call);
                }}
                slot="tool-call-deny"
                variant="ghost"
              >
                Deny
              </ActionButton>
            ) : null}
            {decides && onApprove ? (
              <ActionButton
                onClick={() => {
                  onApprove(call);
                }}
                slot="tool-call-approve"
                variant="primary"
              >
                Approve
              </ActionButton>
            ) : null}
          </div>
        ) : null}
      </div>
    </motion.div>
  );
};

const firstLine = (text: string): string => text.trim().split("\n").at(0)?.trim() ?? "";

const rowSummary = (call: ToolCall, summary: ToolCallSummary | undefined): string => {
  if (call.status === "error") {
    return firstLine(call.errorText ?? "") || "Failed";
  }
  if (call.status === "approval") {
    return "Needs approval";
  }
  const custom = typeof summary === "function" ? summary(call) : summary;
  const text = custom ?? toolCallPreview(call.input);
  if (call.status === "denied") {
    return text ? `Denied · ${text}` : "Denied";
  }
  return text;
};

const TOGGLE_CLASS =
  "h-7 min-w-0 cursor-pointer items-center rounded-md border-0 bg-transparent py-0 pr-1.5 pl-1 text-left transition-colors duration-150 ease-out hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring/50  focus-visible:outline-none focus-visible:ring-inset motion-reduce:transition-none";

const ToolCallRow = ({
  call,
  classNames,
  onApprove,
  onDeny,
  onRetry,
  onToggle,
  open,
  summary,
  watch,
}: ToolCallActions & {
  call: ToolCall;
  classNames?: ToolCallClassNames;
  onToggle: () => void;
  open: boolean;
  watch: Stopwatch | undefined;
}) => {
  const detailId = useId();
  const hasDetails = !!(call.detail || call.input != null || call.output != null || call.errorText);
  const active = isToolCallActive(call.status);
  const text = open ? "" : rowSummary(call, summary);
  const summaryClass = cn(
    "min-w-0 truncate text-xs leading-4",
    call.status === "error" ? "text-(--tool-call-error)" : "text-muted-foreground",
    call.status === "approval" && "text-(--tool-call-approval)",
    classNames?.summary
  );
  return (
    <div
      className="flex min-w-0 flex-col"
      data-slot="tool-call"
      data-state={open ? "open" : "closed"}
      data-status={call.status}
    >
      <div
        className={cn(
          "grid min-w-0 grid-cols-[minmax(0,1fr)_auto_auto] items-center",
          classNames?.row
        )}
        data-slot="tool-call-row"
      >
        <button
          aria-controls={open ? detailId : undefined}
          aria-expanded={hasDetails ? open : undefined}
          className={cn(TOGGLE_CLASS, "col-span-3 col-start-1 row-start-1 grid grid-cols-subgrid")}
          data-slot="tool-call-trigger"
          disabled={!hasDetails}
          onClick={onToggle}
          type="button"
        >
          <span className="flex min-w-0 items-center gap-2">
            {call.icon ?? <StatusIcon status={call.status} />}
            <span
              className={cn(
                "min-w-0 flex-1 truncate leading-4",
                call.title ? "text-xs " : "font-mono text-xs",
                call.status === "denied" && "text-muted-foreground line-through",
                classNames?.name
              )}
              data-slot="tool-call-name"
            >
              {displayName(call)}
            </span>
            {active && text ? (
              <Shimmer className={summaryClass}>{text}</Shimmer>
            ) : (
              <span className={summaryClass} data-slot="tool-call-summary">
                {text}
              </span>
            )}
            <span className="sr-only">{STATUS_META[call.status].label}</span>
          </span>
          <span className="col-start-3 flex items-center gap-2 pl-2">
            <Elapsed className={classNames?.duration} watch={watch} />
            {hasDetails && <Chevron open={open} />}
          </span>
        </button>
        {call.status === "error" && onRetry ? (
          <span className="z-1 col-start-2 row-start-1 flex pl-2">
            <ActionButton
              onClick={() => {
                onRetry(call);
              }}
              slot="tool-call-retry"
              variant="ghost"
            >
              Retry
            </ActionButton>
          </span>
        ) : null}
      </div>
      <AnimatePresence initial={false}>
        {open && hasDetails ? (
          <ToolCallDetail
            call={call}
            classNames={classNames}
            id={detailId}
            key="detail"
            onApprove={onApprove}
            onDeny={onDeny}
          />
        ) : null}
      </AnimatePresence>
    </div>
  );
};

const announce = (title: string, detail: string): string =>
  detail ? `${title}, ${detail}` : title;

export const ToolCallCard = ({
  part,
  call: callProp,
  summary,
  defaultOpen,
  open,
  onOpenChange,
  onRetry,
  onApprove,
  onDeny,
  className,
  classNames,
  style,
}: ToolCallCardProps) => {
  const call = part ? toolCallFromPart(part) : callProp!;
  const [chosen, setChosen] = useState(defaultOpen);
  const isOpen = open ?? chosen ?? call.status === "approval";
  const label = STATUS_META[call.status].label.toLowerCase();
  return (
    <section
      aria-label={`${displayName(call)}, ${label}`}
      className={cn(THEME_VARS, ENTER_CLASS, ROOT_CLASS, className, classNames?.root)}
      data-slot="tool-call-card"
      data-status={call.status}
      style={style}
    >
      <ToolCallRow
        call={call}
        classNames={classNames}
        onApprove={onApprove}
        onDeny={onDeny}
        onRetry={onRetry}
        onToggle={() => {
          if (open === undefined) {
            setChosen(!isOpen);
          }
          onOpenChange?.(!isOpen);
        }}
        open={isOpen}
        summary={summary}
        watch={resolveWatch(call)}
      />
      <output aria-live="polite" className="sr-only">
        {announce(displayName(call), label)}
      </output>
    </section>
  );
};

const groupWatch = (calls: readonly ToolCall[]): Stopwatch | undefined => {
  const recorded = calls.every((call) => call.durationMs !== undefined);
  if (!recorded || calls.length === 0) {
    return undefined;
  }
  let elapsed = 0;
  for (const call of calls) {
    elapsed += call.durationMs ?? 0;
  }
  return { elapsed, since: null };
};

export const ToolCallGroup = ({
  parts,
  calls: callsProp,
  summary,
  defaultOpen,
  open,
  onOpenChange,
  onRetry,
  onApprove,
  onDeny,
  className,
  classNames,
  style,
}: ToolCallGroupProps) => {
  const reduce = useReducedMotion();
  const listId = useId();
  const calls = parts?.map((part) => toolCallFromPart(part)) ?? callsProp ?? [];
  const [chosen, setChosen] = useState(defaultOpen);
  const [rows, setRows] = useState<Record<string, boolean>>({});
  const group = toolCallGroupSummary(calls);
  const unfinished = calls.some((call) => call.status !== "done");
  const isOpen = open ?? chosen ?? unfinished;
  const transition = { duration: reduce ? 0 : 0.2, ease: EASE };

  const toggleRow = (call: ToolCall, rowOpen: boolean) => {
    setRows((current) => ({ ...current, [call.id]: !rowOpen }));
    // Reading a call pins the group open, so finishing does not fold it away.
    setChosen((current) => current ?? true);
  };

  return (
    <section
      aria-label={announce(group.title, group.detail)}
      className={cn(THEME_VARS, ENTER_CLASS, ROOT_CLASS, className, classNames?.root)}
      data-slot="tool-call-group"
      data-state={isOpen ? "open" : "closed"}
      data-status={group.status}
      style={style}
    >
      <button
        aria-controls={isOpen ? listId : undefined}
        aria-expanded={isOpen}
        className={cn(TOGGLE_CLASS, "flex flex-none gap-2", classNames?.header)}
        data-slot="tool-call-group-trigger"
        onClick={() => {
          if (open === undefined) {
            setChosen(!isOpen);
          }
          onOpenChange?.(!isOpen);
        }}
        type="button"
      >
        <StatusIcon status={group.status} />
        <span className="flex-none text-xs leading-4 font-medium ">
          {group.status === "running" ? <Shimmer>{group.title}</Shimmer> : group.title}
        </span>
        <span
          className={cn(
            "min-w-0 truncate text-xs leading-4",
            group.status === "error" ? "text-(--tool-call-error)" : "text-muted-foreground"
          )}
          data-slot="tool-call-group-detail"
        >
          {group.status !== "done" ? group.detail : null}
        </span>
        <Elapsed className={classNames?.duration} watch={groupWatch(calls)} />
        <Chevron open={isOpen} />
      </button>
      <AnimatePresence initial={false}>
        {isOpen && calls.length > 0 ? (
          <motion.div
            animate={{ height: "auto", opacity: 1 }}
            className="overflow-hidden"
            exit={{ height: 0, opacity: 0 }}
            id={listId}
            initial={{ height: 0, opacity: 0 }}
            key="list"
            transition={transition}
          >
            <ul
              className={cn(
                "m-0 mt-1.5 flex list-none flex-col gap-px p-0 pt-1.5",
                classNames?.list
              )}
              data-slot="tool-call-group-list"
            >
              <AnimatePresence initial={false}>
                {calls.map((call) => {
                  const rowOpen = rows[call.id] ?? call.status === "approval";
                  return (
                    <motion.li
                      animate={{ height: "auto", opacity: 1 }}
                      className="-mx-0.5 overflow-hidden px-0.5"
                      exit={{ height: 0, opacity: 0 }}
                      initial={{ height: 0, opacity: 0 }}
                      key={call.id}
                      transition={transition}
                    >
                      <ToolCallRow
                        call={call}
                        classNames={classNames}
                        onApprove={onApprove}
                        onDeny={onDeny}
                        onRetry={onRetry}
                        onToggle={() => {
                          toggleRow(call, rowOpen);
                        }}
                        open={rowOpen}
                        summary={summary}
                        watch={resolveWatch(call)}
                      />
                    </motion.li>
                  );
                })}
              </AnimatePresence>
            </ul>
          </motion.div>
        ) : null}
      </AnimatePresence>
      <output aria-live="polite" className="sr-only">
        {announce(group.title, group.detail)}
      </output>
    </section>
  );
};
