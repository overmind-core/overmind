// @vitest-environment jsdom
// covers: console-logic

import { useState } from "react";

import { create, toJson } from "@bufbuild/protobuf";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
} from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import {
  GetSignalInsightsResponseSchema,
  ListSignalEventsResponseSchema,
  type SignalEvent,
  SignalEventSchema,
} from "@/lib/otel-rpc/gen/v1/signals_pb";
import type { ReportingSearch } from "@/lib/schemas";
import { SignalEventsPanel } from "./signal-events-panel";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function event(id: string, message: string): SignalEvent {
  return create(SignalEventSchema, {
    details: {
      evidence: Array.from({ length: 4 }, (_, index) => ({
        durationMs: 4 - index,
        input: `Input ${index + 1}…`,
        name: "research.action",
        output: `Output ${index + 1}`,
        reason: `Call ${index + 1}`,
        spanId: `span-${index}`,
        status: id === "one" && index === 0 ? "error" : "ok",
        statusMessage: id === "one" && index === 0 ? "failed" : undefined,
        traceId: index === 3 ? "trace-other" : `trace-${id}`,
      })),
      measurements: { max_tool_calls: id === "one" ? 6 : 8 },
      recommendedActions: [{ kind: "inspect", label: "Inspect repeated tool arguments" }],
      traceIds: [`trace-${id}`],
      why: `${message} exceeded the threshold.`,
    },
    id,
    message,
    occurredAtMs: 1_780_000_000_000n,
    serviceName: "research",
    severity: "high",
    signalType: "tool_loop",
    traceId: `trace-${id}`,
  });
}

