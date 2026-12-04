import { type ReactNode, useState } from "react";

import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { ScriptCode } from "@/components/datasets/notebook/script-code";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Icon } from "@/components/ui/icons";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import type { AssistantEvent, ToolCall } from "./types";

type Result = Extract<AssistantEvent, { kind: "tool_result" }>["payload"];
export type CallState = "Running" | "Done" | "Failed" | "Interrupted";

export interface Step {
  call: ToolCall;
  state: CallState;
  result?: Result;
}

const EASE = [0.4, 0, 0.2, 1] as const;

const STEP_LABELS: Record<string, string> = {
  open_toolset: "Opening more tools",
  present: "Showing the result",
  run_pipeline: "Running the transformation",
  run_python: "Running Python",
  stage_dataset: "Loading a dataset version",
};

function argumentsOf(call: ToolCall): Record<string, unknown> {
  try {
    const parsed = JSON.parse(call.raw);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

/** What a call does, in the words the model wrote for the reader. */
export function stepLabel(call: ToolCall): string {
  const { summary } = argumentsOf(call);
  if (typeof summary === "string" && summary.trim()) return summary.trim();
  const name = call.name.replaceAll("_", " ");
  return STEP_LABELS[call.name] ?? name.charAt(0).toUpperCase() + name.slice(1);
}

function errorOf(result: Result | undefined): string {
  if (!result || result.ok) return "";
  const error = (result.content as { error?: unknown } | null)?.error;
  if (typeof error === "string") return error;
  if (error && typeof error === "object" && "message" in error) return String(error.message);
  return "The call failed.";
}

const toolIcon = (name: string) =>
  name === "run_python" ? Icon.python : name === "present" ? Icon.chart : Icon.terminal;

/** The eye blinks while the reply is being written. */
function Eye({ blinking }: { blinking: boolean }) {
  return (
    <img
      alt=""
      className="thinking-eye size-4 object-contain"
      height={16}
      src={blinking ? "/thinking-eye.gif" : "/favicon.png"}
      width={16}
    />
  );
}

/** A label that rolls to its next text. */
function Rolling({ label, shimmer }: { label: string; shimmer: boolean }) {
  const reduce = useReducedMotion();
  return (
    <span className="relative inline-flex min-w-0">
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
}

/** What a call shows when opened: its code, its output and why it failed. */
function detailsOf({ call, result }: Step) {
  const python = call.name === "run_python";
  const { summary: _summary, ...args } = argumentsOf(call);
  const code = python ? String(args.code ?? "") : JSON.stringify(args, null, 2);
  return {
    // A presented result shows itself.
    code: call.name !== "present" && code.trim() !== "{}" ? code : "",
    failure: errorOf(result),
    output: python ? String((result?.content as { output?: string })?.output ?? "") : "",
    python,
  };
}

function StepBody({ step }: { step: Step }) {
  const { code, failure, output, python } = detailsOf(step);
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      {code && <ScriptCode kind={python ? "python" : "shell"} source={code} />}
      {output && (
        <pre className="max-h-64 overflow-auto rounded-sm bg-wash-raised p-2 text-xs leading-relaxed">
          {output}
        </pre>
      )}
      {failure && (
        <p
          className={cn(
            "text-xs break-words whitespace-pre-wrap",
            step.state === "Interrupted" ? "text-muted-foreground" : "text-destructive"
          )}
        >
          {failure}
        </p>
      )}
    </div>
  );
}

function StepRow({ step, first, last }: { step: Step; first: boolean; last: boolean }) {
  const reduce = useReducedMotion();
  const Glyph = toolIcon(step.call.name);
  const details = detailsOf(step);
  const hasBody = !!(details.code || details.output || details.failure);
  const running = step.state === "Running";
  const failed = step.state === "Failed";
  const title = (
    <>
      <span
        className={cn("min-w-0 flex-1 break-words", running && "status-shimmer")}
        title={step.call.name}
      >
        {stepLabel(step.call)}
      </span>
      {step.state !== "Done" && (
        <span className="shrink-0 text-muted-foreground">
          {step.state === "Interrupted" ? "Stopped" : step.state}
        </span>
      )}
    </>
  );
  const row = "flex min-h-6 w-full items-center gap-2 text-xs leading-5 text-card-foreground";
  return (
    <motion.li
      animate={{
        filter: "blur(0px)",
        height: "auto",
        opacity: 1,
        transitionEnd: { overflow: "visible" },
      }}
      className="relative"
      data-state={step.state}
      initial={{ filter: "blur(4px)", height: 0, opacity: 0, overflow: "hidden" }}
      transition={{ duration: reduce ? 0 : 0.3, ease: EASE }}
    >
      <div className="flex min-w-0 gap-2">
        <span className="flex w-6 flex-none flex-col items-center">
          <span
            aria-hidden
            className={cn("h-[3px] w-px shrink-0 bg-foreground/12", first && "invisible")}
          />
          <span className="relative flex size-5 items-center justify-center rounded-sm bg-wash-raised text-muted-foreground">
            <Glyph aria-hidden className="size-3.5" />
            {(running || failed) && (
              <span className="absolute -right-1 -bottom-1 inline-flex size-3.5 items-center justify-center rounded-xs bg-card">
                {running ? (
                  <Spinner size="sm" />
                ) : (
                  <Icon.warning aria-hidden className="size-3.5 text-destructive" />
                )}
              </span>
            )}
          </span>
          {!last && <span aria-hidden className="w-px flex-1 bg-foreground/12" />}
        </span>
        <div className={cn("flex min-w-0 flex-1 flex-col gap-1.5", !last && "pb-2.5")}>
          {hasBody ? (
            <Collapsible defaultOpen={running || failed}>
              <CollapsibleTrigger
                className={cn(
                  row,
                  "group rounded-sm text-left hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring"
                )}
              >
                {title}
                <Icon.chevronDown
                  aria-hidden
                  className="size-3 shrink-0 -rotate-90 text-muted-foreground transition-transform group-data-[state=open]:rotate-0 motion-reduce:transition-none"
                />
              </CollapsibleTrigger>
              <CollapsibleContent className="pt-1.5">
                <StepBody step={step} />
              </CollapsibleContent>
            </Collapsible>
          ) : (
            <div className={row}>{title}</div>
          )}
        </div>
      </div>
    </motion.li>
  );
}

/** A reply's work as one disclosure: the header names what happens now, or what was done,
 *  and opens the list of calls. */
export function ReplyActivity({
  steps,
  working,
  label,
}: {
  steps: Step[];
  /** The reply is being written. */
  working: boolean;
  /** What the reply does now, when it says. */
  label?: string;
}): ReactNode {
  const reduce = useReducedMotion();
  const [open, setOpen] = useState<boolean>();
  const running = steps.find((step) => step.state === "Running");
  const failed = steps.filter((step) => step.state === "Failed").length;
  const busy = working || !!running;
  const heading = busy
    ? (label ?? (running ? "Running tools" : "Thinking"))
    : `Ran ${steps.length} ${steps.length === 1 ? "tool" : "tools"}${failed ? ` · ${failed} failed` : ""}`;
  const shown = open ?? (busy || steps.at(-1)?.state === "Failed");
  const RunningGlyph = running ? toolIcon(running.call.name) : null;
  return (
    <section
      aria-label="Assistant activity"
      className="flex w-full max-w-full min-w-0 animate-in flex-col text-card-foreground duration-300 ease-out fade-in-0 slide-in-from-bottom-2 fill-mode-both motion-reduce:animate-none"
      data-status={busy ? "working" : failed ? "error" : "settled"}
    >
      <button
        aria-expanded={steps.length ? shown : undefined}
        className={cn(
          "relative flex h-6 w-fit max-w-full min-w-0 items-center gap-2 rounded-md text-left after:absolute after:-inset-1.5 focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none",
          steps.length ? "cursor-pointer" : "cursor-default"
        )}
        disabled={!steps.length}
        onClick={() => setOpen(!shown)}
        type="button"
      >
        <span className="inline-flex size-6 flex-none items-center justify-center rounded-md bg-muted">
          {RunningGlyph ? (
            <RunningGlyph aria-hidden className="size-4" />
          ) : (
            <Eye blinking={busy && !reduce} />
          )}
        </span>
        <output aria-live="polite" className="flex min-w-0 flex-1 text-xs leading-5 font-medium">
          <Rolling label={heading} shimmer={busy} />
        </output>
        {steps.length > 0 && (
          <Icon.chevronDown
            aria-hidden
            className={cn(
              "size-3 flex-none text-muted-foreground transition-transform duration-150 ease-out motion-reduce:transition-none",
              shown ? "rotate-0" : "-rotate-90"
            )}
          />
        )}
      </button>
      <AnimatePresence initial={false}>
        {shown && steps.length > 0 && (
          <motion.div
            animate={{ height: "auto", opacity: 1 }}
            className="overflow-hidden"
            exit={{ height: 0, opacity: 0 }}
            initial={{ height: 0, opacity: 0 }}
            transition={{ duration: reduce ? 0 : 0.25, ease: EASE }}
          >
            <ul className="m-0 flex list-none flex-col p-0 pt-2">
              {steps.map((step, index) => (
                <StepRow
                  first={index === 0}
                  key={step.call.id}
                  last={index === steps.length - 1}
                  step={step}
                />
              ))}
            </ul>
          </motion.div>
        )}
      </AnimatePresence>
    </section>
  );
}
