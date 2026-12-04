// @vitest-environment jsdom
// covers: console-logic

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { ExperimentRecord, ExperimentRun } from "./document";
import { ExperimentMonitor } from "./experiment-monitor";

vi.mock("@/client", () => ({
  default: {
    researchExperiments: {
      researchExperimentsActivityRetrieve: async () => ({
        agents: [],
        entries: [],
        nextBefore: null,
      }),
    },
    trainingCampaigns: {
      trainingCampaignsRetrieve: async () => ({
        record: {
          decisions: [
            {
              created_at: "2026-12-03T12:01:00Z",
              id: "decision",
              result: {
                action: "finish",
                rationale: "The selected checkpoint passed reload verification",
              },
              state: "completed",
            },
          ],
          latest_decision: {
            result: { rationale: "The selected checkpoint passed reload verification" },
            state: "completed",
          },
          state: "selected",
          trials: [],
        },
      }),
    },
  },
}));
const scrollIntoView = HTMLElement.prototype.scrollIntoView;
afterEach(() => {
  cleanup();
  HTMLElement.prototype.scrollIntoView = scrollIntoView;
});

it("connects an agent's recorded decision to its selected run and canvas stage", async () => {
  HTMLElement.prototype.scrollIntoView = vi.fn();
  const document = {
    edges: [],
    nodes: [
      {
        config: {},
        id: "train",
        kind: "training",
        position: { x: 0, y: 0 },
        title: "Train candidate",
      },
    ],
  };
  const run = {
    completed_at: "2026-12-03T12:02:00Z",
    created_at: "2026-12-03T12:00:00Z",
    current_revision: 1,
    document,
    execution: "flow",
    id: "run",
    nodes: [
      {
        completed_at: "2026-12-03T12:01:30Z",
        node: "train",
        outputs: { model: { campaign: "campaign", kind: "model" } },
        result: {},
        state: "completed",
        tool: "training",
      },
    ],
    result: {},
    state: "completed",
  } as unknown as ExperimentRun;
  const experiment = {
    id: "experiment",
    revisions: [{ created_at: run.created_at, document, note: "Train candidate", number: 1 }],
    runs: [run],
    version: 1,
  } as unknown as ExperimentRecord;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <ExperimentMonitor experiment={experiment} revision={1} run={run} />
      </TooltipProvider>
    </QueryClientProvider>
  );
  fireEvent.click(await screen.findByRole("button", { name: /Training monitor/ }));
  fireEvent.click(
    screen.getByRole("button", { name: /Selected training result on Train candidate/ })
  );
  expect(
    screen.getAllByText("The selected checkpoint passed reload verification").length
  ).toBeGreaterThan(0);
  expect(screen.queryByRole("button", { name: "View step" })).toBeNull();
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(screen.queryByRole("region", { name: "Version history" })).toBeNull();
  expect(screen.queryByRole("button", { name: /Restore version/ })).toBeNull();
  client.clear();
});
