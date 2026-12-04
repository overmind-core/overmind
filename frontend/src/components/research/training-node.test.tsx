// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { toEditorBlock } from "./canvas-document";
import type { ExperimentDocument } from "./document";
import { TrainingNode } from "./training-node";

afterEach(cleanup);

it("keeps training configuration behind its dropdown", () => {
  const document: ExperimentDocument = {
    edges: [],
    nodes: [
      {
        config: { model: { model: "Qwen/Qwen3.5-4B" } },
        id: "train",
        kind: "train",
        notes: "",
        operation: { arguments: { arguments: {}, operation: "create" }, tool: "training" },
        position: { x: 0, y: 0 },
        title: "Train",
      },
    ],
  };
  const client = new QueryClient({ defaultOptions: { queries: { gcTime: 0, retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <TrainingNode
          block={toEditorBlock(document.nodes[0])}
          document={document}
          locked={false}
          onChange={() => {}}
          onEdit={() => {}}
          onInspect={() => {}}
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
  expect(screen.getByText("Not run")).toBeTruthy();
  expect(screen.queryByRole("region", { name: "Training recipe" })).toBeNull();
  expect(screen.queryByText("Configuration")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Training configuration" }));
  expect(screen.getByText("Configuration")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Edit all settings" })).toBeTruthy();
  client.clear();
});
