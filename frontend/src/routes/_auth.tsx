import { type CSSProperties, useEffect, useRef, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import {
  createFileRoute,
  Navigate,
  Outlet,
  redirect,
  useNavigate,
  useRouterState,
} from "@tanstack/react-router";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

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
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { AgentRunsSidebar } from "@/components/workspace/agent-runs-sidebar";
import { HomeWorkspace } from "@/components/workspace/home-workspace";
import { WorkspaceChatPanelContext } from "@/components/workspace/workspace-chat-panel";
import { WorkspaceTabs } from "@/components/workspace/workspace-tabs";
import { useAuthContext } from "@/contexts/auth-context";
import { WorkshopSidebarContext } from "@/contexts/workshop-sidebar-context";
import { datasetDetailQuery } from "@/hooks/use-datasets";
import { useFinetuningRunJobsQuery } from "@/hooks/use-finetuning";
import { useIsMobile } from "@/hooks/use-mobile";
import { useOnboardingStatus } from "@/hooks/use-query";
import { emitGuestUpgrade, getGuestProjectId, isGuestAllowedPath } from "@/lib/guest";
import { sentenceCase } from "@/lib/label-case";
import { projectIdSearchSchema } from "@/lib/schemas";
import { clearStaleWorkspaceTab } from "@/lib/workspace-navigation";
import { AppSidebar, navLinks } from "../components/app-sidebar";
import { CommandPalette } from "../components/command-palette";
import { KeyboardShortcuts } from "../components/keyboard-shortcuts";
import { SidebarInset, SidebarProvider, useSidebar } from "../components/ui/sidebar";
import { useCommandPalette } from "../hooks/use-command-palette";
import { useProjectSearchSync } from "../hooks/use-project-search-sync";
import { cn } from "../lib/utils";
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

type Crumb = { label: string; path: string };

const DYNAMIC_PARENTS = new Set([
  "capabilities",
  "projects",
  "jobs",
  "observability",
  "datasets",
  "inference",
]);

const HIDDEN_BREADCRUMB_PATHS = new Set(["/evaluations/runs"]);

// Not a CSS `capitalize` class: that title-cases every word and cannot keep
// acronyms and product names canonical (Trace ID, Langfuse).
function prettifySegment(seg: string): string {
  return sentenceCase(decodeURIComponent(seg).replace(/[-_]/g, " "));
}

function detectDynamicResource(segments: string[]): {
  kind: string;
  slug: string;
  slugIdx: number;
} | null {
  if (segments[0] === "evaluations" && segments[1] === "runs" && segments[2]) {
    return { kind: "evaluations", slug: segments[2], slugIdx: 2 };
  }
  if (segments.length >= 2 && DYNAMIC_PARENTS.has(segments[0])) {
    return { kind: segments[0], slug: segments[1], slugIdx: 1 };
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

interface BreadcrumbInfo {
  crumbs: Crumb[];
  // Drives the leaf quick-switcher; null unless the slug is the last segment.
  leaf: { kind: string; slug: string } | null;
}

// The training monitor is search-param driven on `/training`, not a nested path.
// Same run query as the monitor page, so the label rides its cache.
function useTrainingMonitorCrumb(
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

function useBreadcrumbs(): BreadcrumbInfo {
  const { location } = useRouterState();
  const { pathname } = location;
  const search = location.search as {
    format?: string;
    groupId?: string;
    jobId?: string;
    projectId?: string;
    train?: boolean;
  };
  const segments = pathname.split("/").filter(Boolean);

  const dynamic = detectDynamicResource(segments);
  const cachedName = useCachedName(dynamic?.kind, dynamic?.slug, search.format);

  const ftGroupId = pathname === "/training" ? search.groupId : undefined;
  const ftMonitorLabel = useTrainingMonitorCrumb(ftGroupId, search.jobId);
  // The create wizard is the same route with `train=true`. It is a modal, so it
  // gets no crumb, but the flag still suppresses the leaf switcher below.
  const onTrainWizard = pathname === "/training" && search.train === true;

  if (pathname === "/") return { crumbs: [{ label: "Home", path: "/" }], leaf: null };

  const crumbs: Crumb[] = [{ label: "Home", path: "/" }];
  let builtPath = "";

  for (let i = 0; i < segments.length; i++) {
    const seg = segments[i];
    builtPath += `/${seg}`;
    if (HIDDEN_BREADCRUMB_PATHS.has(builtPath) || builtPath === "/telemetry") continue;

    const isDynamicSlug = dynamic && i === dynamic.slugIdx;
    const label =
      seg === "observability"
        ? "Tracing"
        : isDynamicSlug && cachedName
          ? cachedName
          : prettifySegment(seg);

    crumbs.push(
      seg === "capabilities"
        ? { label: "Capabilities", path: "/agent" }
        : { label, path: builtPath }
    );
  }

  if (ftGroupId) {
    crumbs.push({
      label: ftMonitorLabel ?? "Training run",
      path: `${builtPath}#${ftGroupId}`,
    });
  }

  const slugIsLast = dynamic ? dynamic.slugIdx === segments.length - 1 : false;
  return {
    crumbs,
    leaf:
      dynamic && slugIsLast && !ftGroupId && !onTrainWizard
        ? { kind: dynamic.kind, slug: dynamic.slug }
        : null,
  };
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
  const reduceMotion = useReducedMotion();
  const panelName = "Chat";
  const hasChat = /^\/datasets\/[^/]+\/?$/.test(pathname);
  const [closedChatPath, setClosedChatPath] = useState<string | null>(null);
  const chatOpen = hasChat && closedChatPath !== pathname;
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
  const homeId = homeSearch.workspace ?? "home";
  const scopedHomes = homes.filter((home) => home.projectId === homeSearch.projectId);
  const currentHomes =
    pathname === "/" && !scopedHomes.some((home) => (home.workspace ?? "home") === homeId)
      ? [...scopedHomes, homeSearch]
      : scopedHomes;
  useEffect(() => {
    if (pathname === "/")
      setHomes((old) =>
        old.some(
          (home) => home.projectId === homeSearch.projectId && (home.workspace ?? "home") === homeId
        )
          ? old
          : [...old, homeSearch]
      );
  }, [pathname, homeSearch, homeId]);
  const { crumbs } = useBreadcrumbs();
  const projectId = useRouterState({
    select: (s) => (s.location.search as { projectId?: string }).projectId,
  });
  const inWorkshop = /^\/datasets(?:\/[^/]+)?\/?$/.test(pathname);
  const bot = useRouterState({
    select: (s) => (s.location.search as { bot?: string }).bot,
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
        <SidebarProvider>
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
              className="relative grid h-svh min-w-0 grid-cols-[minmax(0,1fr)_auto_auto] grid-rows-[auto_minmax(0,1fr)] p-2"
              data-workspace-shell
              ref={setShell}
            >
              <div className="contents">
                <div className="relative z-10 col-span-3 min-w-0">
                  <WorkspaceTabs
                    key={projectId ?? "no-project"}
                    onClosed={(id) =>
                      setHomes((old) => old.filter((home) => `chat:${home.workspace}` !== id))
                    }
                    title={crumbs.at(-1)?.label ?? "Workspace"}
                  />
                </div>
                <div
                  className={cn(
                    "relative col-start-1 row-start-2 grid min-h-0 flex-1 min-w-0 overflow-clip rounded-md border border-border transition-[grid-template-columns] ease-[cubic-bezier(0.22,1,0.36,1)] motion-reduce:transition-none",
                    listSidebarOpen
                      ? "grid-cols-[minmax(0,1fr)_0px] duration-300 md:grid-cols-[248px_minmax(0,1fr)]"
                      : "grid-cols-[0px_minmax(0,1fr)] duration-200"
                  )}
                >
                  <AnimatePresence initial={false}>
                    {hasChat && (
                      <motion.div
                        animate={{ filter: "blur(0px)", opacity: 1 }}
                        className="absolute right-3 top-3.5 z-30"
                        exit={{
                          filter: reduceMotion ? "blur(0px)" : "blur(4px)",
                          opacity: 0,
                          pointerEvents: "none",
                        }}
                        initial={{ filter: reduceMotion ? "blur(0px)" : "blur(4px)", opacity: 0 }}
                        key="canvas-chat-toggle"
                        transition={{ duration: reduceMotion ? 0 : 0.16 }}
                      >
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <Button
                              aria-controls="workspace-chat-panel"
                              aria-expanded={chatOpen}
                              aria-label={`${chatOpen ? "Close" : "Open"} ${panelName.toLowerCase()} panel`}
                              onClick={toggleChat}
                              ref={chatToggle}
                              size="icon-sm"
                              variant="send"
                            >
                              <Icon.sidebar className="rotate-180" />
                            </Button>
                          </TooltipTrigger>
                          <TooltipContent>
                            {`${chatOpen ? "Close" : "Open"} ${panelName.toLowerCase()} panel`}
                          </TooltipContent>
                        </Tooltip>
                      </motion.div>
                    )}
                  </AnimatePresence>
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
                      aria-label={crumbs.at(-1)?.label ?? "Workspace"}
                      className={cn(
                        "relative flex min-h-0 flex-1 flex-col",
                        flowFull || pathname === "/" || pathname === "/bots"
                          ? "overflow-hidden p-0"
                          : "overflow-y-auto scroll-fade-y p-4 md:p-6"
                      )}
                      id="workspace-panel"
                      role="tabpanel"
                    >
                      {currentHomes.map((home) => {
                        const active = pathname === "/" && (home.workspace ?? "home") === homeId;
                        return (
                          <div
                            className={active ? "flex min-h-0 flex-1 flex-col" : "hidden"}
                            inert={!active}
                            key={`${home.projectId}:${home.workspace ?? "home"}`}
                          >
                            <HomeWorkspace active={active} search={active ? homeSearch : home} />
                          </div>
                        );
                      })}
                      <Outlet />
                    </div>
                  </div>
                </div>
              </div>
              <div
                aria-hidden={!chatOpen}
                className="workspace-chat-divider col-start-2 row-start-2 hidden sm:flex"
                data-open={chatOpen}
                data-resizing={chatOpen && chatResizing}
                inert={!chatOpen}
              >
                <ResizeHandle
                  className="hidden sm:grid"
                  controls="workspace-chat-panel"
                  label={`${panelName} panel width`}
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
                aria-label={`${panelName} panel`}
                className="workspace-chat-panel col-start-3 row-start-2 flex min-h-0 min-w-0 shrink-0 flex-col overflow-hidden bg-sidebar text-sidebar-foreground"
                data-open={chatOpen}
                data-resizing={chatOpen && chatResizing}
                id="workspace-chat-panel"
                inert={!chatOpen}
                style={{ "--chat-panel-width": `${visibleChatWidth}px` } as CSSProperties}
              >
                <Button
                  aria-label={`Close ${panelName.toLowerCase()} panel`}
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
