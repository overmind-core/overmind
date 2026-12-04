// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { ExperimentBlock, ExperimentRevision } from "./document";
import { VersionHistory } from "./version-history";

afterEach(cleanup);

it("keeps version selection and restore in the existing version control", async () => {
  const source: ExperimentBlock = {
    config: { cell: "data" },
    id: "source",
    kind: "data",
    notes: "",
    operation: null,
    position: { x: 0, y: 0 },
    title: "Cases",
  };
  const prepare: ExperimentBlock = {
    ...source,
    id: "prepare",
    kind: "transform",
    title: "Prepare",
  };
  const v1: ExperimentRevision = {
    created_at: "2026-12-01T12:00:00Z",
    document: {
      edges: [{ input: "data", output: "data", source: "source", target: "prepare" }],
      nodes: [source, prepare],
    },
    node_identities: {},
    note: "",
    number: 1,
  };
  const v2 = {
    ...v1,
    document: { edges: [], nodes: [source, { ...prepare, notes: "Revised instructions" }] },
    number: 2,
  };
  const onSelect = vi.fn();
  const onRestore = vi.fn();
  const { rerender } = render(
    <TooltipProvider>
      <VersionHistory
        disabled={false}
        live={2}
        onRestore={onRestore}
        onSelect={onSelect}
        revisions={[v1, v2]}
        selected={2}
      />
    </TooltipProvider>
  );

  expect(screen.getByText("v2 Live")).toBeTruthy();
  fireEvent.keyDown(screen.getByRole("button", { name: "v2" }), { key: "ArrowDown" });
  fireEvent.click(await screen.findByRole("menuitem", { name: /v1/ }));
  expect(onSelect).toHaveBeenCalledWith(v1);
  rerender(
    <TooltipProvider>
      <VersionHistory
        disabled={false}
        live={2}
        onRestore={onRestore}
        onSelect={onSelect}
        revisions={[v1, v2]}
        selected={1}
      />
    </TooltipProvider>
  );
  expect(screen.getByText("v2 Live")).toBeTruthy();
  expect(screen.queryByText("v1 Live")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Restore version 1" }));
  expect(onRestore).toHaveBeenCalledWith(v1);
});
