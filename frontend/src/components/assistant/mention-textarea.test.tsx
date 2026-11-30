// @vitest-environment jsdom
// covers: console-logic
import { useState } from "react";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";

import type { MentionRange } from "@/lib/entity-mentions";
import { MentionTextarea } from "./mention-textarea";

afterEach(cleanup);
it("selects with Enter without submitting, then deletes the mention as a unit", () => {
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
  fireEvent.change(input, { target: { selectionEnd: 1, selectionStart: 1, value: "@" } });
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
