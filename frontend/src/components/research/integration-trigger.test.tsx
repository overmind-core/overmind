// @vitest-environment jsdom
// covers: console-logic
import { useState } from "react";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { conditionOptions, EventTrigger } from "@/components/ai-components/event-trigger";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { ExperimentDocument, ExperimentRecord } from "./document";
import {
  benchmarkTargets,
  bindReleaseModel,
  IntegrationTriggers,
  spendCap,
} from "./integration-trigger";

const network = vi.hoisted(() => ({
  events: vi.fn(),
  list: vi.fn(),
  preview: vi.fn(),
  update: vi.fn(),
}));
vi.mock("@/client", () => ({
  default: {
    researchExperiments: {
      researchExperimentsIntegrationEventsList: network.events,
      researchExperimentsIntegrationPreviewCreate: network.preview,
      researchExperimentsTriggersList: network.list,
      researchExperimentsTriggersPartialUpdate: network.update,
    },
  },
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});
const partners = [
  {
    connected: true,
    events: [
      {
        fields: { provider: { label: "provider", operators: ["is"], type: "string" } },
        id: "model_added",
        label: "adds a new model",
      },
    ],
    id: "openrouter",
    label: "OpenRouter",
  },
];

it("prevents incomplete and disconnected rules from being enabled", () => {
  const enable = vi.fn();
  const props = {
    enabled: false,
    onChange: vi.fn(),
    onEnabledChange: enable,
    partners,
    rule: {
      conditions: [{ field: "provider", operator: "is", value: "" }],
      event: "model_added",
      partner: "openrouter",
    },
  };
  const view = render(
    <TooltipProvider>
      <EventTrigger {...props} />
    </TooltipProvider>
  );
  expect((screen.getByRole("switch") as HTMLButtonElement).disabled).toBe(true);
  view.rerender(
    <TooltipProvider>
      <EventTrigger
        {...props}
        partners={[{ ...partners[0], connected: false }]}
        rule={{ ...props.rule, conditions: [] }}
      />
    </TooltipProvider>
  );
  expect((screen.getByRole("switch") as HTMLButtonElement).disabled).toBe(true);
  expect(enable).not.toHaveBeenCalled();
  expect(screen.queryByRole("textbox", { name: "Prompt" })).toBeNull();
});

it("edits a partner condition without silently enabling the trigger", () => {
  const change = vi.fn();
  const enable = vi.fn();
  render(
    <TooltipProvider>
      <EventTrigger
        enabled={false}
        onChange={change}
        onEnabledChange={enable}
        partners={partners}
        rule={{ conditions: [], event: "model_added", partner: "openrouter" }}
      />
    </TooltipProvider>
  );
  fireEvent.click(screen.getByRole("button", { name: "Add a condition" }));
  expect(change).toHaveBeenCalledWith({
    conditions: [{ field: "provider", operator: "is", value: "" }],
    event: "model_added",
    partner: "openrouter",
  });
  expect(enable).not.toHaveBeenCalled();
});

it("binds the released model to the candidate and preserves the fixed baseline", () => {
  const document: ExperimentDocument = {
    edges: [],
    nodes: [
      {
        config: {
          baseline: "base",
          participants: [
            { key: "base", kind: "external", model: "openai/base", name: "Baseline" },
            { key: "new", kind: "external", model: "qwen/current", name: "Candidate" },
          ],
        },
        id: "benchmark",
        kind: "evaluate",
        notes: "",
        operation: null,
        position: { x: 0, y: 0 },
        title: "Benchmarks",
      },
    ],
  };
  expect(benchmarkTargets(document).map((target) => target.value)).toEqual(["benchmark:new"]);
  const next = bindReleaseModel(document, "benchmark:new", "release_model");
  expect(next.nodes[0].config.participants).toEqual([
    { key: "base", kind: "external", model: "openai/base", name: "Baseline" },
    {
      key: "new",
      kind: "external",
      model: { $parameter: "release_model" },
      name: { $parameter: "release_model" },
    },
  ]);
  expect(document.parameters).toBeUndefined();
});

it("focuses a new condition and removes it with Backspace when empty", () => {
  function Editor() {
    const [rule, setRule] = useState({
      conditions: [] as { field: string; operator: string; value: string | number }[],
      event: "model_added",
      partner: "openrouter",
    });
    return (
      <EventTrigger
        enabled={false}
        onChange={setRule}
        onEnabledChange={vi.fn()}
        partners={partners}
        rule={rule}
      />
    );
  }
  render(
    <TooltipProvider>
      <Editor />
    </TooltipProvider>
  );
  fireEvent.click(screen.getByRole("button", { name: "Add a condition" }));
  const input = screen.getByRole("textbox", { name: "Value for provider" });
  expect(globalThis.document.activeElement).toBe(input);
  fireEvent.keyDown(input, { key: "Backspace" });
  expect(screen.queryByRole("textbox", { name: "Value for provider" })).toBeNull();
});

it("filters family suggestions by provider without losing a saved prefix", () => {
  const field = {
    label: "model family",
    operators: ["starts_with"],
    options: [
      { label: "claude", provider: "anthropic", value: "claude" },
      { label: "qwen", provider: "qwen", value: "qwen" },
    ],
    type: "string",
  };
  const rule = {
    conditions: [{ field: "provider", operator: "is", value: "qwen" }],
    event: "model_added",
    partner: "openrouter",
  };
  expect(conditionOptions(field, rule, "")).toEqual([field.options[1]]);
  expect(conditionOptions(field, rule, "future-prefix")?.map((option) => option.value)).toEqual([
    "future-prefix",
    "qwen",
  ]);
});

it("reads an empty spend cap as no cap and refuses one under 0.01 credits", () => {
  expect(spendCap("")).toEqual({ valid: true, value: null });
  expect(spendCap(" 25 ")).toEqual({ valid: true, value: "25" });
  expect(spendCap("0").valid).toBe(false);
});

it("shows a trigger's spend cap and sends an emptied cap as no cap", async () => {
  const trigger = {
    _configuration: {
      integration: { conditions: [], event: "model_added", partner: "openrouter" },
      revision: 1,
    },
    enabled: true,
    everyHours: 1,
    id: "trigger",
    instruction: "Run the saved benchmark",
    kind: "integration",
    lastSentAt: null,
    maxSends: 3,
    maxSpendCredits: "25.00",
    version: 4,
  };
  network.events.mockResolvedValue(partners);
  network.list.mockResolvedValue([trigger]);
  network.preview.mockResolvedValue({ matched: 1, models: [], total: 1 });
  network.update.mockResolvedValue(trigger);
  const record = {
    document: {
      edges: [],
      nodes: [
        {
          config: {
            baseline: "base",
            participants: [
              { key: "base", kind: "external", model: "openai/base" },
              { key: "new", kind: "external", model: "qwen/current" },
            ],
          },
          id: "benchmark",
          kind: "evaluate",
          notes: "",
          operation: null,
          position: { x: 0, y: 0 },
          title: "Benchmarks",
        },
      ],
    },
    id: "experiment",
    version: 1,
  } as unknown as ExperimentRecord;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <IntegrationTriggers disabled={false} record={record} />
      </TooltipProvider>
    </QueryClientProvider>
  );
  expect(await screen.findByText("Cap 25 credits")).toBeTruthy();
  fireEvent.click(screen.getByText("OpenRouter adds a new model"));
  const cap = await screen.findByRole("spinbutton", { name: "Spend cap (credits)" });
  expect((cap as HTMLInputElement).value).toBe("25.00");
  fireEvent.change(cap, { target: { value: "" } });
  await waitFor(() => expect(network.update).toHaveBeenCalled(), { timeout: 3000 });
  expect(network.update.mock.lastCall?.[0].patchedExperimentTriggerInputRequest).toMatchObject({
    expectedVersion: 4,
    maxSends: 3,
    maxSpendCredits: null,
  });
  client.clear();
});
