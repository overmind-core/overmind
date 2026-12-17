import {
  type ComponentProps,
  type ComponentType,
  type SVGProps,
  useEffect,
  useRef,
  useState,
} from "react";

import { Link, useRouterState, useSearch } from "@tanstack/react-router";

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
import { Kbd } from "@/components/ui/kbd";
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
import { ChatHistory } from "@/components/workspace/chat-history";
import { useAuthContext } from "@/contexts/auth-context";
import { useAllEvalRunsQuery } from "@/hooks/use-evaluations";
import { useFinetuningJobsQuery } from "@/hooks/use-finetuning";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { featureFlags } from "@/lib/feature-flags";
import { isGuestAllowedPath } from "@/lib/guest";
import { navigationKeys } from "@/lib/keyboard-shortcuts";
import { isMac } from "@/lib/platform";
import { buildRunningJobs, type RunningJobKind } from "@/lib/running-jobs";
import { localStore } from "@/lib/storage";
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

const homeNav: NavLeaf = { flag: null, icon: Icon.home, label: "Home", to: "/" };

const platformNavTree: NavEntry[] = [
  { flag: null, icon: Icon.grid, label: "Board", to: "/board" },
  { flag: null, icon: Icon.agent, label: "Agent runs", to: "/bots" },
  { flag: null, icon: Icon.gitBranch, label: "Capabilities", to: "/agent" },
  {
    icon: Icon.observability,
    items: [
      { flag: null, icon: Icon.chartBar, label: "Reporting", to: "/telemetry/reporting" },
      { flag: null, icon: Icon.observability, label: "Tracing", to: "/observability" },
      { flag: "graph", icon: Icon.gitBranch, label: "Graph", to: "/telemetry/graph" },
    ],
    label: "Observability",
  },
  { flag: "datasets", icon: Icon.dataset, label: "Datasets", to: "/datasets" },
  { flag: "evaluations", icon: Icon.eval, label: "Evaluations", to: "/evaluations" },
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
const onboardingNav: NavLeaf = {
  flag: null,
  icon: Icon.play,
  label: "Onboarding",
  to: "/onboarding",
};

const configNavTree: NavLeaf[] = [
  onboardingNav,
  { flag: null, icon: Icon.settings, label: "Settings", to: "/settings" },
  { flag: null, icon: Icon.project, label: "Projects", to: "/projects" },
  { flag: null, icon: Icon.integrations, label: "Integrations", to: "/integrations" },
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
  homeNav,
  ...platformNav.flatMap((entry) => (isGroup(entry) ? entry.items : [entry])),
  ...configNav,
];

const isLeafActive = (pathname: string, to: string): boolean =>
  pathname === to ||
  (to !== "/" && pathname.startsWith(to)) ||
  (to === "/agent" && pathname.startsWith("/capabilities"));

const JOB_KIND_ROUTE: Record<RunningJobKind, string> = {
  eval: "/evaluations",
  finetuning: "/training",
};

type NavJobBadge = { count: number; tone: JobNotificationBadgeTone };

/** Shares query keys with notifications so react-query dedupes the polling. */
function useNavJobBadges(): Record<string, NavJobBadge> {
  const { projectId } = useSearch({ from: "/_auth" });
  const ftQuery = useFinetuningJobsQuery(projectId);
  const evalQuery = useAllEvalRunsQuery(projectId);
  const unseen = useUnseenCompletions();

  const running = buildRunningJobs({
    evalRuns: evalQuery.data?.results,
    finetuning: ftQuery.data?.results,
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
        ...(to === "/observability" ? { view: "roots" } : {}),
      })}
      to={to}
    />
  );
}

function shortcutTooltip(label: string, shortcut?: string) {
  if (!shortcut) return label;
  return {
    children: (
      <span className="inline-flex items-center gap-2">
        {label}
        <Kbd>{shortcut}</Kbd>
      </span>
    ),
  };
}

