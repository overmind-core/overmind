import { type ReactNode, useEffect, useMemo, useState } from "react";

import { useNavigate, useRouterState } from "@tanstack/react-router";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { useSidebar } from "@/components/ui/sidebar";
import { workspaceTabDestination, workspaceTabId } from "@/lib/workspace-navigation";

export { workspaceTabId } from "@/lib/workspace-navigation";

import { useAuthContext } from "@/contexts/auth-context";
import { useRenameDatasetMutation } from "@/hooks/use-datasets";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { acknowledgeLaunchedTab, useLaunchedTabs, withLaunchedTabs } from "@/lib/launched-tabs";
import { nextSessionTab, orderSessionTabs, type SessionTab, SessionTabs } from "./session-tabs";

function workspaceIcon(href: string) {
  const pathname = href.split("?")[0];
  const section = pathname.split("/")[1];
  const marks: Record<string, typeof Icon.finetuning> = {
    evaluations: Icon.evaluations,
    inference: Icon.inferenceTitle,
    observability: Icon.observabilityTitle,
    training: Icon.finetuning,
  };
  const glyphs: Record<string, typeof Icon.home> = {
    agent: Icon.agent,
    capabilities: Icon.capability,
    datasets: Icon.dataset,
    experiments: Icon.ai,
    integrations: Icon.integrations,
    projects: Icon.project,
    settings: Icon.settings,
    telemetry: Icon.chartBar,
  };
  const Mark = marks[section];
  const Glyph = glyphs[section] ?? Icon.home;
  return Mark ? (
    <Mark aria-hidden className="size-4 shrink-0 [image-rendering:pixelated] invert" />
  ) : (
    <Glyph aria-hidden className="size-4 shrink-0" />
  );
}

export interface WorkspaceTab extends SessionTab {
  href: string;
}
export function visitWorkspaceTab(tabs: WorkspaceTab[], tab: WorkspaceTab) {
  const previous = tabs.find((t) => t.id === tab.id);
  if (previous?.href === tab.href && previous.title === tab.title) return tabs;
  return previous ? tabs.map((t) => (t.id === tab.id ? tab : t)) : [...tabs, tab];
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
  actions,
  onClosed,
}: {
  title: string;
  actions?: ReactNode;
  onClosed: (id: string) => void;
}) {
  const { location } = useRouterState();
  const { user } = useAuthContext();
  const navigate = useNavigate();
  const { toggleSidebar } = useSidebar();
  const guard = useGuestGate();
  const renameDataset = useRenameDatasetMutation();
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
  const launched = useLaunchedTabs(user?.id, projectId);
  const visible = withLaunchedTabs(visitWorkspaceTab(tabs, current), launched);
  useEffect(() => {
    setTabs((old) => visitWorkspaceTab(old, current));
  }, [current]);
  useEffect(() => {
    if (launched.some((tab) => tab.id === active)) acknowledgeLaunchedTab(active);
  }, [active, launched]);
  const select = (id: string) => {
    const target = visible.find((t) => t.id === id);
    if (target) void navigate(workspaceTabDestination(target.href));
  };
  return (
    <div className="flex min-w-0 items-end gap-2">
      <Button
        aria-label="Open sidebar"
        className="mb-2 size-[34px] shrink-0 md:hidden"
        onClick={toggleSidebar}
        size="icon"
        variant="secondary"
      >
        <Icon.sidebar />
      </Button>
      <div className="min-w-0 flex-1">
        <SessionTabs
          activeId={active}
          onClose={(id) => {
            if (id === "home") return;
            acknowledgeLaunchedTab(id);
            onClosed(id);
            if (id === active) select(nextSessionTab(visible, id) ?? "home");
            setTabs(visible.filter((t) => t.id !== id));
          }}
          onReorder={(ids) => setTabs(orderSessionTabs(visible, ids))}
          onSelect={select}
          sessions={visible.map((tab) => {
            const datasetId = /^\/datasets\/([^/?#]+)/.exec(tab.href)?.[1];
            return {
              ...tab,
              icon: workspaceIcon(tab.href),
              onRename: datasetId
                ? guard((name: string) =>
                    renameDataset.mutate(
                      { id: datasetId, name },
                      {
                        // A background tab keeps its stored title until it is visited.
                        onSuccess: () =>
                          setTabs((old) =>
                            old.map((item) =>
                              item.id === tab.id ? { ...item, title: name } : item
                            )
                          ),
                      }
                    )
                  )
                : undefined,
              unseen:
                launched.some((item) => item.id === tab.id && item.unseen) && tab.id !== active,
            } satisfies SessionTab;
          })}
        />
      </div>
      {actions}
    </div>
  );
}
