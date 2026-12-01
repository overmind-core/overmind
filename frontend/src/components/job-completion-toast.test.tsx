// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { RunningJobItem } from "@/lib/running-jobs";
import { JobCompletionToast } from "./job-completion-toast";

afterEach(cleanup);
it("keeps failed and completed destinations in a grouped completion toast", () => {
  const jobs: RunningJobItem[] = [
    {
      id: "one",
      key: "eval:one",
      kind: "eval",
      startedAt: "",
      status: "completed",
      title: "Baseline",
    },
    {
      id: "two",
      key: "eval:two",
      kind: "eval",
      startedAt: "",
      status: "failed",
      title: "Candidate",
    },
  ];
  const view = vi.fn(),
    dismiss = vi.fn();
  render(<JobCompletionToast jobs={jobs} onDismiss={dismiss} onView={view} />);
  fireEvent.click(screen.getByRole("button", { name: "Candidate · failed" }));
  expect(view).toHaveBeenCalledWith(jobs[1]);
  expect(dismiss).toHaveBeenCalledOnce();
});