const searchShortcut = isMac ? "⌘K" : "Ctrl K";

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
  const key = navigationKeys[to];
  const shortcut = key ? `${isMac ? "⌘" : "Ctrl "}${key.toUpperCase()}` : undefined;
  return (
    <SidebarMenuItem>
      <SidebarMenuButton asChild isActive={active} tooltip={shortcutTooltip(label, shortcut)}>
        <NavDestination
          aria-current={active ? "page" : undefined}
          data-shortcut={shortcut}
          leaf={leaf}
        >
          <Glyph />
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
              <Glyph />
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
            <Glyph />
            <span className={cn("sidebar-label flex-1 truncate", styles.label)}>{label}</span>
            {!open && summaryBadge && <NavJobCountBadge badge={summaryBadge} />}
            <Icon.chevronRight className={cn("!size-3.5 text-muted-foreground", styles.chevron)} />
          </SidebarMenuButton>
        </CollapsibleTrigger>
        <CollapsibleContent className={styles.disclosure} forceMount inert={!open}>
          <div>
            <SidebarMenuSub className="mr-0 border-border/70 pr-0">
              {items.map((item) => {
                const ItemIcon = item.icon;
                const active = isLeafActive(pathname, item.to);
                return (
                  <SidebarMenuSubItem key={item.to}>
                    <SidebarMenuSubButton asChild className={styles.session} isActive={active}>
                      <NavDestination aria-current={active ? "page" : undefined} leaf={item}>
                        <ItemIcon className="!size-3.5" />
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

const navigationPinKey = "workspace.navigation.pinned";

interface AppSidebarProps {
  onSearchOpen?: () => void;
  /** `"icon"` collapses to a 3 rem rail; focus layouts (the workshop console)
   *  pass `"offcanvas"` to hide the sidebar entirely. */
  collapsible?: "icon" | "offcanvas" | "none";
}

export function AppSidebar({ collapsible = "icon", onSearchOpen }: AppSidebarProps) {
  const { projectId, chat } = useSearch({ from: "/_auth" });
  const { location } = useRouterState();
  const { state, isMobile, toggleSidebar, openMobile, setOpenMobile, setOpen } = useSidebar();
  const [pinned, setPinned] = useState(() => localStore.get(navigationPinKey) !== "false");
  const [peeking, setPeeking] = useState<"hover" | "focus" | null>(null);
  const edge = useRef<HTMLButtonElement>(null);
  const unpinned = !isMobile && !pinned && collapsible === "icon";
  useEffect(() => {
    if (!unpinned) setPeeking(null);
  }, [unpinned]);
  const togglePin = () => {
    localStore.set(navigationPinKey, String(!pinned));
    if (!pinned) setOpen(true);
    setPinned(!pinned);
    setPeeking(null);
    if (pinned) requestAnimationFrame(() => edge.current?.focus({ preventScroll: true }));
  };
  useEffect(() => {
    if (!peeking) return;
    const dismiss = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (document.activeElement?.closest("[data-slot=sidebar-container]")) edge.current?.focus();
      setPeeking(null);
    };
    window.addEventListener("keydown", dismiss);
    return () => window.removeEventListener("keydown", dismiss);
  }, [peeking]);
  const iconOnly = unpinned || (state === "collapsed" && !isMobile && collapsible === "icon");
  const sidebarOpen = isMobile ? openMobile : !unpinned && state === "expanded";
  const toggleLabel = unpinned
    ? "Pin and expand sidebar"
    : sidebarOpen
      ? "Collapse sidebar"
      : "Expand sidebar";
  const { isSignedIn, isGuest, requestUpgrade, user } = useAuthContext();
  const navJobBadges = useNavJobBadges();
  const [feedbackOpen, setFeedbackOpen] = useState(false);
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
    <>
      {unpinned && (
        <button
          aria-expanded={!!peeking}
          aria-label="Show navigation"
          className={styles.edge}
          onClick={() => setPeeking("focus")}
          onPointerMove={(event) => {
            if (event.pointerType === "mouse" && !peeking) setPeeking("hover");
          }}
          ref={edge}
          type="button"
        />
      )}
      <Sidebar
        collapsible={collapsible}
        unpinnedRail={unpinned}
        {...(unpinned
          ? {
              className: styles.unpinned,
              inert: !peeking,
              onBlur: (event: React.FocusEvent<HTMLDivElement>) => {
                if (
                  !event.currentTarget.contains(event.relatedTarget) &&
                  !event.currentTarget.matches(":hover")
                )
                  setPeeking(null);
              },
              onPointerLeave: (event: React.PointerEvent<HTMLDivElement>) => {
                if (
                  peeking === "hover" &&
                  !event.currentTarget.querySelector('[aria-expanded="true"][aria-haspopup]')
                )
                  setPeeking(null);
              },
            }
          : {})}
      >
        <div className={cn("flex h-full min-h-0 flex-col", styles.shell)} data-compact={iconOnly}>
          <SidebarHeader className={cn("shrink-0 items-start px-2.5 pt-4 pb-0", styles.header)}>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  aria-expanded={sidebarOpen}
                  aria-label={toggleLabel}
                  className="group/brand relative shrink-0"
                  onClick={unpinned ? togglePin : toggleSidebar}
                  size="icon"
                  variant="ghost"
                >
                  <img
                    alt=""
                    className="size-5.5 object-contain transition-opacity duration-200 group-hover/brand:opacity-0 group-focus-visible/brand:opacity-0 motion-reduce:transition-none"
                    src={overmindEyeIcon}
                  />
                  <span className="absolute inset-0 flex items-center justify-center opacity-0 transition-opacity duration-200 group-hover/brand:opacity-100 group-focus-visible/brand:opacity-100 motion-reduce:transition-none">
                    <Icon.sidebar />
                  </span>
                </Button>
              </TooltipTrigger>
              <TooltipContent side="right">{toggleLabel}</TooltipContent>
            </Tooltip>
            {onSearchOpen && (
              <SidebarMenuButton
                aria-label="Search"
                className={cn("min-w-0 bg-wash-subtle", styles.search)}
                data-shortcut={searchShortcut}
                onClick={() => {
                  if (isMobile) setOpenMobile(false);
                  onSearchOpen();
                }}
                tooltip={shortcutTooltip("Search", searchShortcut)}
              >
                <Icon.search />
                <span className={cn("sidebar-label flex-1 truncate", styles.label)}>Search</span>
              </SidebarMenuButton>
            )}
            {!isMobile && !iconOnly && collapsible === "icon" && (
              <Button
                aria-label="Unpin sidebar"
                className={cn(styles.pin, "text-muted-foreground")}
                onClick={togglePin}
                size="icon-sm"
                title="Unpin sidebar"
                variant="ghost"
              >
                <Icon.pinned />
              </Button>
            )}
          </SidebarHeader>

          {projectId && !isGuest && (
            <SidebarMenu
              aria-label="Home"
              className={cn("shrink-0 pt-1", iconOnly ? "px-2" : "px-2.5")}
            >
              <NavLink leaf={homeNav} pathname={location.pathname} />
            </SidebarMenu>
          )}

          <SidebarContent className="overflow-hidden px-2 pt-1 pb-2 md:pt-0.5">
            <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-x-hidden overflow-y-auto overscroll-contain group-data-[collapsible=icon]:[scrollbar-width:none]">
              <SidebarGroup
                aria-label="Platform"
                className="px-0.5 py-0 group-data-[collapsible=icon]:px-0"
              >
                <SidebarGroupContent>
                  <SidebarMenu className="gap-1 md:gap-0.5">
                    <NavSection
                      badges={navJobBadges}
                      entries={platformNav}
                      iconOnly={iconOnly}
                      pathname={location.pathname}
                    />
                  </SidebarMenu>
                </SidebarGroupContent>
              </SidebarGroup>
              {projectId && !isGuest && !iconOnly && location.pathname === "/" && (
                <ChatHistory
                  key={`chats-${projectId}`}
                  onSelect={() => {
                    if (isMobile) setOpenMobile(false);
                  }}
                  projectId={projectId}
                  selected={chat}
                />
              )}
            </div>
          </SidebarContent>

          <SidebarFooter className="mx-2 mb-2 shrink-0 gap-1 border-t border-border/70 px-0.5 pt-2 pb-0 group-data-[collapsible=icon]:px-0">
            {!isGuest && (
              <div className="mb-1">
                <RunningJobsButton />
              </div>
            )}
            <SidebarMenu>
              {!isGuest && <NavLink leaf={onboardingNav} pathname={location.pathname} />}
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
                    <Icon.login />
                    <span className={cn("sidebar-label", styles.label)}>Create account</span>
                  </SidebarMenuButton>
                </SidebarMenuItem>
              ) : !isSignedIn ? (
                <SidebarMenuItem>
                  <SidebarMenuButton asChild tooltip="Sign in">
                    <Link className="!py-2.5" to="/login">
                      <Icon.login />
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
    </>
  );
}

export function AppSidebarPreview({ pathname = "/" }: { pathname?: string }) {
  return (
    <div className="group h-full w-12 bg-sidebar" data-collapsible="icon">
      <Sidebar className="!w-12" collapsible="none">
        <div className={cn("flex h-full min-h-0 flex-col", styles.shell)} data-compact="true">
          <SidebarHeader className={cn("shrink-0 items-start px-2.5 pt-4 pb-0", styles.header)}>
            <Button aria-label="Expand sidebar" size="icon" variant="ghost">
              <img alt="" className="size-5.5 object-contain" src={overmindEyeIcon} />
            </Button>
            <SidebarMenuButton
              aria-label="Search"
              className={cn("min-w-0 bg-wash-subtle", styles.search)}
            >
              <Icon.search />
              <span className={styles.label}>Search</span>
            </SidebarMenuButton>
          </SidebarHeader>
          <SidebarMenu className="shrink-0 px-2 pt-1">
            <NavLink leaf={homeNav} pathname={pathname} />
          </SidebarMenu>
          <SidebarContent className="overflow-hidden px-2 pt-1 pb-2 md:pt-0.5">
            <SidebarGroup className="px-0 py-0">
              <SidebarGroupContent>
                <SidebarMenu className="gap-1 md:gap-0.5">
                  <NavSection entries={platformNav} iconOnly pathname={pathname} />
                </SidebarMenu>
              </SidebarGroupContent>
            </SidebarGroup>
          </SidebarContent>
          <SidebarFooter>
            <SidebarMenu>
              <SidebarMenuItem>
                <SidebarMenuButton aria-label="Notifications">
                  <Icon.bell />
                  <span className={styles.label}>Notifications</span>
                </SidebarMenuButton>
              </SidebarMenuItem>
              <NavLink leaf={onboardingNav} pathname={pathname} />
            </SidebarMenu>
          </SidebarFooter>
        </div>
      </Sidebar>
    </div>
  );
}
