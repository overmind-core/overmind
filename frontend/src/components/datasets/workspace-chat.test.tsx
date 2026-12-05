// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { useWorkshopRuntime } from "./workshop-conversation";
import { WorkspaceChat } from "./workspace-chat";

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
  vi.stubGlobal("matchMedia", () => ({
    addEventListener() {},
    matches: false,
    removeEventListener() {},
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function Chat({
  activity,
  active = false,
  completions,
}: {
  activity: string;
  active?: boolean;
  completions?: string[];
}) {
  const runtime = useWorkshopRuntime([], { isRunning: active, onNew: async () => {} });
  return (
    <TooltipProvider>
      <WorkspaceChat
        active={active}
        collapsedActivity={activity}
        completions={completions}
        controlling={false}
        conversation={<p>Conversation history</p>}
        queueing={false}
        runtime={runtime}
        sendDisabled={false}
        sendHint="Send"
        sending={false}
        status={activity}
        stopping={false}
      />
    </TooltipProvider>
  );
}

it("keeps the activity bar compact while typing and retains its draft across expansion", () => {
  const view = render(<Chat active activity="Inspecting the data" />);
  const region = screen.getByRole("region", { name: "Workshop chat" });
  const field = screen.getByRole("textbox") as HTMLTextAreaElement;
  fireEvent.mouseEnter(region);
  field.focus();
  fireEvent.change(field, { target: { value: "Explain the results" } });
  expect(region.getAttribute("data-compact")).toBe("true");
  expect(field.value).toBe("Explain the results");
  view.rerender(<Chat activity="Complete" />);
  expect(field.value).toBe("Explain the results");
  fireEvent.click(screen.getByRole("button", { name: "Open chat" }));
  expect(screen.getByText("Conversation history")).toBeTruthy();
  expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("Explain the results");
  fireEvent.click(screen.getByRole("button", { name: "Minimize chat" }));
  expect(region.getAttribute("data-compact")).toBe("true");
  expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("Explain the results");
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "" } });
  expect(screen.getByRole("textbox").getAttribute("placeholder")).toBe("Complete");
});

it("offers a contextual next step and accepts it with Tab without sending", async () => {
  render(<Chat activity="Complete" completions={["Check the survival split for leakage."]} />);
  const field = screen.getByRole("textbox") as HTMLTextAreaElement;
  fireEvent.focus(field);
  field.focus();
  fireEvent.select(field);
  await waitFor(() => expect(screen.getByText("Tab")).toBeTruthy());
  expect(field.value).toBe("");
  fireEvent.keyDown(field, { key: "Tab" });
  expect(field.value).toBe("Check the survival split for leakage.");
});
