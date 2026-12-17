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
  it("exposes running and unread states without changing the tab title", () => {
    render(
      <TooltipProvider>
        <SessionTabs
          activeId="home"
          onClose={() => {}}
          onReorder={() => {}}
          onSelect={() => {}}
          sessions={[
            { id: "home", pinned: true, title: "Home" },
            { id: "run", running: true, title: "Training run", unseen: true },
          ]}
        />
      </TooltipProvider>
    );
    const tab = screen.getByRole("tab", { name: "Training run" });
    expect(tab.closest("[data-unseen]")?.getAttribute("data-unseen")).toBe("true");
    expect(tab.getAttribute("aria-description")).toBe("Running, Unread");
  });
  it("renames a tab in place only when the tab accepts a new title", () => {
    const onRename = vi.fn();
    render(
      <TooltipProvider>
        <SessionTabs
          activeId="data"
          onClose={() => {}}
          onReorder={() => {}}
          onSelect={() => {}}
          sessions={[
            { id: "home", pinned: true, title: "Home" },
            { id: "data", onRename, title: "Tickets" },
          ]}
        />
      </TooltipProvider>
    );
    fireEvent.doubleClick(screen.getByRole("tab", { name: "Home" }));
    expect(screen.queryByRole("textbox")).toBeNull();

    fireEvent.doubleClick(screen.getByRole("tab", { name: "Tickets" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Discarded" } });
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Escape" });
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(onRename).not.toHaveBeenCalled();

    fireEvent.keyDown(screen.getByRole("tab", { name: "Tickets" }), { key: "F2" });
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "  Support tickets " } });
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" });
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(onRename).toHaveBeenCalledExactlyOnceWith("Support tickets");
  });
  it("does not rename tabs on double-click or F2 and keeps Home first", () => {
    render(<Tabs />);
    fireEvent.doubleClick(screen.getByRole("tab", { name: "Data" }));
    fireEvent.keyDown(screen.getByRole("tab", { name: "Data" }), { key: "F2" });
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.getByRole("tab", { name: "Data" })).toBeTruthy();
    expect(orderSessionTabs(initial, ["eval", "data", "home"]).map((t) => t.id)).toEqual([
      "home",
      "eval",
      "data",
    ]);
  });
  it("keeps section drill-down in one tab and separates only explicitly opened tabs", () => {
    const tab = { href: "/observability?page=1", id: "/observability", title: "Observability" };
    expect(visitWorkspaceTab([tab], { ...tab, href: "/observability?page=2" })).toEqual([
      { ...tab, href: "/observability?page=2" },
    ]);
    expect(workspaceTabId("/training", { groupId: "one" })).toBe(
      workspaceTabId("/training", { groupId: "two" })
    );
    expect(workspaceTabId("/datasets/one", {})).toBe(workspaceTabId("/datasets", {}));
    expect(workspaceTabId("/capabilities/one", {})).toBe(workspaceTabId("/agent", {}));
    const explicit = { workspaceTab: "/training:independent" };
    expect(workspaceTabId("/training", { ...explicit, groupId: "one" })).toBe(
      explicit.workspaceTab
    );
    expect(workspaceTabId("/training", explicit)).not.toBe(workspaceTabId("/training", {}));
    expect(workspaceTabId("/datasets", explicit)).toBe("/datasets");
    const list = { href: "/training?page=2", id: "/training", title: "Training" };
    const detail = {
      href: "/training?groupId=one",
      id: workspaceTabId("/training", { groupId: "one" }),
      title: "Run one",
    };
    expect(visitWorkspaceTab([list], detail)).toEqual([detail]);
    expect(visitWorkspaceTab([list], { ...detail, id: explicit.workspaceTab })).toHaveLength(2);
    expect(workspaceTabId("/", {})).toBe("home");
    expect(workspaceTabId("/", { chat: "saved" })).not.toBe("home");
    expect(workspaceTabId("/", { chat: "saved", workspace: "one" })).toBe(
      workspaceTabId("/", { workspace: "one" })
    );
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
