// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { ResearchHome } from "@/routes/_auth/index";

const api = vi.hoisted(() => ({
  create: vi.fn(),
  list: vi.fn(),
  navigate: vi.fn(),
  run: vi.fn(),
  sources: vi.fn(),
}));
vi.mock("@/client", () => ({
  default: {
    researchExperiments: {
      researchExperimentsCreate: api.create,
      researchExperimentsList: api.list,
      researchExperimentsRunCreate: api.run,
      researchExperimentsSourcesList: api.sources,
    },
  },
}));
vi.mock("@tanstack/react-router", async (original) => ({
  ...(await original<typeof import("@tanstack/react-router")>()),
  createFileRoute: () => () => ({ useNavigate: () => api.navigate }),
}));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
it("sending an experiment request starts the agent with the selected data and opens its workspace", async () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
  vi.stubGlobal("matchMedia", () => ({
    addEventListener() {},
    matches: false,
    removeEventListener() {},
  }));
  api.list.mockResolvedValue({ count: 0, results: [] });
  api.sources.mockResolvedValue([
    { available: true, id: "cell", name: "Existing cases", title: "Source", version: 1 },
  ]);
  api.create.mockResolvedValue({ id: "experiment", runs: 1, state: "running", version: 1 });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <ResearchHome projectId="project" />
      </TooltipProvider>
    </QueryClientProvider>
  );
  fireEvent.change(screen.getByRole("textbox", { name: "Research request" }), {
    target: { value: "Compare the existing cases" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Attach datasets" }));
  fireEvent.click(await screen.findByRole("checkbox", { name: "Use Existing cases" }));
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(api.navigate).toHaveBeenCalled());
  expect(api.create).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("spinbutton", { name: "Run budget in USD" })).toBeNull();
  expect(api.create.mock.calls[0][0].experimentCreateRequest.cells).toEqual(["cell"]);
  client.clear();
});
