import { type ReactNode, useMemo } from "react";

import { useRouter } from "@tanstack/react-router";

import { useCopy } from "@/components/ui/block-actions";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { MarkdownContent } from "@/components/ui/markdown";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { Cell } from "@/openapi";
import { AssistantResult, type ResultActions } from "./assistant-result";
import { ChatThread, type ChatTurn, UserBubble } from "./chat-thread";
import { type CallState, ReplyActivity, type Step, stepLabel } from "./reply-activity";
import { quoteReply, SelectionActions } from "./selection-actions";
import type { AssistantEvent, Draft, Presentation } from "./types";

export { stepLabel };

type Status = Extract<AssistantEvent, { kind: "status" }>["payload"];

type Segment =
  | { kind: "text"; key: string; text: string }
  | { kind: "tools"; key: string; steps: Step[] }
  | { kind: "result"; key: string; call: string; presentation: Presentation }
  | { kind: "status"; key: string; status: Status }
  | { kind: "note"; key: string; text: string };

type Turn =
  | { kind: "user"; event: Extract<AssistantEvent, { kind: "user" }> }
  | { kind: "run"; key: number; segments: Segment[] };

/** A run is everything the assistant did between two user messages. Tool calls of
 *  consecutive replies form one group until text or a result separates them. A call with
 *  no result is running only while it is the thread's newest work; otherwise it was
 *  abandoned. */
export function turnsOf(events: AssistantEvent[], active: boolean): Turn[] {
  const turns: Turn[] = [];
  const results = new Map<string, Extract<AssistantEvent, { kind: "tool_result" }>>();
  for (const event of events)
    if (event.kind === "tool_result") results.set(event.payload.call, event);
  const lastReply = [...events].reverse().find((event) => event.kind === "assistant");
  const closed = events.at(-1)?.kind === "status" || events.at(-1)?.kind === "user";
  for (const event of events) {
    if (event.kind === "user") {
      turns.push({ event, kind: "user" });
      continue;
    }
    if (event.kind === "tool_result") continue;
    let run = turns.at(-1);
    if (run?.kind !== "run") {
      run = { key: event.sequence, kind: "run", segments: [] };
      turns.push(run);
    }
    const { segments } = run;
    const key = String(event.sequence);
    if (event.kind === "status") {
      segments.push({ key, kind: "status", status: event.payload });
      continue;
    }
    if (event.kind === "summary") {
      segments.push({ key, kind: "note", text: "Earlier conversation summarized" });
      continue;
    }
    if (event.payload.text) segments.push({ key, kind: "text", text: event.payload.text });
    for (const call of event.payload.calls) {
      const answer = results.get(call.id);
      const result = answer?.payload;
      const state: CallState = result
        ? result.ok
          ? "Done"
          : "Failed"
        : active && event === lastReply && !closed
          ? "Running"
          : "Interrupted";
      const group = segments.at(-1);
      // What a call presented is on screen: a step that says so adds nothing.
      const shown = call.name === "present" && state === "Done" && !!answer?.presentation;
      if (!shown && group?.kind === "tools") group.steps.push({ call, result, state });
      else if (!shown)
        segments.push({ key: call.id, kind: "tools", steps: [{ call, result, state }] });
      if (answer?.presentation)
        segments.push({
          call: call.id,
          key: `${call.id}:result`,
          kind: "result",
          presentation: answer.presentation,
        });
    }
  }
  return turns;
}

/** The label of the call the run works on now, if it works on one. */
export function runningLabel(events: AssistantEvent[]): string | null {
  const answered = new Set<string>();
  for (let index = events.length - 1; index >= 0; index--) {
    const event = events[index];
    if (event.kind === "tool_result") answered.add(event.payload.call);
    else if (event.kind === "assistant") {
      const open = event.payload.calls.find((call) => !answered.has(call.id));
      return open ? stepLabel(open) : null;
    } else return null;
  }
  return null;
}

