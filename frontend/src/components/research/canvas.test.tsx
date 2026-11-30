// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { type CanvasHandle, ExperimentCanvas } from "./canvas";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("finishes a node exit after undo removes it from the experiment document", async () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let canvas: CanvasHandle | undefined;
  render(
    <QueryClientProvider client={client}>
      <ExperimentCanvas
        document={{ edges: [], nodes: [] }}
        locked={false}
        onChange={() => {}}
        onFocus={() => {}}
        onInvalidChange={() => {}}
        onReady={(handle) => {
          canvas = handle;
        }}
        projectId="project"
        receipts={[]}
        saveDraft={async () => 1}
        saved
      />
    </QueryClientProvider>
  );
  await act(async () =>
    canvas!.add({
      config: { model: "Qwen/Qwen3.5-0.8B" },
      id: "candidate",
      kind: "model",
      notes: "",
      operation: null,
      position: { x: 0, y: 0 },
      title: "Candidate",
    })
  );
  await screen.findByTestId("rf__node-candidate");
  await act(async () => canvas!.undo());
  expect(canvas!.document().nodes).toEqual([]);
  await waitFor(() => expect(screen.queryByTestId("rf__node-candidate")).toBeNull());
  expect(screen.getByRole("region", { name: "Experiment stages" })).toBeTruthy();
  client.clear();
});
