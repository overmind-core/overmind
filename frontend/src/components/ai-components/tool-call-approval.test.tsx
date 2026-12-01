// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { ToolCallApproval, type ToolCallApprovalStatus } from "./tool-call-approval";

afterEach(cleanup);

const card = (status: ToolCallApprovalStatus, onDecide = vi.fn().mockResolvedValue(undefined)) => {
  render(
    <ToolCallApproval
      detail="Download the training set"
      fields={[{ label: "Declared hosts", value: "huggingface.co" }]}
      onDecide={onDecide}
      status={status}
      title="Internet access"
    />
  );
  return onDecide;
};

it("sends an approval", async () => {
  const onDecide = card("pending");
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  await waitFor(() => expect(onDecide).toHaveBeenCalledWith(true, ""));
});

it("denies with the reason the user typed", async () => {
  const onDecide = card("pending");
  fireEvent.click(screen.getByRole("button", { name: "Deny" }));
  expect(onDecide).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText("Reason for denying"), {
    target: { value: " Use project data " },
  });
  fireEvent.click(screen.getByRole("button", { name: "Deny" }));
  await waitFor(() => expect(onDecide).toHaveBeenCalledWith(false, "Use project data"));
});

it("returns to waiting when the decision could not be sent", async () => {
  card("pending", vi.fn().mockRejectedValue(new Error("offline")));
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  expect((await screen.findByRole("alert")).textContent).toContain("Couldn't send");
  expect(screen.getByRole<HTMLButtonElement>("button", { name: "Approve" }).disabled).toBe(false);
});

it("keeps a settled request as a record that reopens what was asked", () => {
  card("denied");
  expect(screen.getByText("Denied")).toBeTruthy();
  const record = screen.getByRole("button", { name: /Show what was asked/ });
  fireEvent.click(record);
  expect(record.getAttribute("aria-expanded")).toBe("true");
});