// A mention the composer wrote as a markdown link to a Console page or a canvas node.
const MENTION = /\[((?:[^\]\\]|\\.)+)\]\(((?:\/|#node=)[^\s)]*)\)/g;

/** A message's text with each mention shown as a link to the record it names. */
export function MentionText({ text, onNode }: { text: string; onNode?: (id: string) => void }) {
  const router = useRouter();
  const parts: ReactNode[] = [];
  let at = 0;
  for (const match of text.matchAll(MENTION)) {
    parts.push(text.slice(at, match.index));
    parts.push(
      <a
        className="text-info underline-offset-2 hover:underline"
        href={match[2]}
        key={match.index}
        onClick={(event) => {
          const node = match[2].startsWith("#node=")
            ? decodeURIComponent(match[2].slice("#node=".length))
            : null;
          if (node === null && (event.metaKey || event.ctrlKey || event.shiftKey)) return;
          event.preventDefault();
          if (node === null) router.history.push(match[2]);
          else onNode?.(node);
        }}
      >
        {match[1].replace(/\\(.)/g, "$1")}
      </a>
    );
    at = (match.index ?? 0) + match[0].length;
  }
  parts.push(text.slice(at));
  return <>{parts}</>;
}

const STOPPED: Partial<Record<Status["state"], string>> = {
  failed: "Response interrupted",
  interrupted: "Response interrupted",
  stopped: "Response stopped",
};

/** Why a reply ended early. */
function InterruptedReply({ status }: { status: Status }) {
  const label = STOPPED[status.state];
  if (!label) return <p className="text-xs text-muted-foreground">{status.detail}</p>;
  return (
    <div className="min-w-0 space-y-1 text-xs" data-slot="interrupted-reply">
      <output aria-live="polite" className="flex items-center gap-2 text-muted-foreground">
        <Icon.warning aria-hidden className="size-3.5" />
        {label}
      </output>
      {status.state === "failed" && status.detail && (
        <p className="break-words whitespace-pre-wrap text-error">{status.detail}</p>
      )}
    </div>
  );
}

function MessageActions({ text, onQuote }: { text: string; onQuote?: () => void }) {
  const { copied, copy } = useCopy(text);
  return (
    <div
      aria-label="Message actions"
      className="mt-2 flex items-center gap-0.5 text-muted-foreground"
      role="group"
    >
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            aria-label={copied ? "Copied" : "Copy response"}
            onClick={copy}
            size="icon-xs"
            variant="ghost"
          >
            {copied ? <Icon.success className="text-success" /> : <Icon.copy />}
          </Button>
        </TooltipTrigger>
        <TooltipContent>{copied ? "Copied" : "Copy response"}</TooltipContent>
      </Tooltip>
      {onQuote && (
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              aria-label="Quote in follow-up"
              onClick={onQuote}
              size="icon-xs"
              variant="ghost"
            >
              <Icon.session />
            </Button>
          </TooltipTrigger>
          <TooltipContent>Quote in follow-up</TooltipContent>
        </Tooltip>
      )}
    </div>
  );
}

function RunTurn({
  segments,
  last,
  actions,
  onDraft,
}: {
  segments: Segment[];
  /** The newest turn of a working thread. */
  last: boolean;
  actions: ResultActions;
  onDraft?: (text: string) => void;
}) {
  const text = segments
    .flatMap((segment) => (segment.kind === "text" ? [segment.text] : []))
    .join("\n\n");
  return (
    <article aria-label="Overmind response" className="min-w-0" data-role="assistant">
      <div className="flex min-w-0 flex-col gap-3">
        {segments.map((segment) =>
          segment.kind === "text" ? (
            <MarkdownContent chat className="break-words" key={segment.key}>
              {segment.text}
            </MarkdownContent>
          ) : segment.kind === "tools" ? (
            <ReplyActivity
              key={segment.key}
              steps={segment.steps}
              working={last && segment === segments.at(-1)}
            />
          ) : segment.kind === "result" ? (
            <AssistantResult
              actions={actions}
              call={segment.call}
              key={segment.key}
              presentation={segment.presentation}
            />
          ) : segment.kind === "note" ? (
            <p className="text-xs text-muted-foreground" key={segment.key}>
              {segment.text}
            </p>
          ) : (
            <InterruptedReply key={segment.key} status={segment.status} />
          )
        )}
      </div>
      {text && !last && (
        <MessageActions onQuote={onDraft && (() => onDraft(quoteReply(text)))} text={text} />
      )}
    </article>
  );
}

function UserTurn({
  event,
  teammates,
  cells,
  actions,
  onSelectCell,
  onNode,
}: {
  event: Extract<AssistantEvent, { kind: "user" }>;
  teammates: ReadonlyMap<number, string>;
  cells: Cell[];
  actions: ResultActions;
  onSelectCell: (id: string) => void;
  onNode?: (id: string) => void;
}) {
  const { payload } = event;
  if (payload.origin && payload.origin !== "user")
    return (
      <article
        aria-label={payload.origin === "run" ? "Run notice" : "Trigger notice"}
        className="flex min-w-0 gap-2 text-xs text-muted-foreground"
        data-role="notice"
      >
        <Icon.info className="mt-0.5 size-3.5 shrink-0" />
        <p className="min-w-0 whitespace-pre-wrap">{payload.text}</p>
      </article>
    );
  const author = teammates.get(payload.user);
  return (
    <article
      aria-label={author ? `Message from ${author}` : "Your message"}
      className="min-w-0"
      data-role="user"
    >
      <UserBubble author={author}>
        <p className="chat-user-text">
          <MentionText onNode={onNode} text={payload.text} />
        </p>
      </UserBubble>
      {payload.cells.length > 0 && (
        <div className="mt-2 flex flex-wrap justify-end gap-1">
          {payload.cells.map((id) => {
            const cell = cells.find((item) => item.id === id);
            const named = payload.datasets?.[id];
            const label = cell?.title ?? named?.name;
            return (
              <Button
                aria-label={`Show ${label ?? "dataset"} cell`}
                className="max-w-full"
                disabled={!label}
                key={id}
                onClick={() =>
                  cell || !named ? onSelectCell(id) : actions.onCell(id, named.dataset)
                }
                size="xs"
                variant="secondary"
              >
                <Icon.dataset className="text-cat-2" />
                <span className="truncate">{label ?? "Dataset version"}</span>
              </Button>
            );
          })}
        </div>
      )}
    </article>
  );
}

/** The reply being written: its text so far, and what it does now. */
function DraftReply({ draft }: { draft: Draft }) {
  return (
    <article aria-label="Overmind response" className="min-w-0" data-role="assistant">
      <div className="flex min-w-0 flex-col gap-3">
        {draft.text && (
          <MarkdownContent chat className="break-words">
            {draft.text}
          </MarkdownContent>
        )}
        {(draft.steps.length > 0 || !draft.text) && (
          <ReplyActivity label={draft.steps.at(-1) || undefined} steps={[]} working />
        )}
      </div>
    </article>
  );
}

export function AssistantTranscript({
  events,
  draft,
  sent,
  active,
  activity,
  cells,
  teammates,
  actions,
  onSelectCell,
  onDraft,
  onNode,
}: {
  events: AssistantEvent[];
  /** Other members who wrote here, by user id. */
  teammates: ReadonlyMap<number, string>;
  draft: Draft | null;
  /** How many messages this reader sent from this page. */
  sent: number;
  active: boolean;
  /** Shown while the run works and nothing else on screen says so. */
  activity?: string;
  cells: Cell[];
  actions: ResultActions;
  onSelectCell: (id: string) => void;
  /** Puts text into the composer's draft. */
  onDraft?: (text: string) => void;
  /** Shows a mentioned canvas node. */
  onNode?: (id: string) => void;
}) {
  const turns = useMemo(() => turnsOf(events, active), [events, active]);
  const chat: ChatTurn[] = [];
  for (const turn of turns) {
    const opens = turn.kind === "user";
    if (opens || !chat.length)
      chat.push({
        children: [],
        key: String(turn.kind === "user" ? turn.event.sequence : turn.key),
        sent: opens && (turn.event.payload.origin ?? "user") === "user",
      });
    const content =
      turn.kind === "user" ? (
        <UserTurn
          actions={actions}
          cells={cells}
          event={turn.event}
          key={turn.event.sequence}
          onNode={onNode}
          onSelectCell={onSelectCell}
          teammates={teammates}
        />
      ) : (
        <RunTurn
          actions={actions}
          key={turn.key}
          last={turn === turns.at(-1) && active}
          onDraft={onDraft}
          segments={turn.segments}
        />
      );
    (chat.at(-1)!.children as ReactNode[]).push(content);
  }
  const working = (() => {
    const last = turns.at(-1);
    return (
      last?.kind === "run" &&
      last.segments.some(
        (segment) =>
          segment.kind === "tools" && segment.steps.some((step) => step.state === "Running")
      )
    );
  })();
  const footer =
    draft && (draft.text || draft.steps.length) ? (
      <DraftReply draft={draft} />
    ) : activity && !working ? (
      <ReplyActivity label={activity} steps={[]} working />
    ) : !turns.length ? (
      <p className="py-2 text-xs text-muted-foreground">No messages</p>
    ) : null;
  return (
    <SelectionActions onDraft={onDraft}>
      <ChatThread footer={footer} sent={sent} turns={chat} />
    </SelectionActions>
  );
}
