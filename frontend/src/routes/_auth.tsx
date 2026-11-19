import { useEffect, useRef, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import {
  createFileRoute,
  Navigate,
  Outlet,
  redirect,
  retainSearchParams,
  useRouterState,
} from "@tanstack/react-router";

import apiClient from "@/client";
import { OutOfCreditsDialog } from "@/components/billing/out-of-credits-dialog";
import { ConnectionScene } from "@/components/connection-scene";
import { WorkshopSidebar } from "@/components/datasets/workshop-sidebar";
import { CreateAccountDialog } from "@/components/guest/create-account-dialog";
import { AuthenticationLoadingState } from "@/components/route-error";
import { HomeWorkspace } from "@/components/workspace/home-workspace";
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
import { workspaceSection } from "@/lib/workspace-navigation";
import { AppSidebar } from "../components/app-sidebar";
import { CommandPalette } from "../components/command-palette";
import { SidebarInset, SidebarProvider } from "../components/ui/sidebar";
import { useCommandPalette } from "../hooks/use-command-palette";
import { useProjectSearchSync } from "../hooks/use-project-search-sync";
import { cn } from "../lib/utils";
export const Route = createFileRoute("/_auth")({
  beforeLoad: ({ context, location }) => {
    const workspaceTab = (location.search as { workspaceTab?: string }).workspaceTab;
    if (workspaceTab && !workspaceTab.startsWith(`${workspaceSection(location.pathname)}:`)) {
      const url = new URL(location.href, "http://workspace.local");
      url.searchParams.delete("workspaceTab");
      throw redirect({ href: `${url.pathname}${url.search}${url.hash}`, replace: true });
    }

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
  search: { middlewares: [retainSearchParams(["workspaceTab"])] },
  validateSearch: projectIdSearchSchema,
});

type Crumb = { label: string; path: string };

const DYNAMIC_PARENTS = new Set([
  "capabilities",
  "projects",
  "jobs",
  "observability",
  "datasets",
  "optimiser",
  "experiments",
  "inference",
]);

const HIDDEN_BREADCRUMB_PATHS = new Set(["/evaluations/runs", "/experiments"]);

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

  const researchNameQuery = useQuery({
    enabled: kind === "experiments" && !!slug,
    queryFn: () => apiClient.researchExperiments.researchExperimentsRetrieve({ id: slug ?? "" }),
    queryKey: ["research-experiment", slug],
    select: (experiment) => experiment.name,
  });

  const experimentNameQuery = useQuery({
    enabled: kind === "optimiser" && !!slug,
    queryFn: () => apiClient.optimizerExperiments.optimizerExperimentsRetrieve({ id: slug ?? "" }),
    // Same key as the run page so the label rides the existing cache.
    queryKey: ["optimizer-experiment", slug],
    select: (experiment) => `${experiment.capabilityName || "Run"} · ${experiment.id.slice(0, 8)}`,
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
  if (kind === "optimiser") return experimentNameQuery.data;
  if (kind === "experiments") return researchNameQuery.data;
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
  if (jobs.length > 1) return `${jobs.length} experiments`;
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
    if (HIDDEN_BREADCRUMB_PATHS.has(builtPath)) continue;

    const isDynamicSlug = dynamic && i === dynamic.slugIdx;
    const label = isDynamicSlug && cachedName ? cachedName : prettifySegment(seg);

    crumbs.push(
      seg === "capabilities" ? { label: "Agent", path: "/agent" } : { label, path: builtPath }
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

function RootLayout() {
  useProjectSearchSync();
  const { open: cmdOpen, setOpen: setCmdOpen } = useCommandPalette();
  const pathname = useRouterState({
    select: (s) => s.location.pathname,
  });
  const mobile = useIsMobile();
  const homeSearch = useRouterState({
    select: (s) =>
      s.location.search as {
        projectId?: string;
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
  const [expandedPath, setExpandedPath] = useState<string | null>(null);
  const workshopOpen = inWorkshop && expandedPath === pathname;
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
      <SidebarProvider defaultOpen={false}>
        <AppSidebar collapsible="icon" onSearchOpen={() => setCmdOpen(true)} />
        <CommandPalette onOpenChange={setCmdOpen} open={cmdOpen} />
        <SidebarInset className="min-w-0 bg-sidebar">
          <div className="flex h-svh min-w-0 flex-col p-2" data-workspace-shell>
            <WorkspaceTabs
              key={projectId ?? "no-project"}
              onClosed={(id) =>
                setHomes((old) => old.filter((home) => `chat:${home.workspace}` !== id))
              }
              title={crumbs.at(-1)?.label ?? "Workspace"}
            />
            <div
              className={cn(
                "grid min-h-0 flex-1 min-w-0 overflow-clip rounded-b-md border border-t-0 border-border transition-[grid-template-columns] ease-[cubic-bezier(0.22,1,0.36,1)] motion-reduce:transition-none",
                workshopOpen
                  ? "grid-cols-[minmax(0,1fr)_0px] duration-300 md:grid-cols-[248px_minmax(0,1fr)]"
                  : "grid-cols-[0px_minmax(0,1fr)] duration-200"
              )}
            >
              <WorkshopSidebar open={workshopOpen} />
              <div
                aria-hidden={mobile && workshopOpen ? true : undefined}
                className={cn(
                  "flex min-h-0 min-w-0 flex-col bg-card",
                  mobile && workshopOpen && "invisible"
                )}
                inert={mobile && workshopOpen}
              >
                {/* relative: absolute descendants (e.g. sr-only spans in pagination
                  buttons) must resolve their containing block inside this clipper —
                  otherwise they escape to the ICB, extend the hidden-overflow body,
                  and any focus/scrollIntoView shoves the whole shell off screen. */}
                <div
                  aria-label={crumbs.at(-1)?.label ?? "Workspace"}
                  className={cn(
                    "relative flex min-h-0 flex-1 flex-col",
                    flowFull || pathname === "/"
                      ? "overflow-hidden p-0"
                      : "overflow-y-auto p-4 md:p-6"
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
        </SidebarInset>
      </SidebarProvider>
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

  if (gated) {
    return (
      <Navigate
        replace
        search={{ projectId: projectId ?? getGuestProjectId() ?? undefined }}
        to="/agent"
      />
    );
  }

  if (onboardingQuery.isLoading) {
    return (
      <ConnectionScene>
        <AuthenticationLoadingState label="Loading workspace" />
      </ConnectionScene>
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
