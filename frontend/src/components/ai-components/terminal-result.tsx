// Adapted from AI SDK Agents terminal-result; source access recorded in NOTICE.md.
import { useEffect, useLayoutEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";

export type TerminalResultStatus = "pending" | "running" | "success" | "failed" | "stopped";

type TerminalColor = "red" | "green" | "yellow" | "blue" | "magenta" | "cyan" | "gray";
type TerminalStyle = { bold: boolean; color: TerminalColor | null; dim: boolean };
export type TerminalSpan = TerminalStyle & { text: string };

type TerminalResultProps = {
  command: string;
  output?: string;
  status: TerminalResultStatus;
  exitCode?: number | null;
  /** Epoch ms the command started. A running command shows no time without it. */
  startedAt?: number;
  durationMs?: number;
  /** True when lines before `output` were recorded and are not included. */
  truncated?: boolean;
  /** `$` for a shell command; omitted for a named job. */
  prompt?: boolean;
  tailLines?: number;
};

// Folding away one or two lines costs more than it saves.
const FOLD_SLACK = 2;
const RENDER_LIMIT = 500;
const PINNED_SLOP_PX = 16;
const PLAIN: TerminalStyle = { bold: false, color: null, dim: false };
const ESC = String.fromCodePoint(27);
const BEL = String.fromCodePoint(7);
// Colour and cursor codes, window titles, and character-set switches.
const ANSI_PATTERN = new RegExp(
  [
    `${ESC}\\[([0-9;:?]*)([@-~])`,
    `${ESC}\\][^${BEL}${ESC}]*(?:${BEL}|${ESC}\\\\)?`,
    `${ESC}[()][0-9A-B]`,
    `${ESC}[@-Z\\\\^_]`,
  ].join("|"),
  "gu"
);
// Black and white follow the theme, so they stay the default text colour.
const SGR_COLORS: readonly (TerminalColor | null)[] = [
  null,
  "red",
  "green",
  "yellow",
  "blue",
  "magenta",
  "cyan",
  null,
];
const COLOR_CLASS: Record<TerminalColor, string> = {
  blue: "text-(--terminal-blue)",
  cyan: "text-(--terminal-cyan)",
  gray: "text-muted-foreground",
  green: "text-(--terminal-green)",
  magenta: "text-(--terminal-magenta)",
  red: "text-destructive",
  yellow: "text-(--terminal-yellow)",
};

export const stripAnsi = (text: string) => text.replaceAll(ANSI_PATTERN, "");

const applySgrCode = (style: TerminalStyle, code: number): TerminalStyle => {
  if (code === 0) return PLAIN;
  if (code === 1) return { ...style, bold: true };
  if (code === 2) return { ...style, dim: true };
  if (code === 22) return { ...style, bold: false, dim: false };
  if (code === 39) return { ...style, color: null };
  if (code === 90) return { ...style, color: "gray" };
  if (code >= 30 && code <= 37) return { ...style, color: SGR_COLORS[code - 30] ?? null };
  if (code >= 91 && code <= 97) return { ...style, color: SGR_COLORS[code - 90] ?? null };
  return style;
};

const applySgr = (style: TerminalStyle, params: string): TerminalStyle => {
  const codes = params === "" ? [0] : params.split(/[;:]/u).map(Number);
  let next = style;
  let index = 0;
  while (index < codes.length) {
    const code = codes[index] ?? 0;
    if (code === 38 || code === 48) {
      // 256-colour and truecolour carry arguments. Skip them, keep the colour.
      index += codes[index + 1] === 5 ? 3 : 5;
      continue;
    }
    next = applySgrCode(next, code);
    index += 1;
  }
  return next;
};

// Pass the returned style to the next line so a colour that spans lines carries over.
export const parseAnsi = (
  text: string,
  initial: TerminalStyle = PLAIN
): { spans: TerminalSpan[]; style: TerminalStyle } => {
  const spans: TerminalSpan[] = [];
  let style = initial;
  let cursor = 0;
  for (const match of text.matchAll(ANSI_PATTERN)) {
    const start = match.index ?? 0;
    if (start > cursor) spans.push({ ...style, text: text.slice(cursor, start) });
    if (match[2] === "m") style = applySgr(style, match[1] ?? "");
    cursor = start + match[0].length;
  }
  if (cursor < text.length) spans.push({ ...style, text: text.slice(cursor) });
  return { spans, style };
};

// A progress bar redraws its line with `\r`; only what was drawn last is kept.
export const terminalLines = (output: string | undefined): string[] => {
  if (!output) return [];
  const lines = output.split("\n");
  if (lines.at(-1) === "") lines.pop();
  return lines.map((line) =>
    line.includes("\r")
      ? (line
          .split("\r")
          .filter((write) => write !== "")
          .at(-1) ?? "")
      : line
  );
};

// Which lines to draw: the tail when folded, up to the render limit when not.
export const terminalWindow = (total: number, tailLines: number, expanded: boolean) => {
  const tail = Math.max(1, Math.floor(tailLines));
  if (total <= tail + FOLD_SLACK) return { dropped: 0, foldable: false, folded: 0, start: 0 };
  if (expanded) {
    const start = Math.max(0, total - RENDER_LIMIT);
    return { dropped: start, foldable: true, folded: 0, start };
  }
  return { dropped: 0, foldable: true, folded: total - tail, start: total - tail };
};

// `0.4s`, `1.7s`, `12s`, `1m 04s`.
export const formatDuration = (ms: number) => {
  const value = Number.isFinite(ms) ? Math.max(0, ms) : 0;
  if (value < 9950) return `${(value / 1000).toFixed(1)}s`;
  const seconds = Math.round(value / 1000);
  if (seconds < 60) return `${seconds}s`;
  return `${Math.floor(seconds / 60)}m ${String(seconds % 60).padStart(2, "0")}s`;
};

const lineCount = (count: number) =>
  `${count.toLocaleString("en-US")} earlier ${count === 1 ? "line" : "lines"}`;

const SPOKEN: Record<TerminalResultStatus, string> = {
  failed: "failed",
  pending: "waiting to run",
  running: "running",
  stopped: "stopped",
  success: "succeeded",
};

const useElapsed = (running: boolean, startedAt?: number, durationMs?: number) => {
  const [now, setNow] = useState<number | null>(null);
  useEffect(() => {
    if (!running || startedAt === undefined) return;
    const tick = () => setNow(Date.now());
    const first = setTimeout(tick, 0);
    const timer = setInterval(tick, 100);
    return () => {
      clearTimeout(first);
      clearInterval(timer);
    };
  }, [running, startedAt]);
  if (durationMs !== undefined) return durationMs;
  if (!running || startedAt === undefined || now === null) return null;
  return Math.max(0, now - startedAt);
};

const BAR = "flex min-h-5 w-full items-center justify-center text-xs text-muted-foreground";

const TerminalBody = ({
  lines,
  status,
  tailLines,
  truncated,
  scrollable = false,
  label = "Execution output",
}: {
  lines: readonly string[];
  status: TerminalResultStatus;
  tailLines: number;
  truncated: boolean;
  scrollable?: boolean;
  label?: string;
}) => {
  const [expanded, setExpanded] = useState(false);
  const scroller = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const shown = terminalWindow(lines.length, tailLines, expanded || scrollable);
  // The newest line stays in view while output arrives, unless the reader scrolled up.
  // biome-ignore lint/correctness/useExhaustiveDependencies: re-pin when lines arrive or the fold changes.
  useLayoutEffect(() => {
    const element = scroller.current;
    if (element && pinned.current) element.scrollTop = element.scrollHeight;
  }, [expanded, lines]);
  const visible: TerminalSpan[][] = [];
  let style = PLAIN;
  for (const line of lines.slice(shown.start)) {
    const parsed = parseAnsi(line, style);
    style = parsed.style;
    visible.push(parsed.spans);
  }
  const unshown = shown.dropped > 0 || (truncated && shown.folded === 0);
  return (
    <div
      aria-label={label}
      className="w-full min-w-0 overflow-hidden rounded-sm border border-border bg-background font-mono text-xs leading-4 text-foreground/80"
      data-slot="terminal-result-body"
      role="log"
    >
      {!scrollable && shown.foldable && (
        <button
          aria-expanded={expanded}
          className={cn(
            BAR,
            "cursor-pointer underline decoration-transparent underline-offset-2 outline-none hover:bg-foreground/6 hover:text-foreground hover:decoration-current focus-visible:ring-1 focus-visible:ring-ring focus-visible:ring-inset"
          )}
          onClick={() => {
            pinned.current = true;
            setExpanded((current) => !current);
          }}
          type="button"
        >
          {shown.folded === 0 ? "Show less" : lineCount(shown.folded)}
        </button>
      )}
      <div
        className={cn(
          "overflow-x-auto",
          scrollable
            ? "max-h-64 space-y-1 overflow-y-auto py-2 leading-6"
            : cn(
                "pb-1",
                shown.foldable ? "pt-px" : "pt-1",
                expanded ? "max-h-80 overflow-y-auto" : "overflow-y-hidden"
              )
        )}
        onScroll={(event) => {
          const element = event.currentTarget;
          pinned.current =
            element.scrollHeight - element.scrollTop - element.clientHeight < PINNED_SLOP_PX;
        }}
        ref={scroller}
      >
        {unshown && (
          <p className={cn(BAR, "px-2 text-center font-sans")}>
            {truncated ? "Earlier output not shown" : `${lineCount(shown.dropped)} not shown`}
          </p>
        )}
        {visible.length === 0 ? (
          <p className="px-2 font-sans text-xs text-muted-foreground">
            {status === "running" ? "Waiting for output…" : "No output"}
          </p>
        ) : (
          visible.map((spans, index) => (
            <div
              className="min-h-4 px-2 wrap-anywhere whitespace-pre-wrap"
              // Lines only append, so the absolute line number is stable.
              key={shown.start + index}
            >
              {spans.map((span, position) => (
                <span
                  className={cn(
                    span.color && COLOR_CLASS[span.color],
                    span.bold && "font-semibold",
                    span.dim && "opacity-60"
                  )}
                  key={position}
                >
                  {span.text}
                </span>
              ))}
            </div>
          ))
        )}
      </div>
    </div>
  );
};

export const TerminalOutput = ({
  label,
  output,
  status,
  truncated = false,
}: {
  output?: string;
  label?: string;
  status: TerminalResultStatus;
  truncated?: boolean;
}) => (
  <TerminalBody
    label={label}
    lines={terminalLines(output)}
    scrollable
    status={status}
    tailLines={10}
    truncated={truncated}
  />
);

export const TerminalResult = ({
  command,
  output,
  status,
  exitCode,
  startedAt,
  durationMs,
  truncated = false,
  prompt = false,
  tailLines = 10,
}: TerminalResultProps) => {
  const running = status === "running";
  const hasBody = Boolean(output) || status !== "pending";
  const [chosenOpen, setChosenOpen] = useState<boolean | undefined>();
  const [copied, setCopied] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);
  const elapsed = useElapsed(running, startedAt, durationMs);
  const lines = terminalLines(output);
  // A run that passed folds to its row; one still going, or that failed, shows its output.
  const open = hasBody && (chosenOpen ?? status !== "success");
  const label = command.trim().split("\n")[0] ?? "";

  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), 1600);
    return () => clearTimeout(timer);
  }, [copied]);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(lines.length ? lines.map(stripAnsi).join("\n") : command);
      setCopied(true);
      setCopyFailed(false);
    } catch {
      setCopyFailed(true);
    }
  };

  const commandLine = (
    <span className="flex min-w-0 items-center gap-1.5 font-mono text-xs leading-5">
      {prompt && (
        <span aria-hidden className="text-muted-foreground select-none">
          $
        </span>
      )}
      <code className="min-w-0 flex-1 truncate font-medium" title={command}>
        {label}
      </code>
    </span>
  );

  return (
    <section
      aria-label={`${label}, ${SPOKEN[status]}`}
      className="fade-in-0 slide-in-from-bottom-2 flex w-full min-w-0 animate-in flex-col rounded-md border border-border bg-card p-2 text-foreground duration-300 ease-out motion-reduce:animate-none"
      data-slot="terminal-result"
      data-status={status}
    >
      <Collapsible
        className="flex w-full min-w-0 flex-col"
        onOpenChange={setChosenOpen}
        open={open}
      >
        <div className="flex min-h-6 w-full min-w-0 items-center gap-1.5">
          {hasBody ? (
            <CollapsibleTrigger className="flex min-w-0 flex-1 items-center gap-1.5 rounded-sm text-left outline-none focus-visible:ring-1 focus-visible:ring-ring">
              <Icon.chevronDown
                aria-hidden
                className={cn(
                  "size-3 shrink-0 text-muted-foreground transition-transform duration-150 ease-out motion-reduce:transition-none",
                  !open && "-rotate-90"
                )}
              />
              {commandLine}
            </CollapsibleTrigger>
          ) : (
            <div className="flex min-w-0 flex-1 items-center pl-4.5">{commandLine}</div>
          )}
          <span className="inline-flex shrink-0 items-center gap-1.5 px-1 text-xs leading-none tabular-nums">
            {status === "pending" && <span className="text-muted-foreground">Waiting</span>}
            {running && <Spinner className="size-2.5 text-muted-foreground" size="sm" />}
            {status === "failed" && (
              <span className="font-medium text-destructive">
                {typeof exitCode === "number" ? `Exit ${exitCode}` : "Failed"}
              </span>
            )}
            {status === "stopped" && <span className="text-muted-foreground">Stopped</span>}
            {status === "success" && elapsed === null && (
              <span className="text-muted-foreground">Done</span>
            )}
            {elapsed !== null && (
              <span className="text-muted-foreground">{formatDuration(elapsed)}</span>
            )}
          </span>
          {hasBody && (
            <Button
              aria-label={copied ? "Copied output" : "Copy output"}
              onClick={() => void handleCopy()}
              size="icon-xs"
              type="button"
              variant="ghost"
            >
              {copied ? <Icon.success /> : <Icon.copy />}
            </Button>
          )}
        </div>
        <CollapsibleContent className="mt-2 w-full min-w-0">
          <TerminalBody lines={lines} status={status} tailLines={tailLines} truncated={truncated} />
        </CollapsibleContent>
      </Collapsible>
      {copyFailed && (
        <p className="mt-1 text-xs text-destructive" role="alert">
          Output could not be copied
        </p>
      )}
      <output aria-live="polite" className="sr-only">
        {copied ? "Copied output" : ""}
      </output>
    </section>
  );
};
