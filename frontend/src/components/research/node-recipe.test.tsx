// @vitest-environment jsdom
// covers: console-logic
import { useState } from "react";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { toEditorBlock } from "./canvas-document";
import type { NodeReceipt } from "./document";
import { nodeFacts } from "./node-overview-data";
import { NodeRecipe } from "./node-recipe";

const retrieve = vi.hoisted(() => vi.fn());
vi.mock("@/client", () => ({
  default: { trainingCampaigns: { trainingCampaignsRetrieve: retrieve } },
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const block = toEditorBlock({
  config: {
    model: { model: "base" },
    trial: { hyperparameters: { weight_decay: 0.1 }, max_seconds: 600, name: "Candidate" },
  },
  id: "train",
  kind: "train",
  notes: "",
  operation: {
    arguments: { arguments: { metric: "/eval_loss" }, operation: "create" },
    tool: "training",
  },
  position: { x: 0, y: 0 },
  title: "Train",
});

it("edits multiple recipe fields in the draft without changing the operation or silently copying defaults", () => {
  const change = vi.fn();
  function Harness() {
    const [value, setValue] = useState(block);
    return (
      <NodeRecipe
        block={value}
        locked={false}
        onChange={(next) => {
          change(next);
          setValue(next);
        }}
      />
    );
  }
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <Harness />
    </QueryClientProvider>
  );
  fireEvent.click(screen.getByRole("button", { name: "Edit training recipe" }));
  expect(change).not.toHaveBeenCalled();
  const epochs = screen.getByRole("spinbutton", { name: "Epochs" });
  fireEvent.change(epochs, { target: { value: "0" } });
  fireEvent.blur(epochs);
  expect(change).not.toHaveBeenCalled();
  fireEvent.change(epochs, { target: { value: "4" } });
  fireEvent.blur(epochs);
  const rate = screen.getByRole("spinbutton", { name: "Learning rate" });
  fireEvent.change(rate, { target: { value: "0.0002" } });
  fireEvent.blur(rate);
  const edited = change.mock.lastCall![0];
  expect(JSON.parse(edited.parameters)).toEqual({
    model: { model: "base" },
    trial: {
      hyperparameters: { learning_rate: 0.0002, n_epochs: 4, weight_decay: 0.1 },
      max_seconds: 600,
      name: "Candidate",
    },
  });
  expect(edited.arguments).toBe(block.arguments);
  expect(Object.fromEntries(nodeFacts(edited))).toMatchObject({
    Epochs: "4",
    "Learning rate": "0.0002",
  });
  fireEvent.change(screen.getByRole("spinbutton", { name: "Epochs" }), { target: { value: "" } });
  fireEvent.blur(screen.getByRole("spinbutton", { name: "Epochs" }));
  expect(JSON.parse(change.mock.lastCall![0].parameters).trial.hyperparameters).toEqual({
    learning_rate: 0.0002,
    weight_decay: 0.1,
  });
  expect(retrieve).not.toHaveBeenCalled();
  client.clear();
});

it("shows only the executed trial's measured recipe and keeps historical settings read-only", async () => {
  retrieve.mockResolvedValue({
    record: {
      trials: [
        { accepted_recipe: { learning_rate: 0.0001, n_epochs: 3 }, job: "retained" },
        { accepted_recipe: { learning_rate: 0.1, n_epochs: 8 }, job: "later" },
      ],
    },
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const receipt = {
    current: true,
    outputs: { model: { campaign: "campaign", job: "retained" } },
  } as unknown as NodeReceipt;
  render(
    <QueryClientProvider client={client}>
      <NodeRecipe
        block={{ ...block, parameters: JSON.stringify({ trial: { hyperparameters: {} } }) }}
        locked
        onChange={vi.fn()}
        receipt={receipt}
      />
    </QueryClientProvider>
  );
  expect(await screen.findByText("0.0001")).toBeTruthy();
  expect(screen.queryByText("0.1")).toBeNull();
  expect(screen.queryByRole("button", { name: "Edit training recipe" })).toBeNull();
  expect(screen.queryByRole("spinbutton")).toBeNull();
  client.clear();
});
