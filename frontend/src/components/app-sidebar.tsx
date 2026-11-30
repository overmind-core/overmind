import {
  type ComponentProps,
  type ComponentType,
  type CSSProperties,
  type SVGProps,
  useEffect,
  useState,
} from "react";

import { Link, useNavigate, useRouterState, useSearch } from "@tanstack/react-router";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

import { identifyUser, trackEvent } from "@/analytics";
import overmindEyeIcon from "@/assets/overmind-eye-copper.svg";
import { AccountMenu } from "@/components/account-menu";
import { FeedbackDialog } from "@/components/feedback-dialog";
import {
  JobNotificationBadge,
  type JobNotificationBadgeTone,
} from "@/components/job-notification-badge";
import { ProjectSelector } from "@/components/project-selector";
import { RunningJobsButton } from "@/components/running-jobs-button";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Icon } from "@/components/ui/icons";
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupContent,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarMenuSub,
  SidebarMenuSubButton,
  SidebarMenuSubItem,
  useSidebar,
} from "@/components/ui/sidebar";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { ExperimentSessions } from "@/components/workspace/experiment-sessions";
import { useAuthContext } from "@/contexts/auth-context";
import { useAllEvalRunsQuery } from "@/hooks/use-evaluations";
import { useFinetuningJobsQuery } from "@/hooks/use-finetuning";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { useOptimizerExperimentsQuery } from "@/hooks/use-optimizer";
import { useUnseenSignalCountQuery } from "@/hooks/use-signals";
import { featureFlags } from "@/lib/feature-flags";
import { isGuestAllowedPath } from "@/lib/guest";
import { isMac } from "@/lib/platform";
import { buildRunningJobs, type RunningJobKind } from "@/lib/running-jobs";
import {
  clearUnseenCompletionsForKinds,
  kindsForPathname,
  useUnseenCompletions,
} from "@/lib/unseen-job-completions";
import { cn } from "@/lib/utils";
import styles from "./app-sidebar.module.css";

type IconType = ComponentType<SVGProps<SVGSVGElement>>;
type Flag = keyof typeof featureFlags;

interface NavLeaf {
  flag: Flag | null;
  icon: IconType;
  label: string;
  to: string;
}

interface NavGroup {
  icon: IconType;
  label: string;
  items: NavLeaf[];
}

type NavEntry = NavLeaf | NavGroup;

const isGroup = (entry: NavEntry): entry is NavGroup => "items" in entry;
const flagOn = (flag: Flag | null): boolean => flag === null || featureFlags[flag];

const platformNavTree: NavEntry[] = [
  { flag: null, icon: Icon.agent, label: "Agent", to: "/agent" },
  { flag: null, icon: Icon.observability, label: "Observability", to: "/observability" },
  { flag: "datasets", icon: Icon.dataset, label: "Datasets", to: "/datasets" },
  {
    icon: Icon.agentTesting,
    items: [
      { flag: "evaluations", icon: Icon.eval, label: "Evaluations", to: "/evaluations" },
      { flag: "evaluations", icon: Icon.optimiser, label: "Optimiser", to: "/optimiser" },
    ],
    label: "Agent Testing",
  },
  {
    icon: Icon.models,
    items: [
      { flag: "finetuning", icon: Icon.training, label: "Training", to: "/training" },
      { flag: "inference", icon: Icon.inference, label: "Inference", to: "/inference" },
    ],
    label: "Models",
  },
];

// Settings and project selection have their own sidebar controls.
const configNavTree: NavLeaf[] = [
  { flag: null, icon: Icon.settings, label: "Settings", to: "/settings" },
  { flag: null, icon: Icon.project, label: "Projects", to: "/projects" },
  { flag: null, icon: Icon.integrations, label: "Integrations", to: "/observability/integrations" },
];

const filterNav = (tree: NavEntry[]): NavEntry[] =>
  tree
    .map((entry) =>
      isGroup(entry) ? { ...entry, items: entry.items.filter((i) => flagOn(i.flag)) } : entry
    )
    .filter((entry) => (isGroup(entry) ? entry.items.length > 0 : flagOn(entry.flag)));

const platformNav: NavEntry[] = filterNav(platformNavTree);
const configNav: NavLeaf[] = configNavTree.filter((leaf) => flagOn(leaf.flag));

export const navLinks: NavLeaf[] = [
  ...platformNav.flatMap((entry) => (isGroup(entry) ? entry.items : [entry])),
  ...configNav,
];

const isLeafActive = (pathname: string, to: string): boolean =>
  pathname === to ||
  (to !== "/" && pathname.startsWith(to)) ||
  (to === "/agent" && pathname.startsWith("/capabilities")) ||
  (to === "/" && pathname.startsWith("/experiments"));

