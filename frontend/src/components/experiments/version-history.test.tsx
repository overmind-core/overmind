// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { ExperimentRevision } from "@/openapi";
import { VersionHistory } from "./version-history";

afterEach(cleanup);

const revision = (number: number, note = ""): ExperimentRevision => ({
  changes: [{ detail: "Updated Settings", label: "Train" }],
  createdAt: new Date("2026-12-04T10:00:00Z"),
  createdBy: null,
  note,
  number,
  restoredFrom: null,
});

it("restores only an earlier version that is being viewed", () => {
  const onRestore = vi.fn();
  const revisions = [revision(3, "Lower the learning rate"), revision(2)];
  const { rerender } = render(
    <VersionHistory
      disabled={false}
      live={3}
      onRestore={onRestore}
      onSelect={() => {}}
      revisions={revisions}
      selected={null}
    />
  );
  expect(screen.getByText("Lower the learning rate")).toBeTruthy();
  expect(screen.getByText("Version 2")).toBeTruthy();
  expect(screen.queryByRole("button", { name: /Restore/ })).toBeNull();

  rerender(
    <VersionHistory
      disabled={false}
      live={3}
      onRestore={onRestore}
      onSelect={() => {}}
      revisions={revisions}
      selected={2}
    />
  );
  fireEvent.click(screen.getByRole("button", { name: "Restore version 2" }));
  expect(onRestore).toHaveBeenCalledWith(2);
});
