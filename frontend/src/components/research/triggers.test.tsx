// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { type ExperimentTrigger, ExperimentTriggerKindEnum } from "@/openapi";
import { ExperimentTriggers, triggerCondition, triggerState } from "./triggers";

const api = vi.hoisted(() => ({
  create: vi.fn(),
  destroy: vi.fn(),
  list: vi.fn(),
  retrieve: vi.fn(),
}));
vi.mock("@/client", () => ({
  default: {
    capabilities: { capabilitiesList: vi.fn() },
    researchExperiments: {
      researchExperimentsRetrieve: api.retrieve,
      researchExperimentsTriggersCreate: api.create,
      researchExperimentsTriggersDestroy: api.destroy,
      researchExperimentsTriggersList: api.list,
    },
  },
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});
const schedule: ExperimentTrigger = {
  _configuration: {},
  capability: null,
  capabilityName: null,
  createdAt: new Date("2026-11-20T10:00:00Z"),
  disabledAt: null,
  enabled: true,
  everyHours: 6,
  id: "trigger",
  instruction: "Check the latest evaluation.",
  kind: ExperimentTriggerKindEnum.schedule,
  lastSentAt: null,
  maxSends: 4,
  nextAt: new Date("2026-11-20T16:00:00Z"),
  note: "",
  sends: 1,
  target: "investigate",
  threshold: null,
  version: 1,
};

it("states a trigger's condition and what it has done", () => {
  expect(triggerCondition(schedule)).toBe("Every 6 h");
  expect(
    triggerCondition({
      ...schedule,
      capabilityName: "Support triage",
      everyHours: 24,
      kind: ExperimentTriggerKindEnum.failing_traces,
      threshold: 10,
    })
  ).toBe("10 failing traces in 24 h · Support triage");
  expect(triggerState({ ...schedule, enabled: false, note: "Sent 4 of 4", sends: 4 })).toBe(
    "4 of 4 sent · ended · Sent 4 of 4"
  );
});

it("lists, adds with one key per distinct trigger, and removes", async () => {
  api.list.mockResolvedValue([schedule]);
  api.retrieve.mockResolvedValue({
    record: {
      document: {
        nodes: [{ config: { cell: "source", fingerprint: "a".repeat(64) }, kind: "data" }],
      },
    },
  });
  api.create.mockRejectedValueOnce(new Error("Request could not be saved"));
  api.create.mockResolvedValue(schedule);
  api.destroy.mockResolvedValue(undefined);
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <ExperimentTriggers disabled={false} experimentId="experiment" projectId="project" />
    </QueryClientProvider>
  );
  fireEvent.click(screen.getByRole("button", { name: "Triggers" }));
  expect(await screen.findByText("Every 6 h")).toBeTruthy();
  fireEvent.change(screen.getByRole("textbox", { name: "Instruction to the lead" }), {
    target: { value: "Report what changed." },
  });
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  expect(await screen.findByText("Request could not be saved")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  await waitFor(() => expect(api.create).toHaveBeenCalledTimes(2));
  const [first, retry] = api.create.mock.calls.map((call) => call[0].experimentTriggerInputRequest);
  expect(first).toMatchObject({
    _configuration: {
      mandate: {
        authority: "observe",
        experiment: "experiment",
        families: ["read", "author"],
        sources: [{ descendants: true, fingerprint: "a".repeat(64), id: "source", kind: "cell" }],
      },
    },
    capability: null,
    everyHours: 24,
    instruction: "Report what changed.",
    kind: "schedule",
    maxSends: 5,
    target: "investigate",
    threshold: null,
  });
  // The retry of a failed save is the same request.
  expect(retry.requestKey).toBe(first.requestKey);
  fireEvent.click(screen.getByRole("button", { name: "Remove trigger: Every 6 h" }));
  await waitFor(() =>
    expect(api.destroy).toHaveBeenCalledWith({ id: "experiment", trigger: "trigger" })
  );
});