const JOB_KIND_ROUTE: Record<RunningJobKind, string> = {
  eval: "/evaluations",
  finetuning: "/training",
  optimizer: "/optimiser",
};

type NavJobBadge = { count: number; tone: JobNotificationBadgeTone };

/** Shares query keys with notifications so react-query dedupes the polling. */
function useNavJobBadges(): Record<string, NavJobBadge> {
  const { projectId } = useSearch({ from: "/_auth" });
  const ftQuery = useFinetuningJobsQuery(projectId);
  const evalQuery = useAllEvalRunsQuery(projectId);
  const optimizerQuery = useOptimizerExperimentsQuery(projectId);
  const unseen = useUnseenCompletions();
  const unseenSignals =
    useUnseenSignalCountQuery(featureFlags.signals ? projectId : undefined).data ?? 0;

  const running = buildRunningJobs({
    evalRuns: evalQuery.data?.results,
    finetuning: ftQuery.data?.results,
    optimizerExperiments: optimizerQuery.data?.results,
  });

  const runningByRoute: Record<string, number> = {};
  for (const job of running) {
    const route = JOB_KIND_ROUTE[job.kind];
    runningByRoute[route] = (runningByRoute[route] ?? 0) + 1;
  }

  const unseenByRoute: Record<string, number> = {};
  for (const job of unseen) {
    const route = JOB_KIND_ROUTE[job.kind];
    unseenByRoute[route] = (unseenByRoute[route] ?? 0) + 1;
  }

  const badges: Record<string, NavJobBadge> = {};
  for (const route of new Set([...Object.keys(runningByRoute), ...Object.keys(unseenByRoute)])) {
    const unseenCount = unseenByRoute[route] ?? 0;
    if (unseenCount > 0) {
      badges[route] = { count: unseenCount, tone: "success" };
      continue;
    }
    const runningCount = runningByRoute[route] ?? 0;
    if (runningCount > 0) badges[route] = { count: runningCount, tone: "running" };
  }
  if (unseenSignals > 0) badges["/observability"] = { count: unseenSignals, tone: "success" };
  return badges;
}

/** `sidebar-label` hides the chip with the text in the collapsed icon rail. */
function NavJobCountBadge({ badge }: { badge: NavJobBadge }) {
  return (
    <JobNotificationBadge
      className={cn("sidebar-label ml-auto shrink-0", styles.label)}
      count={badge.count}
      tone={badge.tone}
    />
  );
}

function NavDestination({ leaf, onClick, ...props }: ComponentProps<"a"> & { leaf: NavLeaf }) {
  const { to } = leaf;
  const guard = useGuestGate();
  const { isMobile, setOpenMobile } = useSidebar();
  return (
    <Link
      {...props}
      onClick={(event) => {
        if (!isGuestAllowedPath(to)) guard()(event);
        if (!event.defaultPrevented) onClick?.(event);
        if (isMobile && !event.defaultPrevented) setOpenMobile(false);
      }}
      search={(prev) => ({
        projectId: prev.projectId,
        workspaceTab: undefined,
        ...(to === "/observability" ? { view: "sessions" } : {}),
      })}
      to={to}
    />
  );
}

function NavLink({
  leaf,
  pathname,
  badge,
}: {
  leaf: NavLeaf;
  pathname: string;
  badge?: NavJobBadge;
}) {
  const { icon: Glyph, label, to } = leaf;
  const active = isLeafActive(pathname, to);
  return (
    <SidebarMenuItem>
      <SidebarMenuButton asChild isActive={active} tooltip={label}>
        <NavDestination aria-current={active ? "page" : undefined} leaf={leaf}>
          <Glyph className="!size-[17px]" />
          <span className={cn("sidebar-label truncate", styles.label)}>{label}</span>
          {badge ? <NavJobCountBadge badge={badge} /> : null}
        </NavDestination>
      </SidebarMenuButton>
    </SidebarMenuItem>
  );
}

