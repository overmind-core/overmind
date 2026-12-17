import { useEffect, useState } from "react";

import { useInfiniteQuery, useQuery } from "@tanstack/react-query";

import api from "@/client";
import { useDebouncedValue } from "@/hooks/use-debounced-value";
import type { PaginatedAgentCardList } from "@/openapi";

export type InboxView = "all" | "attention" | "running" | "completed";
export type SortKey = "-date" | "-duration" | "-cost";
export const STATE_WORD: Record<string, string> = {
  blocked: "Blocked",
  cancelled: "Cancelled",
  failed: "Failed",
  queued: "Queued",
  running: "Running",
  succeeded: "Done",
  waiting: "Waiting",
};

export function isAttention(state: string): boolean {
  return state === "blocked" || state === "failed";
}

export function isRunning(state: string): boolean {
  return state === "running" || state === "queued" || state === "waiting";
}

export function formatRelative(date: Date, now: number): string {
  const diff = Math.max(0, now - date.getTime());
  if (diff < 60_000) return "now";
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)}m`;
  if (diff < 86_400_000) return `${Math.floor(diff / 3_600_000)}h`;
  const days = Math.floor(diff / 86_400_000);
  if (days === 1) return "1d";
  if (days < 7) return `${days}d`;
  return date.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}

function eventTitle(raw: string): string {
  if (!raw.trimStart().startsWith("{")) return raw;
  try {
    const event = JSON.parse(raw);
    if (typeof event.signalType === "string" && event.signalType) {
      const signal = event.signalType.replaceAll("_", " ");
      const title = signal[0].toUpperCase() + signal.slice(1);
      return typeof event.serviceName === "string" && event.serviceName
        ? `${title} in ${event.serviceName}`
        : title;
    }
    for (const key of ["title", "objective", "goal", "name"]) {
      if (typeof event[key] === "string" && event[key]) return event[key];
    }
    return "Incoming event";
  } catch {
    return raw;
  }
}

export function shortHeadline(raw: string, maxLen = 110): string {
  const clean = eventTitle(raw)
    .replace(/\b(?:cell|job|run|action|task):[0-9a-f-]{8,}\b/gi, "")
    .replace(/\s+/g, " ")
    .trim();
  if (!clean) return "Agent run";
  const match = clean.match(/^(.+?[.!?])(?:\s|$)/);
  const sentence = match ? match[1] : clean;
  return sentence.length <= maxLen ? sentence : `${sentence.slice(0, maxLen - 1).trimEnd()}…`;
}

export function useInboxClock() {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (!document.hidden) setNow(Date.now());
    }, 30_000);
    return () => window.clearInterval(timer);
  }, []);

  return now;
}

export function useInboxRuns(
  project: string,
  page: number,
  text: string,
  agent?: string,
  view: InboxView = "all",
  order: SortKey = "-date"
) {
  const search = useDebouncedValue(text.trim(), 250) || undefined;
  const state = view === "completed" ? "succeeded" : undefined;
  return useQuery({
    queryFn: ({ signal }) =>
      api.agentTasks.agentTasksExecutionsList(
        { agent, order, page, project, search, state },
        { signal }
      ),
    queryKey: ["agent-executions", project, { agent, order, page, search, state }],
    refetchInterval: 4000,
  });
}

export function useInboxAgents(projectId: string) {
  const agents = useInfiniteQuery({
    getNextPageParam: (last: PaginatedAgentCardList, pages) =>
      last.next ? pages.length + 1 : undefined,
    initialPageParam: 1,
    queryFn: ({ pageParam }) =>
      api.managedAgents.managedAgentsCardsList({ page: pageParam, project: projectId }),
    queryKey: ["agent-cards", projectId],
    refetchInterval: 4000,
  });
  const cards = new Map(
    agents.data?.pages.flatMap((page) => page.results.map((agent) => [agent.id, agent] as const))
  );
  const allCards = Array.from(cards.values());
  return { agents, allCards, icons: new Map(allCards.map((agent) => [agent.name, agent.icon])) };
}
