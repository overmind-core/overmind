import { createClient, type Interceptor } from "@connectrpc/connect"
import { createConnectTransport } from "@connectrpc/connect-web"

import { GraphService } from "@/gen/v1/graph_pb"
import { SignalService } from "@/gen/v1/signals_pb"
import { TraceService } from "@/gen/v1/trace_pb"
import { getActiveProjectId, getSessionToken } from "@/lib/controlplane"

function collectorUrl(): string {
  const configured = import.meta.env.VITE_OTEL_URL
  if (configured) return configured.replace(/\/$/, "")
  if (typeof window !== "undefined") return window.location.origin
  return "http://127.0.0.1:4318"
}

const projectAuthInterceptor: Interceptor = (next) => async (req) => {
  const projectId = getActiveProjectId()
  if (projectId) {
    req.header.set("X-Project-Id", projectId)
  }
  const sessionToken = getSessionToken()
  if (sessionToken) {
    req.header.set("Authorization", `Bearer ${sessionToken}`)
  }
  return next(req)
}

const transport = createConnectTransport({
  baseUrl: collectorUrl(),
  useBinaryFormat: false,
  interceptors: [projectAuthInterceptor],
})

export const traceClient = createClient(TraceService, transport)
export const signalClient = createClient(SignalService, transport)
export const graphClient = createClient(GraphService, transport)