function NavGroupItem({
  group,
  pathname,
  badges,
  iconOnly,
}: {
  group: NavGroup;
  pathname: string;
  badges: Record<string, NavJobBadge>;
  iconOnly: boolean;
}) {
  const { icon: Glyph, items, label } = group;
  const hasActiveChild = items.some((item) => isLeafActive(pathname, item.to));
  const [open, setOpen] = useState(hasActiveChild);
  const hiddenBadges = items.flatMap((item) => (badges[item.to] ? [badges[item.to]] : []));
  const summaryBadge = hiddenBadges.find((badge) => badge.tone === "success") ?? hiddenBadges[0];

  if (iconOnly) {
    return (
      <SidebarMenuItem>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <SidebarMenuButton
              aria-label={label}
              className="relative overflow-visible"
              isActive={hasActiveChild}
              tooltip={label}
            >
              <Glyph className="!size-[17px]" />
              {summaryBadge && (
                <span
                  aria-hidden="true"
                  className={cn(
                    "absolute top-1 right-1 size-1.5 rounded-xs",
                    summaryBadge.tone === "success" ? "bg-success" : "bg-info"
                  )}
                />
              )}
            </SidebarMenuButton>
          </DropdownMenuTrigger>
          <DropdownMenuContent
            align="start"
            className="min-w-40 motion-reduce:animate-none"
            side="right"
            sideOffset={8}
          >
            {items.map((item) => (
              <DropdownMenuItem asChild key={item.to} onSelect={() => setOpen(true)}>
                <NavDestination
                  aria-current={isLeafActive(pathname, item.to) ? "page" : undefined}
                  className="aria-[current=page]:bg-wash-raised"
                  leaf={item}
                >
                  <item.icon />
                  {item.label}
                  {badges[item.to] && (
                    <JobNotificationBadge className="ml-auto" {...badges[item.to]} />
                  )}
                </NavDestination>
              </DropdownMenuItem>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      </SidebarMenuItem>
    );
  }

  return (
    <Collapsible asChild onOpenChange={setOpen} open={open}>
      <SidebarMenuItem>
        <CollapsibleTrigger asChild>
          <SidebarMenuButton isActive={hasActiveChild && !open}>
            <Glyph className="!size-[17px]" />
            <span className={cn("sidebar-label flex-1 truncate", styles.label)}>{label}</span>
            {!open && summaryBadge && <NavJobCountBadge badge={summaryBadge} />}
            <Icon.chevronRight className={cn("!size-3.5 text-muted-foreground", styles.chevron)} />
          </SidebarMenuButton>
        </CollapsibleTrigger>
        <CollapsibleContent className={styles.disclosure} forceMount inert={!open}>
          <div>
            {/* border-l-0 drops the primitive's 1px trunk; each item draws its own. */}
            <SidebarMenuSub className="mr-0 border-l-0 pr-0">
              {items.map((item, index) => {
                const ItemIcon = item.icon;
                const active = isLeafActive(pathname, item.to);
                return (
                  <SidebarMenuSubItem
                    // `.sidebar-elbow::before` (styles.css) draws each item's own
                    // connector. Every trunk starts at one shared point 0.75rem
                    // above the FIRST row's centre and ends at its own row's
                    // centre — hence the row pitch (2rem) times index. The active
                    // line is raised above the muted ones, and its colour must
                    // stay on the sidebar's semantic palette.
                    className={cn("sidebar-elbow", active && ["z-10", styles.selectedConnector])}
                    key={item.to}
                    style={
                      {
                        "--elbow-h": `calc(${index} * 2rem + 0.75rem)`,
                        ...(active && { "--elbow-color": "var(--sidebar-foreground)" }),
                      } as CSSProperties
                    }
                  >
                    <SidebarMenuSubButton asChild className={styles.session} isActive={active}>
                      <NavDestination aria-current={active ? "page" : undefined} leaf={item}>
                        <ItemIcon className="!size-[15px]" />
                        <span className="sidebar-label">{item.label}</span>
                        {badges[item.to] ? <NavJobCountBadge badge={badges[item.to]} /> : null}
                      </NavDestination>
                    </SidebarMenuSubButton>
                  </SidebarMenuSubItem>
                );
              })}
            </SidebarMenuSub>
          </div>
        </CollapsibleContent>
      </SidebarMenuItem>
    </Collapsible>
  );
}

function NavSection({
  entries,
  iconOnly,
  pathname,
  badges = {},
}: {
  entries: NavEntry[];
  iconOnly: boolean;
  pathname: string;
  badges?: Record<string, NavJobBadge>;
}) {
  return (
    <>
      {entries.map((entry) => {
        if (!isGroup(entry)) {
          return (
            <NavLink badge={badges[entry.to]} key={entry.to} leaf={entry} pathname={pathname} />
          );
        }
        return (
          <NavGroupItem
            badges={badges}
            group={entry}
            iconOnly={iconOnly}
            key={entry.label}
            pathname={pathname}
          />
        );
      })}
    </>
  );
}

interface AppSidebarProps {
  onSearchOpen?: () => void;
  /** `"icon"` collapses to a 3 rem rail; focus layouts (the workshop console)
   *  pass `"offcanvas"` to hide the sidebar entirely. */
  collapsible?: "icon" | "offcanvas" | "none";
}

export function AppSidebar({ collapsible = "icon", onSearchOpen }: AppSidebarProps) {
  const { projectId } = useSearch({ from: "/_auth" });
  const { location } = useRouterState();
  const navigate = useNavigate();
  const { state, isMobile, toggleSidebar, openMobile, setOpenMobile, setOpen } = useSidebar();
  const iconOnly = state === "collapsed" && !isMobile && collapsible === "icon";
  const sidebarOpen = isMobile ? openMobile : state === "expanded";
  const toggleLabel = sidebarOpen ? "Collapse sidebar" : "Expand sidebar";
  const { isSignedIn, isGuest, requestUpgrade, user } = useAuthContext();
  const navJobBadges = useNavJobBadges();
  const [feedbackOpen, setFeedbackOpen] = useState(false);
  const [showSessions, setShowSessions] = useState(false);
  const sessionsView = showSessions && !iconOnly && !!projectId && !isGuest;
  const reducedMotion = useReducedMotion();
  const newExperiment = () => {
    if (isMobile) setOpenMobile(false);
    void navigate({ search: { projectId, workspace: crypto.randomUUID() }, to: "/" });
  };
  const clerkUserId = user?.id ?? "";
  const userEmail = user?.email ?? "";
  const userName = user?.name ?? "";
  useEffect(() => {
    trackEvent("login_changed", { isSignedIn });
  }, [isSignedIn]);
  useEffect(() => {
    identifyUser({
      clerkUserId,
      email: userEmail || undefined,
      name: userName || undefined,
      userId: clerkUserId,
    });
  }, [clerkUserId, userEmail, userName]);
  useEffect(() => {
    const kinds = kindsForPathname(location.pathname);
    if (kinds) clearUnseenCompletionsForKinds(kinds);
  }, [location.pathname]);
  return (
    <Sidebar collapsible={collapsible}>
      <div className={cn("flex h-full min-h-0 flex-col", styles.shell)} data-compact={iconOnly}>
        <SidebarHeader className={cn("shrink-0 items-start px-2.5 pt-4 pb-0", styles.header)}>
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                aria-expanded={sidebarOpen}
                aria-label={toggleLabel}
                className="group/brand relative shrink-0"
                onClick={toggleSidebar}
                size="icon"
                variant="ghost"
              >
                <img
                  alt=""
                  className="size-6 object-contain transition-opacity duration-200 group-hover/brand:opacity-0 group-focus-visible/brand:opacity-0 motion-reduce:transition-none"
                  src={overmindEyeIcon}
                />
                <span className="absolute inset-0 flex items-center justify-center opacity-0 transition-opacity duration-200 group-hover/brand:opacity-100 group-focus-visible/brand:opacity-100 motion-reduce:transition-none">
                  {sidebarOpen ? <Icon.panelLeftClose /> : <Icon.panelLeftOpen />}
                </span>
              </Button>
            </TooltipTrigger>
            <TooltipContent side="right">{toggleLabel}</TooltipContent>
          </Tooltip>
          {onSearchOpen && (
            <SidebarMenuButton
              aria-label="Search"
              className={cn("min-w-0 bg-wash-subtle", styles.search)}
              onClick={() => {
                if (isMobile) setOpenMobile(false);
                onSearchOpen();
              }}
              tooltip="Search"
            >
              <Icon.search className="!size-[17px]" />
              <span className={cn("sidebar-label flex-1 truncate", styles.label)}>Search</span>
              <kbd
                className={cn(
                  "shrink-0 rounded-sm bg-wash-raised px-1.5 font-mono text-xs text-muted-foreground",
                  styles.label
                )}
              >
                {isMac ? "⌘ K" : "Ctrl K"}
              </kbd>
            </SidebarMenuButton>
          )}
        </SidebarHeader>

        {projectId && !isGuest && (
          <SidebarMenu
            aria-label="Experiments"
            className={cn("shrink-0 pt-1", iconOnly ? "px-2" : "px-2.5 pb-1.5")}
          >
            <SidebarMenuItem className="flex items-center gap-1">
              <SidebarMenuButton
                aria-label={sessionsView ? "Back to navigation" : "Experiments"}
                className={iconOnly ? "flex-none" : "min-w-0 flex-1"}
                onClick={() => {
                  if (iconOnly) setOpen(true);
                  setShowSessions(!sessionsView);
                }}
                tooltip="Experiments"
              >
                <AnimatePresence initial={false} mode="popLayout">
                  <motion.span
                    animate={{ filter: "blur(0px)", opacity: 1, y: 0 }}
                    className={cn("flex min-w-0 items-center gap-2", iconOnly && "shrink-0")}
                    exit={{ filter: reducedMotion ? "none" : "blur(4px)", opacity: 0, y: -3 }}
                    initial={{ filter: reducedMotion ? "none" : "blur(4px)", opacity: 0, y: 3 }}
                    key={sessionsView ? "back" : "experiments"}
                    transition={{ duration: reducedMotion ? 0 : 0.2, ease: [0.22, 1, 0.36, 1] }}
                  >
                    {sessionsView ? (
                      <Icon.back className="size-[17px] shrink-0" />
                    ) : (
                      <Icon.history className="size-[17px] shrink-0" />
                    )}
                    {!iconOnly && (
                      <span className={cn("sidebar-label truncate", styles.label)}>
                        {sessionsView ? "Back" : "Experiments"}
                      </span>
                    )}
                  </motion.span>
                </AnimatePresence>
              </SidebarMenuButton>
              {!iconOnly && !sessionsView && (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      aria-label="New experiment"
                      onClick={newExperiment}
                      size="icon"
                      variant="ghost"
                    >
                      <Icon.add />
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent side="right">New experiment</TooltipContent>
                </Tooltip>
              )}
            </SidebarMenuItem>
          </SidebarMenu>
        )}

        <SidebarContent className="overflow-hidden px-2 pt-1 pb-2">
          <AnimatePresence initial={false} mode="wait">
            <motion.div
              animate={{ filter: "blur(0px)", opacity: 1, x: 0 }}
              className="flex min-h-0 min-w-0 flex-1 flex-col overflow-x-hidden overflow-y-auto overscroll-contain group-data-[collapsible=icon]:[scrollbar-width:none]"
              exit={{
                filter: reducedMotion ? "none" : "blur(4px)",
                opacity: 0,
                x: reducedMotion ? 0 : -6,
              }}
              initial={{
                filter: reducedMotion ? "none" : "blur(4px)",
                opacity: 0,
                x: reducedMotion ? 0 : 6,
              }}
              key={sessionsView ? "sessions" : "navigation"}
              transition={{ duration: reducedMotion ? 0 : 0.18, ease: [0.22, 1, 0.36, 1] }}
            >
              {sessionsView && projectId ? (
                <ExperimentSessions
                  key={`${user?.id}:${projectId}`}
                  onNew={newExperiment}
                  projectId={projectId}
                />
              ) : (
                <SidebarGroup
                  aria-label="Platform"
                  className="px-0.5 py-0 group-data-[collapsible=icon]:px-0"
                >
                  <SidebarGroupContent>
                    <SidebarMenu className="gap-1">
                      <NavSection
                        badges={navJobBadges}
                        entries={platformNav}
                        iconOnly={iconOnly}
                        pathname={location.pathname}
                      />
                    </SidebarMenu>
                  </SidebarGroupContent>
                </SidebarGroup>
              )}
            </motion.div>
          </AnimatePresence>
        </SidebarContent>

        <SidebarFooter className="mx-2 mb-2 shrink-0 gap-1 px-0.5 pt-2 pb-0 group-data-[collapsible=icon]:px-0">
          {!isGuest && (
            <div className="mb-1">
              <RunningJobsButton />
            </div>
          )}
          <SidebarMenu>
            <SidebarMenuItem>
              <ProjectSelector compact={iconOnly} />
            </SidebarMenuItem>
            {isGuest ? (
              <SidebarMenuItem>
                <SidebarMenuButton
                  className="!py-2.5"
                  onClick={requestUpgrade}
                  tooltip="Create account"
                >
                  <Icon.login className="!size-[17px]" />
                  <span className={cn("sidebar-label", styles.label)}>Create account</span>
                </SidebarMenuButton>
              </SidebarMenuItem>
            ) : !isSignedIn ? (
              <SidebarMenuItem>
                <SidebarMenuButton asChild tooltip="Sign in">
                  <Link className="!py-2.5" to="/login">
                    <Icon.login className="!size-[17px]" />
                    <span className={cn("sidebar-label", styles.label)}>Sign in</span>
                  </Link>
                </SidebarMenuButton>
              </SidebarMenuItem>
            ) : null}
            <SidebarMenuItem>
              <AccountMenu onFeedback={() => setFeedbackOpen(true)} />
            </SidebarMenuItem>
          </SidebarMenu>
        </SidebarFooter>

        <FeedbackDialog onOpenChange={setFeedbackOpen} open={feedbackOpen} />
      </div>
    </Sidebar>
  );
}
