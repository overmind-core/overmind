import { createClient, type Interceptor } from "@connectrpc/connect";
import { createConnectTransport } from "@connectrpc/connect-web";

import { resolveToken } from "@/client";
import { config } from "@/config";
import { GraphService } from "@/lib/otel-rpc/gen/v1/graph_pb";
import { SignalService } from "@/lib/otel-rpc/gen/v1/signals_pb";
import { TraceService } from "@/lib/otel-rpc/gen/v1/trace_pb";
import { getActiveProjectId } from "@/lib/otel-rpc/project";

function collectorUrl(): string {
  if (config.otelRpcUrl) return config.otelRpcUrl.replace(/\/$/, "");
  if (typeof window !== "undefined") return window.location.origin;
  return "http://127.0.0.1:4318";
}

const projectAuthInterceptor: Interceptor = (next) => async (req) => {
  if (!req.header.get("X-Project-Id")) {
    const projectId = getActiveProjectId();
    if (projectId) req.header.set("X-Project-Id", projectId);
  }
  const token = await resolveToken();
  if (token) req.header.set("Authorization", `Bearer ${token}`);
  return next(req);
};

const transport = createConnectTransport({
  baseUrl: collectorUrl(),
  interceptors: [projectAuthInterceptor],
  useBinaryFormat: false,
});

export const traceClient = createClient(TraceService, transport);
export const signalClient = createClient(SignalService, transport);
export const graphClient = createClient(GraphService, transport);
