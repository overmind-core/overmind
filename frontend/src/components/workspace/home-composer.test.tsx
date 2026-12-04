// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { HomeComposer } from "./home-composer";

const GROUPS = 21;
const landed = (id: string) => ({
  active: `${id}-cell`,
  cells: [{ fingerprint: "f", id: `${id}-cell`, state: "ok" }],
  id,
  name: id,
  rows: 1,
  sourceSpec: {
    column_groups: Array.from({ length: GROUPS }, (_, i) => ({ dataset: `group-${i}` })),
  },
  state: "idle",
});
const api = vi.hoisted(() => ({
  datasets: {
    datasetsCreate: vi.fn(() => Promise.resolve({ id: "group-0" })),
    datasetsList: vi.fn(() => Promise.resolve({ next: null, results: [] })),
    datasetsRetrieve: vi.fn(({ id }: { id: string }) => Promise.resolve(landed(id))),
  },
  experiments: { experimentsCreate: vi.fn() },
  uploads: {
    uploadsChunkUpdate: vi.fn(({ body, offset }: { body: Blob; offset: number }) =>
      Promise.resolve({ received: offset + body.size })
    ),
    uploadsCreate: vi.fn(() =>
      Promise.resolve({ chunkBytes: 1024, maxBytes: 2048, uploadId: "upload" })
    ),
    uploadsInspectCreate: vi.fn(() => Promise.resolve({ rows: 1 })),
    uploadsRetrieve: vi.fn(() => Promise.resolve({ received: 0 })),
  },
}));
vi.mock("@/client", () => ({ default: api }));

afterEach(cleanup);

it("refuses data that lands as more datasets than a message takes", async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TooltipProvider>
        <HomeComposer onStarted={vi.fn()} projectId="project" />
      </TooltipProvider>
    </QueryClientProvider>
  );
  fireEvent.change(screen.getByLabelText("Attach dataset files"), {
    target: { files: [new File(["a,b\n1,2\n"], "rows.csv")] },
  });
  // Each attached file opens its review; Send waits until it is continued.
  const review = await screen.findByRole("region", { name: "Import rows.csv" });
  const next = within(review).getByRole("button", { name: "Continue" });
  await waitFor(() => expect(next.hasAttribute("disabled")).toBe(false));
  fireEvent.click(next);
  const send = await screen.findByRole("button", { name: "Send" });
  await waitFor(() => expect(send.hasAttribute("disabled")).toBe(false));

  fireEvent.click(send);

  expect(
    await screen.findByText("The attached data is 21 datasets. A message takes at most 20.")
  ).toBeTruthy();
  expect(api.experiments.experimentsCreate).not.toHaveBeenCalled();
});
