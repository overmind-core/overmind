// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { StepPicker } from "./step-picker";

afterEach(cleanup);
it("filters steps and selects by keyboard without admitting a disabled operation", () => {
  const pick = vi.fn();
  const close = vi.fn();
  render(
    <StepPicker
      autoFocus={false}
      items={[
        { description: "Fit a candidate", id: "train", kind: "model", title: "Train" },
        { description: "Score predictions", id: "eval", kind: "condition", title: "Evaluate" },
        { disabledReason: "No qualified model", id: "publish", kind: "handoff", title: "Publish" },
      ]}
      onClose={close}
      onPick={pick}
    />
  );
  const input = screen.getByRole("combobox");
  fireEvent.change(input, { target: { value: "score" } });
  expect(screen.queryByRole("option", { name: /Fit a candidate/ })).toBeNull();
  fireEvent.keyDown(input, { key: "Enter" });
  expect(pick).toHaveBeenCalledWith(expect.objectContaining({ id: "eval" }));
  fireEvent.change(input, { target: { value: "publish" } });
  fireEvent.keyDown(input, { key: "Enter" });
  expect(pick).toHaveBeenCalledTimes(1);
  fireEvent.keyDown(input, { key: "Escape" });
  expect(close).toHaveBeenCalledOnce();
});
