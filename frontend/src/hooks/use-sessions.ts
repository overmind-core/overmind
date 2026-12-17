import { useQuery } from "@tanstack/react-query";

import apiClient from "@/client";
import { traceClient } from "@/lib/otel-rpc/connect";
import { type Session, SessionOrder } from "@/lib/otel-rpc/gen/v1/trace_pb";
import { backoffPolling } from "@/lib/poll";

/** The traces that share one conversation ID. */
export interface SessionRow {
  readonly id: string;
  project: string;
  capability: string | null;
  capabilityName: string | null;
  traceCount: number;
  spanCount: number;
  firstSpanNs: number;
  lastSpanNs: number;
  sessionScore: number | null;
  totalTokens: number | null;
  totalCost: number | null;
  model: string | null;
}

const ORDER_FIELDS: Record<string, SessionOrder> = {
  first_span_ns: SessionOrder.STARTED,
  last_span_ns: SessionOrder.LAST_ACTIVITY,
  model: SessionOrder.MODEL,
  name: SessionOrder.CONVERSATION_ID,
  session_score: SessionOrder.SCORE,
  span_count: SessionOrder.SPANS,
  timespan: SessionOrder.DURATION,
  total_cost: SessionOrder.TOTAL_COST,
  total_tokens: SessionOrder.TOTAL_TOKENS,
  trace_count: SessionOrder.TRACES,
};

export function isSessionOrdering(ordering: string): boolean {
  return ordering.replace(/^-/, "") in ORDER_FIELDS;
}

export function nsToIso(ns: number | null | undefined): string | null {
  if (ns == null || ns <= 0) return null;
  return new Date(ns / 1_000_000).toISOString();
}

export function sessionRow(
  session: Session,
  project: string,
  capabilityNames?: Map<string, string>
): SessionRow {
  return {
    capability: session.capabilityId || null,
    capabilityName: capabilityNames?.get(session.capabilityId) ?? null,
    firstSpanNs: Number(session.startTimeNs),
    id: session.conversationId,
    lastSpanNs: Number(session.endTimeNs),
    model: session.usage?.model ?? null,
    project,
    sessionScore: session.score ?? null,
    spanCount: Number(session.spanCount),
    totalCost: session.usage?.totalCost ?? null,
    totalTokens: session.usage?.totalTokens == null ? null : Number(session.usage.totalTokens),
    traceCount: Number(session.traceCount),
  };
}

interface SessionsListParams {
  project_id: string;
  capability?: string;
  page?: number;
  pageSize?: number;
  search?: string;
  ordering: string;
  /** Defaults to true. */
  enabled?: boolean;
}

export function useSessionsList(params: SessionsListParams) {
  const {
    project_id,
    capability,
    page = 1,
    pageSize = 25,
    search,
    ordering,
    enabled = true,
  } = params;
  const sessions = useQuery({
    enabled: enabled && !!project_id,
    queryFn: async () => {
      const offset = (page - 1) * pageSize;
      const raw = await traceClient.listSessions(
        {
          ascending: !ordering.startsWith("-"),
          capabilityId: capability ?? "",
          conversationIdContains: search ?? "",
          orderBy: ORDER_FIELDS[ordering.replace(/^-/, "")] ?? SessionOrder.LAST_ACTIVITY,
          pageSize,
          pageToken: offset > 0 ? String(offset) : "",
        },
        { headers: { "X-Project-Id": project_id } }
      );
      return {
        count: Number(raw.totalCount),
        next: raw.nextPageToken || null,
        previous: null,
        sessions: raw.sessions,
      };
    },
    queryKey: ["sessions", project_id, capability, page, pageSize, search, ordering],
    refetchInterval: (q) => backoffPolling(q, 10_000),
  });
  // Shared with the toolbar's capability select.
  const capabilities = useQuery({
    enabled: enabled && !!project_id,
    queryFn: () => apiClient.capabilities.capabilitiesList({ pageSize: 100, project: project_id }),
    queryKey: ["capabilities", project_id],
  });
  const names = new Map(capabilities.data?.results.map((item) => [item.id, item.name]));
  return {
    ...sessions,
    data: sessions.data && {
      ...sessions.data,
      results: sessions.data.sessions.map((session) => sessionRow(session, project_id, names)),
    },
  };
}

export function useSessionDetail(sessionId: string, projectId: string) {
  return useQuery({
    queryFn: async (): Promise<SessionRow | null> => {
      const raw = await traceClient.listSessions(
        { conversationId: sessionId, pageSize: 1 },
        { headers: { "X-Project-Id": projectId } }
      );
      const [session] = raw.sessions;
      return session ? sessionRow(session, projectId) : null;
    },
    queryKey: ["session", projectId, sessionId],
  });
}
