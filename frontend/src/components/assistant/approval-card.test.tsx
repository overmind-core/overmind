// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { ApprovalCard } from "./approval-card";

afterEach(cleanup);

function show(onDecide = vi.fn(() => Promise.resolve())) {
  render(
    <ApprovalCard
      fields={[{ label: "Train · epochs", value: "3 → 5" }]}
      onDecide={onDecide}
      title="Change settings"
    />
  );
  return onDecide;
}

it("approves with no reason", () => {
  const onDecide = show();
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  expect(onDecide).toHaveBeenCalledWith(true, "");
});

it("asks what to do instead before it denies", () => {
  const onDecide = show();
  fireEvent.click(screen.getByRole("button", { name: "Deny" }));
  expect(onDecide).not.toHaveBeenCalled();
  fireEvent.change(screen.getByRole("textbox", { name: "Reason for denying" }), {
    target: { value: "  Keep three epochs.  " },
  });
  fireEvent.click(screen.getByRole("button", { name: "Deny" }));
  expect(onDecide).toHaveBeenCalledWith(false, "Keep three epochs.");
});

it("says so when the decision did not reach the server", async () => {
  show(vi.fn(() => Promise.reject(new Error("offline"))));
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  await waitFor(() =>
    expect(screen.getByRole("alert").textContent).toBe("Couldn't send. Try again.")
  );
});
