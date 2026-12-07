// @vitest-environment jsdom
// covers: console-logic
/**
 * The selection is resolved server-side against EVERY project the user belongs to,
 * so it must carry its own project scope — the list request passes the project as
 * its own argument, not as a filter.
 */
import type { ReactNode } from "react";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  TraceBulkSourcePicker,
  type TraceSelectionState,
} from "@/components/traces/trace-bulk-source-picker";

const mocks = vi.hoisted(() => ({
  capabilitiesList: vi.fn(),
  tracesList: vi.fn(),
}));

vi.mock("@/client", () => ({
  default: {
    capabilities: { capabilitiesList: mocks.capabilitiesList },
    traces: { tracesList: mocks.tracesList },
  },
  resolveToken: async () => null,
}));

const PROJECT_ID = "00000000-0000-4000-8000-000000000001";

describe("TraceBulkSourcePicker", () => {
  let queryClient: QueryClient;
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );

  beforeEach(() => {
    HTMLElement.prototype.scrollIntoView = vi.fn();
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    mocks.capabilitiesList.mockReset().mockResolvedValue({ results: [] });
    mocks.tracesList.mockReset().mockResolvedValue({ rows: [], totalCount: "100" });
    vi.stubGlobal("fetch", async (input: Request | string | URL, init?: RequestInit) => {
      const body =
        input instanceof Request
          ? await input.json()
          : JSON.parse(await new Response(init?.body).text());
      const headers = input instanceof Request ? input.headers : new Headers(init?.headers);
      expect(headers.get("X-Project-Id")).toBe(PROJECT_ID);
      return Response.json(await mocks.tracesList(body));
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.clearAllMocks();
    vi.unstubAllGlobals();
  });

  it("reports a ready selection scoped to its own project once the count lands", async () => {
    const onChange = vi.fn();

    render(<TraceBulkSourcePicker onChange={onChange} projectId={PROJECT_ID} />, { wrapper });

    expect(await screen.findByText("100")).toBeTruthy();
    const states = onChange.mock.calls.map((c) => c[0] as TraceSelectionState);
    expect(states[0]?.status).toBe("counting");
    const last = states.at(-1);
    expect(last?.status).toBe("ready");
    if (last?.status !== "ready") return;
    expect(last.count).toBe(100);
    expect(last.selection.filters?.project).toBe(PROJECT_ID);
  });

  it("counts the selected capability before enabling its import", async () => {
    mocks.capabilitiesList.mockResolvedValue({ results: [{ id: "support", name: "Support" }] });
    mocks.tracesList.mockImplementation(async (request) => ({
      rows: [],
      totalCount: request.capabilityId === "support" ? "7" : "100",
    }));
    const onChange = vi.fn();
    render(<TraceBulkSourcePicker onChange={onChange} projectId={PROJECT_ID} />, { wrapper });
    expect(await screen.findByText("100")).toBeTruthy();
    fireEvent.keyDown(screen.getAllByRole("combobox")[0], { key: "ArrowDown" });
    fireEvent.click(await screen.findByRole("option", { name: "Support" }));
    await waitFor(() =>
      expect(onChange).toHaveBeenLastCalledWith({
        count: 7,
        selection: {
          filters: expect.objectContaining({ capability: "support", project: PROJECT_ID }),
          ordering: "-start_time_ns",
        },
        status: "ready",
      })
    );
  });
});
