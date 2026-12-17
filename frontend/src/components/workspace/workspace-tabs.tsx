import { useEffect, useMemo, useState } from "react";

import { useNavigate, useRouterState } from "@tanstack/react-router";

import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { useSidebar } from "@/components/ui/sidebar";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { sessionStore } from "@/lib/storage";
import { workspaceTabDestination, workspaceTabId } from "@/lib/workspace-navigation";

export { workspaceTabId } from "@/lib/workspace-navigation";

import { useAuthContext } from "@/contexts/auth-context";
import { useRenameDatasetMutation } from "@/hooks/use-datasets";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { acknowledgeLaunchedTab, useLaunchedTabs, withLaunchedTabs } from "@/lib/launched-tabs";
import { nextSessionTab, orderSessionTabs, type SessionTab, SessionTabs } from "./session-tabs";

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
export type WorkspaceSession = Pick<SessionTab, "title" | "running">;

export function WorkspaceTabs({
  title,
  onClosed,
  sessions,
}: {
  title: string;
  onClosed: (id: string) => void;
  sessions: Record<string, WorkspaceSession>;
}) {
  const { location } = useRouterState();
  const { user, isGuest } = useAuthContext();
  const navigate = useNavigate();
  const { toggleSidebar } = useSidebar();
  const guard = useGuestGate();
  const renameDataset = useRenameDatasetMutation();
  const search = location.search as Record<string, unknown>;
  const projectId = typeof search.projectId === "string" ? search.projectId : undefined;
  const homeHref = projectId ? `/?projectId=${encodeURIComponent(projectId)}` : "/";
  const home: WorkspaceTab = { href: homeHref, id: "home", pinned: true, title: "Home" };
  const active = workspaceTabId(location.pathname, search);
  const tabTitle = active.startsWith("chat:")
    ? (sessions[`${projectId}:${active}`]?.title ?? "New chat")
    : title;
  const current = useMemo<WorkspaceTab>(
    () => ({
      href: location.href,
      id: active,
      pinned: active === "home",
      title: active === "home" ? "Home" : tabTitle,
    }),
    [active, location.href, tabTitle]
  );
  const storageKey = `workspace-tabs:${user?.id ?? "guest"}:${projectId ?? "none"}`;
  const [tabs, setTabs] = useState<WorkspaceTab[]>(() =>
    visitWorkspaceTab(readWorkspaceTabs(sessionStore.get(storageKey), home), current)
  );
  useEffect(() => {
    sessionStore.set(storageKey, JSON.stringify(tabs));
  }, [storageKey, tabs]);
  const launched = useLaunchedTabs(user?.id, projectId);
  const visible = withLaunchedTabs(visitWorkspaceTab(tabs, current), launched);
  useEffect(() => {
    setTabs((old) => visitWorkspaceTab(old, current));
  }, [current]);
  useEffect(() => {
    if (launched.some((tab) => tab.id === active)) acknowledgeLaunchedTab(active);
  }, [active, launched]);
  const newChat =
    !isGuest && projectId
      ? () => void navigate({ search: { projectId, workspace: crypto.randomUUID() }, to: "/" })
      : undefined;
  const select = (id: string) => {
    const target = visible.find((t) => t.id === id);
    if (target) void navigate(workspaceTabDestination(target.href));
  };
  return (
    <div className="flex min-w-0 flex-1 items-center gap-1 rounded-md bg-foreground/[0.06] p-1">
      <Button
        aria-label="Open sidebar"
        className="shrink-0 md:hidden"
        onClick={toggleSidebar}
        size="icon-sm"
        variant="ghost"
      >
        <Icon.sidebar />
      </Button>
      <div className="flex min-w-0 items-center gap-1">
        <SessionTabs
          activeId={active}
          onClose={(id) => {
            if (id === "home") return;
            acknowledgeLaunchedTab(id);
            onClosed(id);
            if (id === active) select(nextSessionTab(visible, id) ?? "home");
            setTabs(visible.filter((t) => t.id !== id));
          }}
          onNew={newChat}
          onReorder={(ids) => setTabs(orderSessionTabs(visible, ids))}
          onSelect={select}
          sessions={visible.map((tab) => {
            const datasetId = /^\/datasets\/([^/?#]+)/.exec(tab.href)?.[1];
            const session = sessions[`${projectId}:${tab.id}`];
            return {
              ...tab,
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
              running: session?.running,
              title: tab.pinned ? tab.title : (session?.title ?? tab.title),
              unseen:
                launched.some((item) => item.id === tab.id && item.unseen) && tab.id !== active,
            } satisfies SessionTab;
          })}
        />
        {newChat ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                aria-label="New chat"
                className="text-muted-foreground active:scale-[0.96]"
                onClick={newChat}
                size="icon"
                variant="ghost"
              >
                <Icon.add className="size-3.5" />
              </Button>
            </TooltipTrigger>
            <TooltipContent>New chat</TooltipContent>
          </Tooltip>
        ) : null}
      </div>
    </div>
  );
}
