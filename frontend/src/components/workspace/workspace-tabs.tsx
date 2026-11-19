import { useEffect, useMemo, useState } from "react";

import { useNavigate, useRouterState } from "@tanstack/react-router";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { useSidebar } from "@/components/ui/sidebar";
import { useAuthContext } from "@/contexts/auth-context";
import { nextSessionTab, orderSessionTabs, type SessionTab, SessionTabs } from "./session-tabs";

export interface WorkspaceTab extends SessionTab {
  href: string;
  renamed?: boolean;
}
export function workspaceTabId(pathname: string, search: Record<string, unknown>) {
  if (pathname === "/")
    return typeof search.workspace === "string" ? `chat:${search.workspace}` : "home";
  return (
    pathname.replace(/\/$/, "") + (typeof search.groupId === "string" ? `:${search.groupId}` : "")
  );
}
export function visitWorkspaceTab(tabs: WorkspaceTab[], tab: WorkspaceTab) {
  const previous = tabs.find((t) => t.id === tab.id);
  if (previous?.href === tab.href && (previous.renamed || previous.title === tab.title))
    return tabs;
  return previous
    ? tabs.map((t) =>
        t.id === tab.id ? { ...tab, renamed: t.renamed, title: t.renamed ? t.title : tab.title } : t
      )
    : [...tabs, tab];
}
export function readWorkspaceTabs(raw: string | null, home: WorkspaceTab): WorkspaceTab[] {
  try {
    const value: unknown = JSON.parse(raw ?? "null");
    if (!Array.isArray(value)) return [home];
    const tabs: WorkspaceTab[] = [];
    for (const item of value) {
      if (
        !item ||
        typeof item.id !== "string" ||
        typeof item.title !== "string" ||
        typeof item.href !== "string"
      )
        continue;
      if (!item.href.startsWith("/") || item.href.startsWith("//") || item.href.includes("\\"))
        continue;
      const url = new URL(item.href, "http://workspace.local");
      if (workspaceTabId(url.pathname, Object.fromEntries(url.searchParams)) !== item.id) continue;
      const homeUrl = new URL(home.href, "http://workspace.local");
      if (url.searchParams.get("projectId") !== homeUrl.searchParams.get("projectId")) continue;
      if (tabs.some((tab) => tab.id === item.id)) continue;
      tabs.push({
        href: item.href,
        id: item.id,
        pinned: item.id === "home",
        renamed: item.id !== "home" && item.renamed === true,
        title: item.id === "home" ? "Home" : item.title.slice(0, 100),
      });
    }
    return [
      tabs.find((tab) => tab.id === "home") ?? home,
      ...tabs.filter((tab) => tab.id !== "home"),
    ];
  } catch {
    return [home];
  }
}
export function WorkspaceTabs({
  title,
  onClosed,
}: {
  title: string;
  onClosed: (id: string) => void;
}) {
  const { location } = useRouterState();
  const { user } = useAuthContext();
  const navigate = useNavigate();
  const { toggleSidebar } = useSidebar();
  const search = location.search as Record<string, unknown>;
  const projectId = typeof search.projectId === "string" ? search.projectId : undefined;
  const homeHref = projectId ? `/?projectId=${encodeURIComponent(projectId)}` : "/";
  const home: WorkspaceTab = { href: homeHref, id: "home", pinned: true, title: "Home" };
  const active = workspaceTabId(location.pathname, search);
  const current = useMemo<WorkspaceTab>(
    () => ({
      href: location.href,
      id: active,
      pinned: active === "home",
      title: active === "home" ? "Home" : active.startsWith("chat:") ? "New chat" : title,
    }),
    [active, location.href, title]
  );
  const storageKey = `workspace-tabs:${user?.id ?? "guest"}:${projectId ?? "none"}`;
  const [tabs, setTabs] = useState<WorkspaceTab[]>(() => {
    try {
      return visitWorkspaceTab(
        readWorkspaceTabs(sessionStorage.getItem(storageKey), home),
        current
      );
    } catch {
      return visitWorkspaceTab([home], current);
    }
  });
  useEffect(() => {
    try {
      sessionStorage.setItem(storageKey, JSON.stringify(tabs));
    } catch {
      /* Browsers can disable session storage. */
    }
  }, [storageKey, tabs]);
  const visible = visitWorkspaceTab(tabs, current);
  useEffect(() => {
    setTabs((old) => visitWorkspaceTab(old, current));
  }, [current]);
  const select = (id: string) => {
    const target = visible.find((t) => t.id === id);
    if (target) void navigate({ href: target.href });
  };
  return (
    <div className="flex min-w-0 items-end border-b border-border bg-sidebar">
      <Button
        aria-label="Open sidebar"
        className="mb-1 shrink-0 md:hidden"
        onClick={toggleSidebar}
        size="icon-sm"
        variant="ghost"
      >
        <Icon.panelLeftOpen />
      </Button>
      <div className="min-w-0 flex-1">
        <SessionTabs
          activeId={active}
          onClose={(id) => {
            if (id === "home") return;
            onClosed(id);
            if (id === active) select(nextSessionTab(visible, id) ?? "home");
            setTabs(visible.filter((t) => t.id !== id));
          }}
          onNew={() =>
            void navigate({ search: { projectId, workspace: crypto.randomUUID() }, to: "/" })
          }
          onRename={(id, name) =>
            setTabs(
              visible.map((t) =>
                t.id === id && !t.pinned ? { ...t, renamed: true, title: name } : t
              )
            )
          }
          onReorder={(ids) => setTabs(orderSessionTabs(visible, ids))}
          onSelect={select}
          sessions={visible}
        />
      </div>
    </div>
  );
}
