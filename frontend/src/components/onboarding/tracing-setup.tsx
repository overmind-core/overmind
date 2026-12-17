import { useMemo } from "react";

import { flexRender, getCoreRowModel, useReactTable } from "@tanstack/react-table";

import { AppSidebarPreview } from "@/components/app-sidebar";
import {
  PromptAgentActions,
  useCodingAgentPreference,
} from "@/components/quickstart/prompt-agent-actions";
import { tracesColumns } from "@/components/traces/traces-columns";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { SidebarInset, SidebarProvider } from "@/components/ui/sidebar";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { SessionTabs } from "@/components/workspace/session-tabs";
import { config } from "@/config";
import type { TraceRow } from "@/hooks/use-traces";
import { MCP_CLIENTS, telemetrySetupPrompt } from "@/lib/mcp-setup";
import { useCollectorTracesList } from "@/lib/otel-rpc/observability-traces";
import styles from "./primitives.module.css";

export function useTraceListener(projectId: string) {
  const params = useMemo(
    () => ({
      filters: { received_at__gte: new Date().toISOString() },
      pageSize: 12,
      project_id: projectId,
    }),
    [projectId]
  );
  return useCollectorTracesList(params);
}

export function TracingSetup({ projectId }: { projectId: string }) {
  const preference = useCodingAgentPreference("codex");
  const client = MCP_CLIENTS.find(({ id }) => id === preference)?.id ?? "codex";
  const prompt = `Set up tracing for Overmind project ${projectId} using the API at ${config.apiUrl}. Verify the connection matches this project and endpoint before making changes.\n\n${telemetrySetupPrompt(client)}`;
  return (
    <div className="space-y-5">
      <p className="text-sm leading-relaxed text-muted-foreground">
        Your coding agent will instrument your app. Run a request through it to see the trace here.
      </p>
      <PromptAgentActions defaultAgent="codex" prompt={prompt} quiet />
    </div>
  );
}

export function TraceListener({
  listener,
  projectName,
}: {
  listener: ReturnType<typeof useTraceListener>;
  projectName: string;
}) {
  const count = listener.data?.count;
  return (
    <div
      className="flex min-h-10 items-center gap-3 rounded-md bg-auth-field px-3 py-2 text-xs"
      role="status"
    >
      {listener.isError ? (
        <>
          <Icon.warning className="size-4 shrink-0 text-warning" />
          Couldn’t check for traces
          <Button
            className="ml-auto"
            onClick={() => void listener.refetch()}
            size="xs"
            variant="secondary"
          >
            Retry
          </Button>
        </>
      ) : count ? (
        <>
          <Icon.success className="size-4 shrink-0 text-success" />
          <span>
            {count.toLocaleString()} {count === 1 ? "trace" : "traces"} received
          </span>
        </>
      ) : (
        <>
          <span
            aria-hidden
            className="ml-1 size-1.5 shrink-0 rounded-sm bg-foreground motion-safe:animate-pulse"
          />
          <span>Listening for new traces</span>
        </>
      )}
      {!listener.isError && (
        <span className="ml-auto max-w-[40%] truncate text-muted-foreground" title={projectName}>
          {projectName}
        </span>
      )}
    </div>
  );
}

const examples: TraceRow[] = (
  [
    ["support_agent.run", 1250, 1524],
    ["search_documents", 86, null],
    ["generate_reply", 976, 812],
    ["retrieve_context", 245, null],
    ["classify_intent", 318, 324],
    ["rank_results", 156, 169],
    ["answer_question", 1420, 2090],
    ["summarize_thread", 870, 762],
    ["lookup_order", 112, null],
    ["route_request", 202, 230],
    ["verify_answer", 483, 578],
    ["fetch_account", 94, null],
  ] as const
).map(([applicationName, duration, totalTokens]) => ({
  applicationName,
  createdAt: "",
  durationNs: duration * 1_000_000,
  parentSpanId: null,
  spanId: "",
  startTimeNs: 0,
  totalTokens,
  traceId: applicationName,
}));

const columns = tracesColumns.filter(
  ({ id }) => id && ["name", "status", "duration", "total_tokens", "total_cost"].includes(id)
);

export function TracingDemo({ rows }: { rows?: TraceRow[] }) {
  const live = !!rows?.length;
  const table = useReactTable({
    columns,
    data: live ? rows : examples,
    getCoreRowModel: getCoreRowModel(),
    getRowId: (row) => row.traceId,
  });
  return (
    <div
      aria-label={live ? "Received traces" : "Example traces"}
      className={styles.demo}
      role="region"
    >
      <div className={styles.demoViewport} inert>
        <div className={styles.demoCanvas}>
          <SidebarProvider
            className="h-full min-h-0 bg-sidebar"
            keyboardShortcuts={false}
            open={false}
          >
            <div className="hidden lg:contents">
              <AppSidebarPreview pathname="/observability" />
            </div>
            <SidebarInset className="min-w-0 bg-sidebar p-2">
              <SessionTabs
                activeId="traces"
                onClose={() => {}}
                onReorder={() => {}}
                onSelect={() => {}}
                sessions={[
                  { id: "home", pinned: true, title: "Home" },
                  { id: "traces", title: "Traces" },
                ]}
              />
              <div className="h-full min-w-0 rounded-md border border-border bg-background p-3">
                <div className="mb-3 flex items-center gap-2 text-xs text-muted-foreground">
                  <Icon.search className="size-4" /> Search traces
                  <span className="ml-auto mr-4">{live ? "Received" : "Example data"}</span>
                </div>
                <Table
                  className="min-w-full table-fixed"
                  containerClassName="w-max min-w-full overflow-hidden rounded-md border border-border"
                  style={{ width: table.getTotalSize() }}
                >
                  <TableHeader>
                    {table.getHeaderGroups().map((group) => (
                      <TableRow key={group.id}>
                        {group.headers.map((header) => (
                          <TableHead key={header.id} style={{ width: header.getSize() }}>
                            {flexRender(header.column.columnDef.header, header.getContext())}
                          </TableHead>
                        ))}
                      </TableRow>
                    ))}
                  </TableHeader>
                  <TableBody>
                    {table.getRowModel().rows.map((row) => (
                      <TableRow key={row.id}>
                        {row.getVisibleCells().map((cell) => (
                          <TableCell key={cell.id}>
                            {flexRender(cell.column.columnDef.cell, cell.getContext())}
                          </TableCell>
                        ))}
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            </SidebarInset>
          </SidebarProvider>
        </div>
      </div>
    </div>
  );
}
