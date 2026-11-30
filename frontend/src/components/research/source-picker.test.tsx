// @vitest-environment jsdom
// covers: console-logic
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { SourcePicker } from "./source-picker";

const api = vi.hoisted(() => ({ sources: vi.fn() }));
vi.mock("@/client", () => ({
  default: { researchExperiments: { researchExperimentsSourcesList: api.sources } },
}));
afterEach(cleanup);
it("collects attachments before applying them and prevents selecting sealed data", async () => {
  const source = {
    available: true,
    id: "train",
    name: "Training cases",
    title: "Train",
    version: 1,
  };
  api.sources.mockResolvedValue([
    source,
    {
      ...source,
      available: false,
      id: "final",
      name: "Final cases",
      reason: "Reserved for final evaluation",
    },
  ]);
  const change = vi.fn();
  const submit = vi.fn((event: React.FormEvent) => event.preventDefault());
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <form onSubmit={submit}>
        <SourcePicker onChange={change} projectId="project" selected={[]} />
      </form>
    </QueryClientProvider>
  );
  fireEvent.click(screen.getByRole("button", { name: "Datasets" }));
  const search = screen.getByRole("textbox", { name: "Search project datasets" });
  fireEvent.change(search, { target: { value: "version 1" } });
  const checkbox = await screen.findByRole("checkbox", { name: "Use Training cases" });
  fireEvent.click(checkbox);
  expect(checkbox.getAttribute("aria-checked")).toBe("true");
  expect(screen.getByRole("checkbox", { name: "Use Final cases" })).toHaveProperty(
    "disabled",
    true
  );
  fireEvent.change(search, { target: { value: " final " } });
  expect(screen.queryByRole("checkbox", { name: "Use Training cases" })).toBeNull();
  expect(change).not.toHaveBeenCalled();
  expect(submit).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  expect(change).toHaveBeenCalledExactlyOnceWith([source]);
  client.clear();
});
