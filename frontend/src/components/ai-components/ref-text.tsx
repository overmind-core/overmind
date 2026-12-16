import { Fragment, type ReactNode } from "react";

import { useNavigate } from "@tanstack/react-router";

import type { AgentRunRef } from "./agent-run-refs";
import { ChatInlineCitation } from "./chat-inline-citation";
import { citationForHref, embedInlineRefs } from "./inline-refs";

const LINK = /(?<![\\!])\[((?:\\.|[^[\]\\\n])+)\]\(([^\s()]+)\)/g;

/** Same text with each resolved reference replaced by its chip label. */
export function plainRefs(text: string, projectId: string, refs: AgentRunRef[] = []): string {
  return embedInlineRefs(text, refs, projectId).replace(LINK, "$1");
}

/** Renders prose so a platform id is a chip that opens a console tab. */
export function RefText({
  text,
  projectId,
  refs = [],
}: {
  text: string;
  projectId?: string;
  refs?: AgentRunRef[];
}) {
  const navigate = useNavigate();
  if (!projectId || !text) return text;
  const linked = embedInlineRefs(text, refs, projectId);
  const nodes: ReactNode[] = [];
  let cursor = 0;
  for (const match of linked.matchAll(LINK)) {
    const start = match.index ?? 0;
    if (start > cursor) nodes.push(linked.slice(cursor, start));
    const label = match[1].replace(/\\([\\[\]])/g, "$1");
    const href = match[2];
    const target = citationForHref(href, navigate);
    nodes.push(
      target ? (
        <ChatInlineCitation key={`${href}:${start}`} target={{ ...target, title: label }}>
          {label}
        </ChatInlineCitation>
      ) : (
        <Fragment key={`${href}:${start}`}>{label}</Fragment>
      )
    );
    cursor = start + match[0].length;
  }
  if (cursor < linked.length) nodes.push(linked.slice(cursor));
  return nodes;
}
