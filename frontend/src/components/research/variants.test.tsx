// @vitest-environment jsdom
// covers: console-logic
import { useState } from "react";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { VariantsEditor } from "./variants";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
it("keeps candidate identity and values when removing another row and focuses additions", async () => {
  vi.stubGlobal("CSS", { escape: (value: string) => value });
  let saved!: Parameters<typeof VariantsEditor>[0]["config"];
  function Editor() {
    const [config, setConfig] = useState<Parameters<typeof VariantsEditor>[0]["config"]>({
      bindings: [{ rate: 0.1 }, { rate: 0.2 }],
      keys: ["one", "two"],
      labels: { one: "A", two: "B" },
      recipe: { edges: [], nodes: [], parameters: { rate: { default: 0.1, type: "number" } } },
    });
    saved = config;
    return (
      <VariantsEditor config={config} locked={false} onChange={setConfig} projectId="project" />
    );
  }
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <Editor />
    </QueryClientProvider>
  );
  fireEvent.change(screen.getByRole("textbox", { name: "B rate" }), { target: { value: "0.3" } });
  fireEvent.click(screen.getByRole("button", { name: "Remove A" }));
  await waitFor(() => expect(saved.keys).toEqual(["two"]));
  expect(saved.bindings).toEqual([{ rate: 0.3 }]);
  fireEvent.click(screen.getByRole("button", { name: "Add candidate" }));
  await waitFor(() =>
    expect(screen.getByRole("textbox", { name: "Candidate 2 name" })).toBe(document.activeElement)
  );
  expect(saved.keys?.[0]).toBe("two");
  expect(saved.keys?.[1]).not.toBe("one");
  client.clear();
});
