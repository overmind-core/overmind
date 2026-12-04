// @vitest-environment jsdom
// covers: console-logic
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { ResultActions } from "./assistant-result";
import { AssistantTranscript } from "./assistant-transcript";
import type { AssistantEvent } from "./types";

vi.mock("@tanstack/react-router", () => ({ useRouter: () => ({ history: { push: vi.fn() } }) }));

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    }
  );
  vi.stubGlobal("matchMedia", () => ({ matches: true }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const events: AssistantEvent[] = [
  {
    kind: "user",
    payload: {
      cells: [],
      input: "i1",
      interaction: null,
      text: "How did [@Train](#node=train%201) do?",
      user: 1,
    },
    sequence: 1,
  },
  { kind: "assistant", payload: { calls: [], text: "Loss fell to 0.2." }, sequence: 2 },
];

function show() {
  const handlers = { onDraft: vi.fn(), onNode: vi.fn() };
  render(
    <TooltipProvider>
      <AssistantTranscript
        actions={{} as ResultActions}
        active={false}
        cells={[]}
        draft={null}
        events={events}
        onSelectCell={vi.fn()}
        sent={0}
        teammates={new Map()}
        {...handlers}
      />
    </TooltipProvider>
  );
  return handlers;
}

it("quotes a finished reply into the draft", async () => {
  const { onDraft } = show();
  await screen.findByText("Loss fell to 0.2.");
  fireEvent.click(screen.getByRole("button", { name: "Quote in follow-up" }));
  expect(onDraft).toHaveBeenCalledWith("> Loss fell to 0.2.\n\n");
});

it("shows the canvas step a message mentions", () => {
  const { onNode } = show();
  fireEvent.click(screen.getByRole("link", { name: "@Train" }));
  expect(onNode).toHaveBeenCalledWith("train 1");
});
