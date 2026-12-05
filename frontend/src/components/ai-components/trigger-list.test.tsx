// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TriggerList } from "./trigger-list";

afterEach(cleanup);
it("opens the selected trigger and toggles it without opening the editor", () => {
  const onOpen = vi.fn();
  const onToggle = vi.fn();
  const onAdd = vi.fn();
  render(
    <TriggerList
      onAdd={onAdd}
      onOpen={onOpen}
      onToggle={onToggle}
      triggers={[{ enabled: true, id: "release", title: "OpenRouter adds a model" }]}
    />
  );
  fireEvent.click(screen.getByRole("button", { name: "OpenRouter adds a model" }));
  expect(onOpen).toHaveBeenCalledExactlyOnceWith("release");
  fireEvent.click(screen.getByRole("switch"));
  expect(onToggle).toHaveBeenCalledExactlyOnceWith("release", false);
  expect(onOpen).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "Add trigger" }));
  expect(onAdd).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("button", { name: /run|retry/i })).toBeNull();
});
it("opens the event editor from an empty list", () => {
  const onAdd = vi.fn();
  render(<TriggerList onAdd={onAdd} onOpen={vi.fn()} onToggle={vi.fn()} triggers={[]} />);
  fireEvent.click(screen.getByRole("button", { name: "Add an app event" }));
  expect(onAdd).toHaveBeenCalledTimes(1);
});
