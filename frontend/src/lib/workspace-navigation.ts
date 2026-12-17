import { defaultParseSearch, redirect, type SearchMiddleware } from "@tanstack/react-router";

export function workspaceSection(pathname: string) {
  const section = pathname.split("/").filter(Boolean)[0];
  return section === "capabilities" ? "/agent" : section ? `/${section}` : "/";
}

export function newWorkspaceTab(pathname: string) {
  return `${workspaceSection(pathname)}:${crypto.randomUUID()}`;
}

export function workspaceTabId(pathname: string, search: Record<string, unknown>) {
  if (pathname === "/") {
    const session = search.workspace ?? search.chat;
    return typeof session === "string" ? `chat:${session}` : "home";
  }
  const section = workspaceSection(pathname);
  return typeof search.workspaceTab === "string" && search.workspaceTab.startsWith(`${section}:`)
    ? search.workspaceTab
    : section;
}

export function clearStaleWorkspaceTab(location: {
  pathname: string;
  search: Record<string, unknown>;
  hash: string;
}) {
  const tab = location.search.workspaceTab;
  if (typeof tab === "string" && !tab.startsWith(`${workspaceSection(location.pathname)}:`)) {
    throw redirect({
      hash: location.hash,
      replace: true,
      search: { ...location.search, workspaceTab: undefined },
      to: location.pathname,
    });
  }
}

export function retainWorkspaceTab<T extends object>(section: string): SearchMiddleware<T> {
  return ({ search, next }) => {
    const result = next(search);
    const tab = "workspaceTab" in search ? search.workspaceTab : undefined;
    if (!("workspaceTab" in result) && typeof tab === "string" && tab.startsWith(`${section}:`)) {
      return { ...result, workspaceTab: tab };
    }
    return result;
  };
}

export function workspaceTabDestination(href: string) {
  const url = new URL(href, "http://workspace.local");
  return {
    hash: url.hash.slice(1),
    search: { workspaceTab: undefined, ...defaultParseSearch(url.search) },
    to: url.pathname,
  };
}
