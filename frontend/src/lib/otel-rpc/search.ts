import { type ListTracesRequest, OrderField } from "@/lib/otel-rpc/gen/v1/trace_pb";

const ranges = ["15m", "1h", "24h", "7d", "all"] as const;
const statuses = ["any", "ok", "error", "unset"] as const;
const orders = [
  "start",
  "duration",
  "name",
  "status",
  "service",
  "tokens",
  "cost",
  "model",
] as const;
const durations = ["250ms", "1s", "5s", "15s", "30s"] as const;
const costs = ["0.0001", "0.001", "0.01", "0.1", "1"] as const;
const tokenFloors = ["1k", "4k", "16k", "64k"] as const;

export type Range = (typeof ranges)[number];
export type StatusFilter = (typeof statuses)[number];
export type Order = (typeof orders)[number];
export type DurationFloor = (typeof durations)[number];
export type CostFloor = (typeof costs)[number];
export type TokenFloor = (typeof tokenFloors)[number];

export type TracesSearch = {
  projectId?: string;
  q?: string;
  service?: string;
  model?: string;
  status?: StatusFilter;
  range?: Range;
  order?: Order;
  asc?: boolean;
  trace?: string;
  dur?: DurationFloor;
  cost?: CostFloor;
  tok?: TokenFloor;
  llm?: boolean;
};

const rangeMs: Record<Exclude<Range, "all">, number> = {
  "1h": 60 * 60 * 1000,
  "7d": 7 * 24 * 60 * 60 * 1000,
  "15m": 15 * 60 * 1000,
  "24h": 24 * 60 * 60 * 1000,
};

const durationNs: Record<DurationFloor, bigint> = {
  "1s": 1_000_000_000n,
  "5s": 5_000_000_000n,
  "15s": 15_000_000_000n,
  "30s": 30_000_000_000n,
  "250ms": 250_000_000n,
};

const tokenCount: Record<TokenFloor, bigint> = {
  "1k": 1_000n,
  "4k": 4_000n,
  "16k": 16_000n,
  "64k": 64_000n,
};

const orderField: Record<Order, OrderField> = {
  cost: OrderField.TOTAL_COST,
  duration: OrderField.DURATION,
  model: OrderField.MODEL,
  name: OrderField.NAME,
  service: OrderField.SERVICE_NAME,
  start: OrderField.START_TIME,
  status: OrderField.STATUS_CODE,
  tokens: OrderField.TOTAL_TOKENS,
};

export function parseTracesSearch(search: Record<string, unknown>): TracesSearch {
  return {
    asc: search.asc === true || search.asc === "true" ? true : undefined,
    cost: oneOf(scalar(search.cost), costs),
    dur: oneOf(search.dur, durations),
    llm: search.llm === true || search.llm === "true" ? true : undefined,
    model: text(search.model),
    order: oneOf(search.order, orders),
    projectId: text(search.projectId),
    q: text(search.q),
    range: oneOf(search.range, ranges),
    service: text(search.service),
    status: oneOf(search.status, statuses),
    tok: oneOf(search.tok, tokenFloors),
    trace: text(search.trace),
  };
}

export function listRequest(search: TracesSearch, pageToken: string): ListTracesRequest {
  const range = search.range ?? "24h";
  const request: ListTracesRequest = {
    $typeName: "api.v1.ListTracesRequest",
    allSpans: false,
    ascending: search.asc ?? false,
    capabilityId: "",
    conversationId: "",
    model: search.model ?? "",
    nameContains: search.q ?? "",
    orderBy: orderField[search.order ?? "start"],
    pageSize: 50,
    pageToken,
    serviceNames: search.service ? [search.service] : [],
    signalType: "",
    spanId: "",
    spanType: "",
    traceId: "",
    traceIds: [],
    unboundOnly: false,
    workloadIdentityOnly: false,
  };
  if (range !== "all") {
    request.startTimeNsGte = BigInt(Date.now() - rangeMs[range]) * 1_000_000n;
  }
  if (search.status === "error") request.hasError = true;
  if (search.status === "ok") request.statusCode = 1;
  if (search.status === "unset") request.statusCode = 0;
  if (search.dur) request.durationNsGte = durationNs[search.dur];
  if (search.cost) request.totalCostGte = Number(search.cost);
  if (search.tok) request.totalTokensGte = tokenCount[search.tok];
  if (search.llm) request.hasModel = true;
  return request;
}

function text(value: unknown): string | undefined {
  return typeof value === "string" && value.length > 0 ? value : undefined;
}

function scalar(value: unknown): string | undefined {
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return text(value);
}

function oneOf<T extends string>(value: unknown, allowed: readonly T[]): T | undefined {
  return typeof value === "string" && allowed.includes(value as T) ? (value as T) : undefined;
}
