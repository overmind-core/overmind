// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import api from "@/client";
import { evaluationPolling } from "@/lib/native-evaluation";
import type { NativeEvaluation } from "@/openapi";
import { NativeEvaluationActions } from "./native-evaluation-actions";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const plan = {
  config: {},
  id: "benchmark",
  state: "running",
} as NativeEvaluation;

function Host() {
  const { data } = useQuery({
    enabled: false,
    initialData: plan,
    queryFn: async () => plan,
    queryKey: ["decision-comparison", plan.id],
  });
  return <NativeEvaluationActions plan={data} />;
}

it("confirms the exact run, keeps cancellation pending and refreshes to the terminal result", async () => {
  const cancelling = {
    ...plan,
    config: { cancellation: { requested_at: "now" } },
    state: "paused",
  };
  const request = vi
    .spyOn(api.nativeEvaluations, "nativeEvaluationsCancelCreate")
    .mockResolvedValue(cancelling);
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <Host />
    </QueryClientProvider>
  );
  fireEvent.click(screen.getByRole("button", { name: "Cancel run" }));
  const dialog = screen.getByRole("alertdialog");
  expect(request).not.toHaveBeenCalled();
  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel run" }));
  expect((await screen.findByRole("status")).textContent).toContain("Cancelling");
  expect(request).toHaveBeenCalledExactlyOnceWith({ id: plan.id });
  expect(evaluationPolling(cancelling)).toBe(true);
  expect(evaluationPolling({ ...plan, state: "paused" })).toBe(false);
  const cancelled = { ...cancelling, state: "cancelled" };
  await act(async () => {
    client.setQueryData(["decision-comparison", plan.id], cancelled);
  });
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  expect(screen.queryByRole("button", { name: "Cancel run" })).toBeNull();
  expect(evaluationPolling(cancelled)).toBe(false);
  client.clear();
});

it("keeps a rejected cancellation visible for retry without reporting success", async () => {
  vi.spyOn(api.nativeEvaluations, "nativeEvaluationsCancelCreate").mockRejectedValue(
    new Error("Could not request cancellation")
  );
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <Host />
    </QueryClientProvider>
  );
  fireEvent.click(screen.getByRole("button", { name: "Cancel run" }));
  fireEvent.click(
    within(screen.getByRole("alertdialog")).getByRole("button", { name: "Cancel run" })
  );
  expect(await screen.findByText("Could not request cancellation")).toBeTruthy();
  expect(screen.getByRole("alertdialog")).toBeTruthy();
  expect(screen.queryByRole("status")).toBeNull();
  expect(client.getQueryData(["decision-comparison", plan.id])).toEqual(plan);
  client.clear();
});
