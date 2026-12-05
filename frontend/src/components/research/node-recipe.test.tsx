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
  default: { finetuningJobs: { finetuningJobsRetrieve: retrieve } },
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const block = toEditorBlock({
  config: { model: { model: "base" } },
  id: "train",
  kind: "train",
  notes: "",
  operation: {
    arguments: {
      arguments: {
        run: { hyperparameters: { weight_decay: 0.1 }, name: "Candidate" },
        trials: 2,
      },
      operation: "create",
    },
    tool: "training",
  },
  position: { x: 0, y: 0 },
  title: "Train",
});

it("edits multiple recipe fields in the campaign's run settings without silently copying defaults", () => {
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
  expect(JSON.parse(edited.arguments)).toEqual({
    arguments: {
      run: {
        hyperparameters: { learning_rate: 0.0002, n_epochs: 4, weight_decay: 0.1 },
        name: "Candidate",
      },
      trials: 2,
    },
    operation: "create",
  });
  expect(edited.parameters).toBe(block.parameters);
  expect(Object.fromEntries(nodeFacts(edited))).toMatchObject({
    Epochs: "4",
    "Learning rate": "0.0002",
  });
  fireEvent.change(screen.getByRole("spinbutton", { name: "Epochs" }), { target: { value: "" } });
  fireEvent.blur(screen.getByRole("spinbutton", { name: "Epochs" }));
  expect(JSON.parse(change.mock.lastCall![0].arguments).arguments.run.hyperparameters).toEqual({
    learning_rate: 0.0002,
    weight_decay: 0.1,
  });
  expect(retrieve).not.toHaveBeenCalled();
  client.clear();
});

it("shows the recipe the shown run executed and keeps historical settings read-only", async () => {
  retrieve.mockImplementation(async ({ id }: { id: string }) => ({
    hyperparameters:
      id === "retained" ? { learning_rate: 0.0001, n_epochs: 3 } : { learning_rate: 0.1 },
    id,
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const receipt = {
    current: true,
    outputs: { model: { campaign: "campaign", job: "retained" } },
  } as unknown as NodeReceipt;
  render(
    <QueryClientProvider client={client}>
      <NodeRecipe
        block={{ ...block, arguments: JSON.stringify({ arguments: {}, operation: "create" }) }}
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
