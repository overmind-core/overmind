// Adapted from AI SDK Agents terminal-result; see NOTICE.md.
import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";

const colors = [
  "text-muted-foreground",
  "text-destructive",
  "text-success",
  "text-warning",
  "text-info",
  "text-cat-6",
  "text-cat-5",
  "text-foreground",
];

export function terminalSegments(output: string) {
  const escapeCode = String.fromCharCode(27);
  const text = output
    .split("\n")
    .map((line) => line.split("\r").at(-1) ?? "")
    .join("\n");
  const pieces = text.split(new RegExp(`(${escapeCode}\\[[0-9;]*[A-Za-z])`, "g"));
  let tone = "",
    bold = false,
    dim = false;
  return pieces.flatMap((part) => {
    if (part.startsWith(escapeCode)) {
      if (part.endsWith("m"))
        for (
          let index = 0, codes = (part.slice(2, -1) || "0").split(";").map(Number);
          index < codes.length;
          index++
        ) {
          const code = codes[index];
          if (code === 38 || code === 48) {
            index += codes[index + 1] === 2 ? 4 : codes[index + 1] === 5 ? 2 : 0;
            continue;
          }
          if (code === 0) {
            tone = "";
            bold = false;
            dim = false;
          }
          if (code === 1) bold = true;
          if (code === 2) dim = true;
          if (code === 22) {
            bold = false;
            dim = false;
          }
          if (code === 39) tone = "";
          if (code >= 30 && code <= 37) tone = colors[code - 30];
          if (code >= 90 && code <= 97) tone = colors[code - 90];
        }
      return [];
    }
    return [{ className: cn(tone, bold && "font-bold", dim && "opacity-60"), text: part }];
  });
}

export function TerminalResult({
  command,
  output,
  state,
  durationMs,
}: {
  command: string;
  output: string;
  state: string;
  durationMs?: number;
}) {
  const failed = ["failed", "error", "cancelled"].includes(state);
  const running = ["running", "waiting", "pending", "preparing"].includes(state);
  const [open, setOpen] = useState(failed || running);
  const [all, setAll] = useState(false);
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState("");
  const scroll = useRef<HTMLPreElement>(null);
  const pinned = useRef(true);
  useEffect(() => {
    if (failed) setOpen(true);
  }, [failed]);
  useEffect(() => {
    if (pinned.current && scroll.current && open && output)
      scroll.current.scrollTop = scroll.current.scrollHeight;
  }, [output, open]);
  useEffect(() => {
    if (copied) {
      const timer = setTimeout(() => setCopied(false), 1600);
      return () => clearTimeout(timer);
    }
  }, [copied]);
  const lines = output.split("\n");
  const shown = all ? lines.slice(-500) : lines.length > 12 ? lines.slice(-10) : lines;
  return (
    <section
      aria-label={command}
      className="flex min-w-0 flex-col gap-2 rounded-md border border-border bg-card p-2 animate-in fade-in-0 slide-in-from-bottom-2 duration-300 motion-reduce:animate-none"
    >
      <div className="flex min-h-6 items-center gap-1.5 text-xs">
        <button
          aria-expanded={open}
          className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
          onClick={() => setOpen(!open)}
          type="button"
        >
          <Icon.chevronDown
            className={cn(
              "size-3 transition-transform duration-150 motion-reduce:transition-none",
              !open && "-rotate-90"
            )}
          />
          <span className="text-muted-foreground">$</span>
          <span className="truncate">{command}</span>
        </button>
        {running ? (
          <Spinner className="size-3" size="sm" />
        ) : failed ? (
          <Icon.close className="size-3 text-destructive" />
        ) : ["completed", "succeeded"].includes(state) ? (
          <Icon.success className="size-3 text-success" />
        ) : (
          <Icon.job className="size-3 text-muted-foreground" />
        )}
        <span className="text-muted-foreground">{state}</span>
        {durationMs != null && (
          <span className="tabular-nums text-muted-foreground">
            {(durationMs / 1000).toFixed(1)}s
          </span>
        )}
        <Button
          aria-label="Copy full output"
          disabled={!output}
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(output);
              setCopied(true);
              setCopyError("");
            } catch {
              setCopyError("Output could not be copied");
            }
          }}
          size="icon-xs"
          variant="ghost"
        >
          {copied ? <Icon.success /> : <Icon.copy />}
        </Button>
      </div>
      <div
        aria-hidden={!open}
        className={cn(
          "grid transition-[grid-template-rows,opacity] duration-200 ease-[cubic-bezier(0.25,1,0.5,1)] motion-reduce:transition-none",
          open ? "grid-rows-[1fr] opacity-100" : "grid-rows-[0fr] opacity-0"
        )}
        inert={!open}
      >
        <div className="min-h-0 overflow-hidden">
          {lines.length > 12 && (
            <Button className="mb-1 w-full" onClick={() => setAll(!all)} size="xs" variant="ghost">
              {all ? "Show last 10 lines" : `Show ${Math.min(500, lines.length)} lines`}
            </Button>
          )}
          <pre
            className="max-h-72 overflow-auto scroll-fade-y rounded-sm bg-background p-2 font-mono text-xs leading-5"
            onScroll={() => {
              const element = scroll.current;
              if (element)
                pinned.current =
                  element.scrollHeight - element.scrollTop - element.clientHeight < 16;
            }}
            ref={scroll}
          >
            {output
              ? terminalSegments(shown.join("\n")).map((part, index) => (
                  <span className={part.className} key={index}>
                    {part.text}
                  </span>
                ))
              : "No output recorded."}
          </pre>
          {all && lines.length > 500 && (
            <p className="mt-1 text-xs text-muted-foreground">
              Last 500 of {lines.length} lines. Copy includes all output.
            </p>
          )}
        </div>
      </div>
      {copyError && (
        <p className="text-xs text-destructive" role="alert">
          {copyError}
        </p>
      )}
    </section>
  );
}
