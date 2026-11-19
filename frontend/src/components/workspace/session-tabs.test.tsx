// @vitest-environment jsdom
// covers: console-logic
import { useState } from "react";

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { nextSessionTab, orderSessionTabs, SessionTabs } from "./session-tabs";
import { readWorkspaceTabs, visitWorkspaceTab, workspaceTabId } from "./workspace-tabs";

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
const initial = [
  { id: "home", pinned: true, title: "Home" },
  { id: "data", title: "Data" },
  { id: "eval", title: "Evaluation" },
];
function Tabs() {
  const [tabs, setTabs] = useState(initial),
    [active, setActive] = useState("home");
  return (
    <TooltipProvider>
      <SessionTabs
        activeId={active}
        onClose={(id) => {
          if (id === active) setActive(nextSessionTab(tabs, id) ?? "home");
          setTabs(tabs.filter((t) => t.id !== id));
        }}
        onNew={() => setTabs([...tabs, { id: "new", title: "New chat" }])}
        onRename={(id, title) => setTabs(tabs.map((t) => (t.id === id ? { ...t, title } : t)))}
        onReorder={(ids) => setTabs(orderSessionTabs(tabs, ids))}
        onSelect={setActive}
        sessions={tabs}
      />
    </TooltipProvider>
  );
}
describe("Workspace navigation", () => {
  it("keeps Home pinned while closing and navigating ordinary tabs", () => {
    render(<Tabs />);
    const home = screen.getByRole("tab", { name: "Home" });
    fireEvent.keyDown(home, { key: "Delete" });
    expect(screen.queryByRole("button", { name: "Close Home" })).toBeNull();
    fireEvent.keyDown(home, { key: "ArrowRight" });
    expect(screen.getByRole("tab", { name: "Data" }).getAttribute("aria-selected")).toBe("true");
    fireEvent.click(screen.getByRole("button", { name: "Close Data" }));
    expect(screen.getByRole("tab", { name: "Evaluation" }).getAttribute("aria-selected")).toBe(
      "true"
    );
    fireEvent.keyDown(screen.getByRole("tab", { name: "Evaluation" }), { key: "Home" });
    expect(home.getAttribute("aria-selected")).toBe("true");
  });
  it("renames a tab without losing it and prevents reordering ahead of Home", () => {
    render(<Tabs />);
    fireEvent.doubleClick(screen.getByRole("tab", { name: "Data" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Tab title" }), {
      target: { value: "Source data" },
    });
    fireEvent.keyDown(screen.getByRole("textbox", { name: "Tab title" }), { key: "Enter" });
    expect(screen.getByRole("tab", { name: "Source data" })).toBeTruthy();
    expect(orderSessionTabs(initial, ["eval", "data", "home"]).map((t) => t.id)).toEqual([
      "home",
      "eval",
      "data",
    ]);
  });
  it("updates filter URLs in place while retaining distinct training runs and chat tabs", () => {
    const tab = { href: "/observability?page=1", id: "/observability", title: "Observability" };
    expect(visitWorkspaceTab([tab], { ...tab, href: "/observability?page=2" })).toEqual([
      { ...tab, href: "/observability?page=2" },
    ]);
    expect(workspaceTabId("/training", { groupId: "one" })).not.toBe(
      workspaceTabId("/training", { groupId: "two" })
    );
    expect(workspaceTabId("/", {})).toBe("home");
    expect(workspaceTabId("/", { workspace: "one" })).not.toBe("home");
    expect(nextSessionTab(initial, "missing")).toBeUndefined();
  });
});

it("restores only safe tabs from the same project and keeps Home first", () => {
  const home = { href: "/?projectId=p", id: "home", pinned: true, title: "Home" };
  const saved = JSON.stringify([
    { href: "/datasets?projectId=p", id: "/datasets", title: "Data" },
    { href: "/training?projectId=q", id: "/training", title: "Other project" },
    { href: "//example.com", id: "/evil", title: "External" },
  ]);
  expect(readWorkspaceTabs(saved, home).map((tab) => tab.id)).toEqual(["home", "/datasets"]);
  expect(readWorkspaceTabs("broken", home)).toEqual([home]);
});
