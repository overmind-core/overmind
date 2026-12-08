// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { InviteMembers } from "./invite-members";

afterEach(cleanup);
it("deduplicates pasted addresses, leaves out existing access and retains failed invitations", async () => {
  const invite = vi.fn(async (email: string) => {
    if (email === "fail@example.com") throw new Error("Unavailable");
  });
  render(<InviteMembers existing={["already@example.com"]} onInvite={invite} />);
  fireEvent.paste(screen.getByRole("textbox"), {
    clipboardData: {
      getData: () => "ALREADY@example.com, good@example.com; good@example.com\nfail@example.com",
    },
  });
  fireEvent.click(screen.getByRole("button", { name: "Invite 2" }));
  await waitFor(() => expect(invite).toHaveBeenCalledTimes(2));
  await screen.findByRole("alert");
  await waitFor(() =>
    expect(screen.queryByRole("button", { name: "Remove good@example.com" })).toBeNull()
  );
  expect(screen.getByRole("button", { name: "Remove fail@example.com" })).toBeTruthy();
});
it("keeps invalid pasted tokens editable and blocks submission until corrected", () => {
  render(<InviteMembers existing={[]} onInvite={vi.fn()} />);
  fireEvent.paste(screen.getByRole("textbox"), {
    clipboardData: { getData: () => "broken good@example.com" },
  });
  expect(screen.getByRole("button", { name: "Invite 2" }).hasAttribute("disabled")).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "broken" }));
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "fixed@example.com" } });
  fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" });
  expect(screen.getByRole("button", { name: "Invite 2" }).hasAttribute("disabled")).toBe(false);
});
