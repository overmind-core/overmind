export function workspaceSection(pathname: string) {
  const section = pathname.split("/").filter(Boolean)[0];
  return section === "capabilities" ? "/agent" : section ? `/${section}` : "/";
}

export function newWorkspaceTab(pathname: string) {
  return `${workspaceSection(pathname)}:${crypto.randomUUID()}`;
}

export function workspaceTabId(pathname: string, search: Record<string, unknown>) {
  if (pathname === "/")
    return typeof search.workspace === "string" ? `chat:${search.workspace}` : "home";
  const section = workspaceSection(pathname);
  return typeof search.workspaceTab === "string" && search.workspaceTab.startsWith(`${section}:`)
    ? search.workspaceTab
    : section;
}
