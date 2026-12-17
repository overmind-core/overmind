import { type CSSProperties, useCallback, useEffect, useRef, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import {
  createFileRoute,
  Navigate,
  Outlet,
  redirect,
  useNavigate,
  useRouterState,
} from "@tanstack/react-router";

import apiClient from "@/client";
import { AgentFeedbackNotice } from "@/components/agent-feedback";
import { OutOfCreditsDialog } from "@/components/billing/out-of-credits-dialog";
import { ConnectionScene } from "@/components/connection-scene";
import { WorkshopSidebar } from "@/components/datasets/workshop-sidebar";
import { CreateAccountDialog } from "@/components/guest/create-account-dialog";
import { AuthenticationLoadingState } from "@/components/route-error";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { ResizeHandle } from "@/components/ui/resize-handle";
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { AgentRunsSidebar } from "@/components/workspace/agent-runs-sidebar";
import { AgentSidebar } from "@/components/workspace/agent-sidebar";
import { HomeWorkspace } from "@/components/workspace/home-workspace";
import { WorkspaceChatPanelContext } from "@/components/workspace/workspace-chat-panel";
import { type WorkspaceSession, WorkspaceTabs } from "@/components/workspace/workspace-tabs";
import { useAuthContext } from "@/contexts/auth-context";
import { WorkshopSidebarContext } from "@/contexts/workshop-sidebar-context";
import { datasetDetailQuery } from "@/hooks/use-datasets";
import { useFinetuningRunJobsQuery } from "@/hooks/use-finetuning";
import { useIsMobile } from "@/hooks/use-mobile";
import { useOnboardingStatus } from "@/hooks/use-query";
import { emitGuestUpgrade, getGuestProjectId, isGuestAllowedPath } from "@/lib/guest";
import { sentenceCase } from "@/lib/label-case";
import { projectIdSearchSchema } from "@/lib/schemas";
import { localStore } from "@/lib/storage";
import { clearStaleWorkspaceTab, workspaceTabId } from "@/lib/workspace-navigation";
import { AppSidebar, navLinks } from "../components/app-sidebar";
import { CommandPalette } from "../components/command-palette";
import { KeyboardShortcuts } from "../components/keyboard-shortcuts";
import { SidebarInset, SidebarProvider, useSidebar } from "../components/ui/sidebar";
import { useCommandPalette } from "../hooks/use-command-palette";
import { useProjectSearchSync } from "../hooks/use-project-search-sync";
import { cn } from "../lib/utils";

const agentsVisibilityKey = "workspace.agents.pinned";

export const Route = createFileRoute("/_auth")({
  beforeLoad: ({ context, location }) => {
    clearStaleWorkspaceTab(location);

    // Until auth resolves the component renders its loading state; the bridge in
    // AuthRouter invalidates once it does, which re-runs this check.
    if (!context.auth.isLoaded || context.auth.isSignedIn) return;
    throw redirect({
      replace: true,
      search: { next: location.href === "/" ? undefined : location.href },
      to: "/login",
    });
  },
  component: RouteComponent,
  validateSearch: projectIdSearchSchema,
});

const DYNAMIC_PARENTS = new Set([
  "capabilities",
  "projects",
  "jobs",
  "observability",
  "datasets",
  "inference",
]);

// Not a CSS `capitalize` class: that title-cases every word and cannot keep
// acronyms and product names canonical (Trace ID, Langfuse).
function prettifySegment(seg: string): string {
  return sentenceCase(decodeURIComponent(seg).replace(/[-_]/g, " "));
}

function detectDynamicResource(segments: string[]): {
  kind: string;
  slug: string;
} | null {
  if (segments[0] === "evaluations" && segments[1] === "runs" && segments[2]) {
    return { kind: "evaluations", slug: segments[2] };
  }
  if (segments.length >= 2 && DYNAMIC_PARENTS.has(segments[0])) {
    return { kind: segments[0], slug: segments[1] };
  }
  return null;
}

function useCachedName(
  kind: string | undefined,
  slug: string | undefined,
  evaluationFormat: string | undefined
): string | undefined {
  const capabilityNameQuery = useQuery({
    enabled: kind === "capabilities" && !!slug,
    queryFn: () => apiClient.capabilities.capabilitiesRetrieve({ id: slug ?? "" }),
    queryKey: ["capability-detail", slug],
    select: (capability) => capability.name,
  });

  const projectNameQuery = useQuery({
    enabled: kind === "projects" && !!slug,
    queryFn: () => apiClient.projects.projectsRetrieve({ id: slug ?? "" }),
    queryKey: ["project", slug],
    select: (project) => project.name,
  });

  const datasetNameQuery = useQuery({
    ...datasetDetailQuery(slug ?? ""),
    enabled: kind === "datasets" && !!slug,
    select: (dataset) => dataset.name?.trim() || `Dataset ${dataset.id.slice(0, 8)}`,
  });

  const deployedModelNameQuery = useQuery({
    enabled: kind === "inference" && !!slug,
    queryFn: () => apiClient.deployedModels.deployedModelsRetrieve({ id: slug ?? "" }),
    queryKey: ["deployed-model", slug],
    select: (model) => model.modelId,
  });

  const evaluationNameQuery = useQuery({
    enabled: kind === "evaluations" && evaluationFormat !== "decision" && !!slug,
    queryFn: () => apiClient.evalRuns.evalRunsRetrieve({ id: slug ?? "" }),
    queryKey: ["eval-run", slug],
    select: (run) => run.name?.trim(),
  });

  const decisionEvaluationNameQuery = useQuery({
    enabled: kind === "evaluations" && evaluationFormat === "decision" && !!slug,
    queryFn: () => apiClient.nativeEvaluations.nativeEvaluationsRetrieve({ id: slug ?? "" }),
    queryKey: ["decision-comparison", slug],
    select: (plan) => plan.name?.trim(),
  });

  if (kind === "evaluations") {
    return (
      (evaluationFormat === "decision"
        ? decisionEvaluationNameQuery.data
        : evaluationNameQuery.data) || "Evaluation run"
    );
  }
  if (kind === "capabilities") return capabilityNameQuery.data;
  if (kind === "projects") return projectNameQuery.data;
  if (kind === "datasets") return datasetNameQuery.data;
  if (kind === "inference") return deployedModelNameQuery.data;
  return undefined;
}

// The training monitor is search-param driven on `/training`, not a nested path.
// Same run query as the monitor page, so the label rides its cache.
function useTrainingMonitorTitle(
  groupId: string | undefined,
  jobId: string | undefined
): string | undefined {
  const { data: jobs } = useFinetuningRunJobsQuery(groupId);
  if (!jobs) return undefined;
  if (jobs.length === 0) return "Training run";
  if (jobs.length > 1) return `${jobs.length} training jobs`;
  const selected = (jobId && jobs.find((j) => j.id === jobId)) || jobs[0];
  return selected?.name || selected?.baseModel || "Training run";
}

function useWorkspaceTitle() {
  const { pathname, search } = useRouterState({ select: (s) => s.location });
  const segments = pathname.split("/").filter(Boolean);
  const dynamic = detectDynamicResource(segments);
  const { format, groupId, jobId } = search as {
    format?: string;
    groupId?: string;
    jobId?: string;
  };
  const title = useCachedName(dynamic?.kind, dynamic?.slug, format);
  const runTitle = useTrainingMonitorTitle(pathname === "/training" ? groupId : undefined, jobId);
  if (pathname === "/training" && groupId) return runTitle ?? "Training run";
  if (title) return title;
  const nav = navLinks.find(
    (page) => page.to === pathname.replace(/\/$/, "") || page.to === pathname
  );
  if (nav) return nav.label;
  if (dynamic) {
    const section = dynamic.kind === "capabilities" ? "/agent" : `/${dynamic.kind}`;
    return navLinks.find((page) => page.to === section)?.label ?? prettifySegment(dynamic.kind);
  }
  return prettifySegment(segments.at(-1) ?? "Home");
}

/** Collapses the app nav when an agent is selected so the runs list sidebar owns the rail. */
function CollapseNavOnAgentRuns({ open }: { open: boolean }) {
  const { setOpen, isMobile } = useSidebar();
  useEffect(() => {
    if (!open || isMobile) return;
    setOpen(false);
  }, [open, isMobile, setOpen]);
  return null;
}

function RootLayout() {
  const navigate = useNavigate();
  const { isGuest } = useAuthContext();
  useProjectSearchSync();
  const { open: cmdOpen, setOpen: setCmdOpen } = useCommandPalette();
  const pathname = useRouterState({
    select: (s) => s.location.pathname,
  });
  const hasChat = /^\/datasets\/[^/]+\/?$/.test(pathname);
  const [closedChatPath, setClosedChatPath] = useState<string | null>(null);
  const chatOpen = hasChat && closedChatPath !== pathname;
  const [agentsVisible, setAgentsVisible] = useState(
    () => localStore.get(agentsVisibilityKey) !== "false"
  );
  const toggleAgents = () => {
    if (!dockAgents) return setDrawerOpen(!drawerOpen);
    localStore.set(agentsVisibilityKey, String(!agentsVisible));
    setAgentsVisible(!agentsVisible);
  };
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [wide, setWide] = useState(() => window.matchMedia("(min-width: 1280px)").matches);
  useEffect(() => {
    const media = window.matchMedia("(min-width: 1280px)");
    const sync = () => {
      setWide(media.matches);
      setDrawerOpen(false);
    };
    media.addEventListener("change", sync);
    return () => media.removeEventListener("change", sync);
  }, []);
  const dockAgents = wide && !hasChat;
  const panelOpen = dockAgents ? agentsVisible : drawerOpen;
  const agentsToggle = useRef<HTMLButtonElement>(null);
  const [chatHost, setChatHost] = useState<HTMLDivElement | null>(null);
  const [shell, setShell] = useState<HTMLDivElement | null>(null);
  const [chatWidth, setChatWidth] = useState(384);
  const [chatMaximum, setChatMaximum] = useState(720);
  const [chatResizing, setChatResizing] = useState(false);
  const chatMinimum = 320;
  const visibleChatWidth = Math.max(chatMinimum, Math.min(chatMaximum, chatWidth));
  useEffect(() => {
    const element = shell;
    if (!element) return;
    const measure = () => {
      const width = element.getBoundingClientRect().width;
      if (width > 0) setChatMaximum(Math.max(320, Math.min(720, width - 376)));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [shell]);
  const chatToggle = useRef<HTMLButtonElement>(null);
  const toggleChat = () => setClosedChatPath(chatOpen ? pathname : null);
  const mobile = useIsMobile();
  const homeSearch = useRouterState({
    select: (s) =>
      s.location.search as {
        projectId?: string;
        chat?: string;
        workspace?: string;
        experiment?: string;
        createProject?: "new";
      },
  });
  const [homes, setHomes] = useState<(typeof homeSearch)[]>([]);
  const homeId = workspaceTabId("/", homeSearch);
  const scopedHomes = homes.filter((home) => home.projectId === homeSearch.projectId);
  const currentHomes =
    pathname === "/" && !scopedHomes.some((home) => workspaceTabId("/", home) === homeId)
      ? [...scopedHomes, homeSearch]
      : scopedHomes;
  useEffect(() => {
    if (pathname === "/")
      setHomes((old) =>
        old.some(
          (home) => home.projectId === homeSearch.projectId && workspaceTabId("/", home) === homeId
        )
          ? old
          : [...old, homeSearch]
      );
  }, [pathname, homeSearch, homeId]);
  const title = useWorkspaceTitle();
  const [sessions, setSessions] = useState<Record<string, WorkspaceSession>>({});
  const updateSession = useCallback((id: string, session: WorkspaceSession) => {
    setSessions((current) =>
      current[id]?.title === session.title && current[id]?.running === session.running
        ? current
        : { ...current, [id]: session }
    );
  }, []);
  const projectId = useRouterState({
    select: (s) => (s.location.search as { projectId?: string }).projectId,
  });
  const inWorkshop = /^\/datasets(?:\/[^/]+)?\/?$/.test(pathname);
  const bot = useRouterState({
    select: (s) => (s.location.search as { bot?: string }).bot,
  });
  const selectedRun = useRouterState({
    select: (s) => (s.location.search as { run?: string }).run,
  });
  const agentRunsOpen = pathname.startsWith("/bots") && !!bot;
  const [expandedPath, setExpandedPath] = useState<string | null>(null);
  const workshopOpen = inWorkshop && expandedPath === pathname;
  const listSidebarOpen = workshopOpen || agentRunsOpen;
  const workshopTrigger = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    setExpandedPath((expanded) => (expanded === pathname ? expanded : null));
  }, [pathname]);
  useEffect(() => {
    if (workshopOpen) return;
    workshopTrigger.current?.focus();
    workshopTrigger.current = null;
  }, [workshopOpen]);
  const agentList =
    projectId && !isGuest ? (
      <AgentSidebar
        key={projectId}
        onSelect={dockAgents ? undefined : () => setDrawerOpen(false)}
        projectId={projectId}
        selected={agentRunsOpen ? bot : undefined}
        selectedRun={pathname.startsWith("/bots") ? selectedRun : undefined}
      />
    ) : null;
  // Full-flow routes fill the workspace without page padding.
  const flowFull = useRouterState({
    select: (s) => (s.location.search as { flowFull?: boolean }).flowFull === true,
  });

  return (
    <WorkshopSidebarContext.Provider
      value={{
        close: () => setExpandedPath(null),
        open: workshopOpen,
        toggle: (trigger) => {
          if (!workshopOpen) workshopTrigger.current = trigger;
          setExpandedPath(workshopOpen ? null : pathname);
        },
      }}
    >
      <WorkspaceChatPanelContext.Provider value={chatHost}>
        <SidebarProvider className="workspace-board relative bg-sidebar">
          <CollapseNavOnAgentRuns open={agentRunsOpen} />
          <KeyboardShortcuts
            onNavigate={(to) => {
              void navigate({ search: { projectId }, to });
            }}
            pages={navLinks.filter((page) => !isGuest || isGuestAllowedPath(page.to))}
          />
          <AppSidebar collapsible="icon" onSearchOpen={() => setCmdOpen(true)} />
          <CommandPalette onOpenChange={setCmdOpen} open={cmdOpen} />
          <SidebarInset className="min-w-0 bg-sidebar">
            <div
              className="relative grid h-svh min-w-0 grid-cols-[minmax(0,1fr)_auto_auto] grid-rows-[minmax(0,1fr)] p-(--workspace-gutter)"
              data-workspace-shell
              ref={setShell}
            >
              <section
                aria-label="Workspace"
                className="workspace-frame relative col-start-1 row-start-1 flex min-h-0 min-w-0 flex-col overflow-clip bg-card"
              >
                <div
                  className="workspace-bar relative z-10 flex min-w-0 shrink-0 items-center gap-2 bg-card px-2"
                  data-slot="board-screen-bar"
                >
                  <WorkspaceTabs
                    key={projectId ?? "no-project"}
                    onClosed={(id) =>
                      setHomes((old) => old.filter((home) => workspaceTabId("/", home) !== id))
                    }
                    sessions={sessions}
                    title={title}
                  />
                  {agentList && (
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          aria-controls={panelOpen ? "workspace-side-panel" : undefined}
                          aria-expanded={panelOpen}
                          aria-label="Toggle agent inbox"
                          className={panelOpen ? "bg-wash-raised" : undefined}
                          onClick={toggleAgents}
                          ref={agentsToggle}
                          size="icon-sm"
                          variant="ghost"
                        >
                          <Icon.sidebar className="rotate-180" />
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent>Agent inbox</TooltipContent>
                    </Tooltip>
                  )}
                  {hasChat && (
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Button
                          aria-controls="workspace-chat-panel"
                          aria-expanded={chatOpen}
                          aria-label="Toggle chat panel"
                          onClick={toggleChat}
                          ref={chatToggle}
                          size="icon-sm"
                          variant="ghost"
                        >
                          <Icon.session />
                        </Button>
                      </TooltipTrigger>
                      <TooltipContent>Chat panel</TooltipContent>
                    </Tooltip>
                  )}
                </div>
                <div
                  className={cn(
                    "relative grid min-h-0 flex-1 min-w-0 overflow-clip transition-[grid-template-columns] ease-[cubic-bezier(0.22,1,0.36,1)] motion-reduce:transition-none",
                    listSidebarOpen
                      ? "grid-cols-[minmax(0,1fr)_0px] duration-300 md:grid-cols-[248px_minmax(0,1fr)]"
                      : "grid-cols-[0px_minmax(0,1fr)] duration-200"
                  )}
                >
                  {agentRunsOpen ? (
                    <AgentRunsSidebar open={agentRunsOpen} />
                  ) : (
                    <WorkshopSidebar open={workshopOpen} />
                  )}
                  <div
                    aria-hidden={mobile && listSidebarOpen ? true : undefined}
                    className={cn(
                      "flex min-h-0 min-w-0 flex-col bg-card",
                      mobile && listSidebarOpen && "invisible"
                    )}
                    inert={mobile && listSidebarOpen}
                  >
                    {flowFull ? null : <AgentFeedbackNotice />}
                    {/* relative: absolute descendants (e.g. sr-only spans in pagination
                  buttons) must resolve their containing block inside this clipper —
                  otherwise they escape to the ICB, extend the hidden-overflow body,
                  and any focus/scrollIntoView shoves the whole shell off screen. */}
                    <div
                      aria-label={title}
                      className={cn(
                        "relative flex min-h-0 flex-1 flex-col",
                        flowFull || pathname === "/" || pathname === "/bots"
                          ? "overflow-hidden p-0"
                          : "overflow-y-auto scroll-fade-y p-(--workspace-inset)"
                      )}
                      id="workspace-panel"
                      role="tabpanel"
                    >
                      {currentHomes.map((home) => {
                        const active = pathname === "/" && workspaceTabId("/", home) === homeId;
                        return (
                          <div
                            className={active ? "flex min-h-0 flex-1 flex-col" : "hidden"}
                            inert={!active}
                            key={`${home.projectId}:${workspaceTabId("/", home)}`}
                          >
                            <HomeWorkspace
                              active={active}
                              onSessionChange={updateSession}
                              search={active ? homeSearch : home}
                            />
                          </div>
                        );
                      })}
                      <Outlet />
                    </div>
                  </div>
                </div>
              </section>
              {agentList &&
                (dockAgents ? (
                  agentsVisible && (
                    <aside
                      aria-label="Agent inbox panel"
                      className="workspace-side-panel bg-sidebar"
                      id="workspace-side-panel"
                    >
                      {agentList}
                    </aside>
                  )
                ) : (
                  <Sheet onOpenChange={setDrawerOpen} open={drawerOpen}>
                    <SheetContent
                      aria-describedby={undefined}
                      className="workspace-board bg-sidebar"
                      floatingClose
                      id="workspace-side-panel"
                      onCloseAutoFocus={(event) => {
                        event.preventDefault();
                        agentsToggle.current?.focus();
                      }}
                      size="sm"
                    >
                      <SheetTitle className="sr-only">Agent inbox</SheetTitle>
                      {agentList}
                    </SheetContent>
                  </Sheet>
                ))}
              <div
                aria-hidden={!chatOpen}
                className="workspace-chat-divider col-start-2 row-start-1 hidden sm:flex"
                data-open={chatOpen}
                data-resizing={chatOpen && chatResizing}
                inert={!chatOpen}
              >
                <ResizeHandle
                  className="hidden sm:grid"
                  controls="workspace-chat-panel"
                  label="Chat panel width"
                  max={chatMaximum}
                  min={chatMinimum}
                  onReset={() => setChatWidth(384)}
                  onResize={setChatWidth}
                  onResizingChange={setChatResizing}
                  reverse
                  value={visibleChatWidth}
                />
              </div>
              <aside
                aria-hidden={!chatOpen}
                aria-label="Chat panel"
                className="workspace-chat-panel col-start-3 row-start-1 flex min-h-0 min-w-0 shrink-0 flex-col overflow-hidden bg-sidebar text-sidebar-foreground"
                data-open={chatOpen}
                data-resizing={chatOpen && chatResizing}
                id="workspace-chat-panel"
                inert={!chatOpen}
                style={{ "--chat-panel-width": `${visibleChatWidth}px` } as CSSProperties}
              >
                <Button
                  aria-label="Close chat panel"
                  className="m-2 self-end sm:hidden"
                  onClick={() => {
                    setClosedChatPath(pathname);
                    requestAnimationFrame(() => chatToggle.current?.focus());
                  }}
                  size="icon-sm"
                  variant="send"
                >
                  <Icon.sidebar className="rotate-180" />
                </Button>
                <div
                  className="workspace-chat-content flex min-h-0 flex-1 flex-col"
                  ref={setChatHost}
                />
              </aside>
            </div>
          </SidebarInset>
        </SidebarProvider>
      </WorkspaceChatPanelContext.Provider>
    </WorkshopSidebarContext.Provider>
  );
}

function RouteComponent() {
  const { isSignedIn, isLoaded, isGuest } = useAuthContext();
  const onboardingQuery = useOnboardingStatus(isSignedIn && isLoaded && !isGuest);
  const projectId = useRouterState({
    select: (s) => (s.location.search as { projectId?: string }).projectId,
  });
  // The committed match, not the pending location: while the router leaves for
  // a public route the pending pathname would read as gated and bounce back.
  const settledPathname = useRouterState({
    select: (s) => s.matches[s.matches.length - 1]?.pathname ?? s.location.pathname,
  });
  const gated = isGuest && !isGuestAllowedPath(settledPathname);
  // Home is hidden from guests, so landing there is a redirect, not a gate.
  useEffect(() => {
    if (gated && settledPathname !== "/") emitGuestUpgrade();
  }, [gated, settledPathname]);

  // A signed-out visitor is redirected to /login by beforeLoad.
  if (!isLoaded || !isSignedIn) {
    return (
      <ConnectionScene>
        <AuthenticationLoadingState label="Loading workspace" />
      </ConnectionScene>
    );
  }

  if (!isGuest && onboardingQuery.isPending) {
    return (
      <ConnectionScene>
        <AuthenticationLoadingState label="Loading setup" />
      </ConnectionScene>
    );
  }

  if (!isGuest && onboardingQuery.data?.hasCompletedOnboarding === false) {
    return <Navigate replace search={{ projectId }} to="/onboarding" />;
  }

  if (gated) {
    return (
      <Navigate
        replace
        search={{ projectId: projectId ?? getGuestProjectId() ?? undefined }}
        to="/agent"
      />
    );
  }

  return (
    <>
      <RootLayout />
      <CreateAccountDialog />
      {isGuest || !onboardingQuery.data?.billingEnabled ? null : <OutOfCreditsDialog />}
    </>
  );
}