it("selects an event beside the list and steps through events with arrow keys", async () => {
  Element.prototype.scrollIntoView = vi.fn();
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    }
  );
  const events = toJson(
    ListSignalEventsResponseSchema,
    create(ListSignalEventsResponseSchema, {
      events: [event("one", "Six repeated calls"), event("two", "Eight repeated calls")],
      totalCount: 2n,
    })
  );
  const insights = toJson(
    GetSignalInsightsResponseSchema,
    create(GetSignalInsightsResponseSchema, {
      insights: [{ signalType: "tool_loop", title: "Repeated calls" }],
    })
  );
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string | URL | Request) => {
      const url = new URL(
        typeof input === "string" ? input : input instanceof URL ? input.href : input.url
      );
      if (url.pathname.endsWith("/traces/trace-one/"))
        return Response.json({
          root: null,
          span_count: 1,
          spans: [
            {
              attributes: {
                "test.input": `Input 1\n${"Captured input detail. ".repeat(60)}END OF FULL INPUT`,
                "test.output": `Output 1\n${"Captured output detail. ".repeat(60)}END OF FULL OUTPUT`,
              },
              error_details: {
                context: { "HTTP status": "504" },
                records: [
                  {
                    message: "Provider deadline exceeded",
                    source: "Exception event",
                    stacktrace: "Traceback: provider.call()",
                    type: "TimeoutError",
                  },
                ],
                summary: "TimeoutError · Provider deadline exceeded",
              },
              events: [],
              input_attribute: "test.input",
              name: "research.action",
              output_attribute: "test.output",
              span_id: "span-0",
              status_code: 2,
              trace_id: "trace-one",
            },
          ],
          trace_id: "trace-one",
          trace_status: "complete",
          usage: {},
        });
      if (url.pathname.endsWith("/ListSignalEvents")) return Response.json(events);
      if (url.pathname.endsWith("/GetSignalInsights")) return Response.json(insights);
      if (url.pathname.includes("/traces/"))
        return Response.json({
          root: null,
          span_count: 0,
          spans: [],
          trace_status: "complete",
          usage: {},
        });
      throw new Error(`Unexpected request: ${url.pathname}`);
    })
  );

  const root = createRootRoute({ component: Outlet });
  const auth = createRoute({
    component: function Panel() {
      const [selection, setSelection] = useState<ReportingSearch>({});
      return (
        <SignalEventsPanel
          onSelectionChange={(patch) => setSelection((prev) => ({ ...prev, ...patch }))}
          selectedType="tool_loop"
          selection={selection}
          service="research"
          sinceMs={0n}
        />
      );
    },
    getParentRoute: () => root,
    id: "_auth",
  });
  const trace = createRoute({
    component: () => <div>Trace detail</div>,
    getParentRoute: () => root,
    path: "observability/$traceId",
  });
  const router = createRouter({
    history: createMemoryHistory({ initialEntries: ["/?projectId=project-1"] }),
    routeTree: root.addChildren([auth, trace]),
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <RouterProvider router={router} />
      </TooltipProvider>
    </QueryClientProvider>
  );

  const first = await screen.findByRole("row", { name: /Six repeated calls/ });
  const second = screen.getByRole("row", { name: /Eight repeated calls/ });
  const details = screen.getByRole("region", { name: "Event details" });
  expect(first.getAttribute("aria-current")).toBe("true");
  fireEvent.click(screen.getByRole("button", { name: "Sort by Event" }));
  expect(within(screen.getByRole("grid")).getAllByRole("row")[1]).toBe(second);
  expect(first.getAttribute("aria-current")).toBe("true");
  fireEvent.click(screen.getByRole("button", { name: "Sort by Event" }));
  expect(within(screen.getByRole("grid")).getAllByRole("row")[1]).toBe(first);
  const divider = screen.getByRole("separator", { name: "Event details width" });
  fireEvent.keyDown(divider, { key: "ArrowLeft" });
  expect(divider.getAttribute("aria-valuenow")).toBe("448");
  fireEvent.doubleClick(divider);
  expect(divider.getAttribute("aria-valuenow")).toBe("432");
  expect(await screen.findByText(/TimeoutError: Provider deadline exceeded/)).toBeTruthy();
  expect(screen.getByRole("button", { name: "Error" }).getAttribute("aria-pressed")).toBe("true");
  fireEvent.click(screen.getByRole("button", { name: "Output" }));
  fireEvent.click(screen.getByRole("button", { name: "Expand Output content" }));
  expect(
    screen.getByRole("button", { name: "Collapse Output content" }).getAttribute("aria-expanded")
  ).toBe("true");
  expect(screen.getByRole("region", { name: "Call details" }).textContent).toContain(
    "END OF FULL OUTPUT"
  );
  expect(screen.getByRole("region", { name: "Call details" }).textContent).toContain("Output 1");
  fireEvent.click(screen.getByRole("button", { name: "Error" }));
  expect(screen.getByText(/TimeoutError: Provider deadline exceeded/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Input" }));
  expect(screen.getByRole("region", { name: "Call details" }).textContent).toContain("Input 1");
  expect(details.textContent).toContain("Six repeated calls");
  expect(within(details).queryByRole("button", { name: "Expand Signal details" })).toBeNull();
  const expandInput = screen.getByRole("button", { name: "Expand Input content" });
  fireEvent.click(expandInput);
  expect(
    screen.getByRole("button", { name: "Collapse Input content" }).getAttribute("aria-expanded")
  ).toBe("true");
  expect(screen.getByRole("region", { name: "Call details" }).textContent).toContain(
    "END OF FULL INPUT"
  );
  expect(screen.getByRole("combobox", { name: "View format" })).toBeTruthy();
  expect(within(details).getByText("calls to the same tool").parentElement?.textContent).toContain(
    "6"
  );
  expect(screen.getByText("Severity")).toBeTruthy();
  expect(screen.queryByText("Recommended actions")).toBeNull();
  expect(screen.queryByText("Inspect repeated tool arguments")).toBeNull();
  expect(screen.queryByRole("button", { name: "Inspect Call 4" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Show 1 more evidence" }));
  fireEvent.click(screen.getByRole("button", { name: "Inspect Call 4" }));
  const target = new URL(
    within(details).getByRole("link", { name: "View trace" }).getAttribute("href")!,
    "http://localhost"
  );
  expect(target.pathname).toBe("/observability/trace-other");
  expect(target.searchParams.get("spanId")).toBe("span-3");
  expect(JSON.parse(target.searchParams.get("reportingReturn")!)).toMatchObject({
    call: "trace-other:span-3",
    event: "one",
  });
  expect(screen.getByRole("region", { name: "Call details" }).textContent).toContain("Input 4");
  fireEvent.click(screen.getByRole("button", { name: "Input" }));
  expect(screen.getByRole("region", { name: "Call details" }).textContent).toContain("Input 4");
  fireEvent.click(screen.getByRole("button", { name: "Show fewer" }));
  expect(screen.getByRole("button", { name: "Inspect Call 1" }).getAttribute("aria-pressed")).toBe(
    "true"
  );
  fireEvent.click(second);
  expect(second.getAttribute("aria-current")).toBe("true");
  expect(screen.getByRole("region", { name: "Event details" }).textContent).toContain(
    "Eight repeated calls"
  );
  expect(screen.queryByRole("button", { name: "Inspect Call 4" })).toBeNull();
  expect(
    screen.getByRole("region", { name: "Event details" }).querySelector("a")?.getAttribute("href")
  ).toContain("/observability/trace-two");
  fireEvent.keyDown(second, { key: "ArrowUp" });
  fireEvent.keyDown(first, { key: "Enter" });
  expect(first.getAttribute("aria-current")).toBe("true");
  expect(document.activeElement).toBe(first);
  fireEvent.keyDown(first, { key: "End" });
  fireEvent.keyDown(second, { key: "Enter" });
  expect(second.getAttribute("aria-current")).toBe("true");
  expect(screen.queryByRole("button", { name: "Close event" })).toBeNull();
  fireEvent.keyDown(second, { key: "Escape" });
  expect(screen.getByRole("region", { name: "Event details" }).textContent).toContain(
    "Eight repeated calls"
  );
  fireEvent.keyDown(second, { key: "Home" });
  expect(document.activeElement).toBe(first);
  expect(screen.getByRole("region", { name: "Event details" })).toBeTruthy();
  fireEvent.click(first);
  fireEvent.click(screen.getByRole("button", { name: "Next event" }));
  expect(second.getAttribute("aria-current")).toBe("true");
  client.clear();
});
