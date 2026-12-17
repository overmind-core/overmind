// @vitest-environment jsdom
// covers: console-logic
import { useState } from "react";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import type { MentionRange } from "@/lib/entity-mentions";
import { MentionTextarea } from "./mention-textarea";

afterEach(cleanup);
function renderDraft() {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  for (const group of ["Datasets", "Capabilities", "Evaluations", "Benchmarks"]) {
    client.setQueryData(
      ["mention-entities", "project", group, ""],
      group === "Datasets"
        ? [{ group, href: "/datasets/one?projectId=project", id: "one", label: "Data" }]
        : []
    );
  }
  HTMLElement.prototype.scrollIntoView = () => {};
  function Draft() {
    const [value, setValue] = useState("");
    const [refs, setRefs] = useState<MentionRange[]>([]);
    return (
      <MentionTextarea
        aria-label="Message"
        onReferencesChange={setRefs}
        onValueChange={setValue}
        projectId="project"
        references={refs}
        value={value}
      />
    );
  }
  render(
    <QueryClientProvider client={client}>
      <Draft />
    </QueryClientProvider>
  );
  const input = screen.getByRole("combobox", { name: "Message" }) as HTMLTextAreaElement;
  return { client, input };
}

it("selects with Enter without submitting, then deletes the mention as a unit", () => {
  const { client, input } = renderDraft();
  fireEvent.change(input, { target: { selectionEnd: 1, selectionStart: 1, value: "@" } });
  fireEvent.click(screen.getByRole("option", { name: "Datasets" }));
  expect(screen.getByRole("option", { name: "Data, Datasets, one" })).toBeDefined();
  fireEvent.keyDown(input, { key: "Enter" });
  expect(input.value).toBe("@Data ");
  expect(screen.getByText("Data").getAttribute("data-slot")).toBe("chat-inline-citation");
  input.setSelectionRange(5, 5);
  fireEvent.keyDown(input, { key: "Backspace" });
  expect(input.value).toBe(" ");
  expect(screen.queryByText("Data")).toBeNull();
  client.clear();
});

it("suspends browser corrections while the draft contains a source chip", () => {
  const { client, input } = renderDraft();
  fireEvent.change(input, { target: { value: "@" } });
  fireEvent.click(screen.getByRole("option", { name: "Datasets" }));
  fireEvent.keyDown(input, { key: "Enter" });
  expect(input.getAttribute("spellcheck")).toBe("false");
  expect(input.getAttribute("autocorrect")).toBe("off");
  fireEvent.change(input, { target: { value: "" } });
  expect(input.hasAttribute("spellcheck")).toBe(false);
  expect(input.hasAttribute("autocorrect")).toBe(false);
  client.clear();
});

it("opens a skill after a linked source and keeps the source in the editable draft", () => {
  const { client, input } = renderDraft();
  fireEvent.change(input, { target: { value: "@" } });
  fireEvent.keyDown(input, { key: "ArrowDown" });
  fireEvent.keyDown(input, { key: "Enter" });
  fireEvent.keyDown(input, { key: "Tab" });
  expect(input.value).toBe("@Data ");
  fireEvent.change(input, { target: { value: `${input.value}/comp` } });
  expect(screen.getByRole("listbox", { name: "Skills" })).toBeDefined();
  fireEvent.keyDown(input, { key: "Enter" });
  expect(input.value).toMatch(/^@Data Compare/);
  expect(screen.getByText("Data")).toBeDefined();
  expect(screen.queryByRole("listbox")).toBeNull();
  client.clear();
});

it("returns from a source group and dismisses the menu without changing the draft", () => {
  const { client, input } = renderDraft();
  fireEvent.change(input, { target: { value: "Find @" } });
  fireEvent.click(screen.getByRole("option", { name: "Datasets" }));
  fireEvent.keyDown(input, { key: "Backspace" });
  expect(screen.getByRole("option", { name: "Datasets" }).getAttribute("aria-selected")).toBe(
    "true"
  );
  fireEvent.keyDown(input, { key: "Escape" });
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(input.value).toBe("Find @");
  client.clear();
});

it("mentions connected integrations and excludes disabled or disconnected services", () => {
  const { client, input } = renderDraft();
  client.setQueryData(["mention-entities", "project", "Integrations", ""], []);
  client.setQueryData(["slack-integration", "project"], { connected: false });
  client.setQueryData(["mcp-connections", "project"], {
    connections: [{ connected: true, enabled: false, provider: "huggingface" }],
  });
  fireEvent.change(input, { target: { value: "@" } });
  fireEvent.click(screen.getByRole("option", { name: "Integrations" }));
  expect(screen.queryAllByRole("option")).toHaveLength(0);
  fireEvent.keyDown(input, { key: "Backspace" });
  client.setQueryData(["mcp-connections", "project"], {
    connections: [{ connected: true, enabled: true, provider: "huggingface" }],
  });
  fireEvent.click(screen.getByRole("option", { name: "Integrations" }));
  fireEvent.click(screen.getByRole("option", { name: "Hugging Face, Integrations" }));
  expect(input.value).toBe("@Hugging Face ");
  expect(screen.getByText("Hugging Face").getAttribute("data-slot")).toBe("chat-inline-citation");
  client.clear();
});

it("keeps trace investigation available as a skill without offering traces as sources", () => {
  const { client, input } = renderDraft();
  fireEvent.change(input, { target: { value: "@" } });
  expect(screen.getByRole("listbox", { name: "Sources" })).toBeDefined();
  expect(screen.queryByRole("option", { name: /traces/i })).toBeNull();
  fireEvent.change(input, { target: { value: "/investigate" } });
  expect(screen.getByRole("option", { name: /investigate traces/i })).toBeDefined();
  client.clear();
});

it("continues typing after the selected source in the middle of a message", () => {
  const { client, input } = renderDraft();
  input.focus();
  fireEvent.change(input, { target: { selectionEnd: 5, selectionStart: 5, value: "Use @ today" } });
  fireEvent.click(screen.getByRole("option", { name: "Datasets" }));
  expect(fireEvent.keyDown(input, { key: "Enter" })).toBe(false);
  expect(input.value).toBe("Use @Data today");
  expect(document.activeElement).toBe(input);
  expect(input.selectionStart).toBe("Use @Data ".length);
  expect(input.selectionEnd).toBe(input.selectionStart);
  client.clear();
});
