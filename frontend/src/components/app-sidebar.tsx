import { type ComponentType, type CSSProperties, type SVGProps, useEffect, useState } from "react";

import { Link, useRouterState, useSearch } from "@tanstack/react-router";

import { identifyUser, trackEvent } from "@/analytics";
import overmindEyeIcon from "@/assets/overmind-eye-copper.svg";
import { AccountMenu } from "@/components/account-menu";
import { FeedbackDialog } from "@/components/feedback-dialog";
import { HeaderCredits } from "@/components/header-credits";
import {
  JobNotificationBadge,
  type JobNotificationBadgeTone,
} from "@/components/job-notification-badge";
import { ProjectSelector } from "@/components/project-selector";
import { RunningJobsButton } from "@/components/running-jobs-button";
import { SettingsMenuButton } from "@/components/settings-menu";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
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
import { useAuthContext } from "@/contexts/auth-context";
import { useAllEvalRunsQuery } from "@/hooks/use-evaluations";
import { useFinetuningJobsQuery } from "@/hooks/use-finetuning";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { useOptimizerExperimentsQuery } from "@/hooks/use-optimizer";
import { useOnboardingStatus } from "@/hooks/use-query";
import { useUnseenSignalCountQuery } from "@/hooks/use-signals";
import { featureFlags } from "@/lib/feature-flags";
import { isGuestAllowedPath } from "@/lib/guest";
import { PUBLIC_PRICING_URL } from "@/lib/marketing";
import { isMac } from "@/lib/platform";
import { buildRunningJobs, type RunningJobKind } from "@/lib/running-jobs";
import {
  clearUnseenCompletionsForKinds,
  kindsForPathname,
  useUnseenCompletions,
} from "@/lib/unseen-job-completions";
import { cn } from "@/lib/utils";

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

const externalLinks = [
  { href: "https://docs.overmindlab.ai", icon: Icon.docs, label: "Docs" },
  { href: "https://discord.gg/TPF722ZKuj", icon: Icon.discord, label: "Discord" },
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
      className="sidebar-label ml-auto shrink-0"
      count={badge.count}
      tone={badge.tone}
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
  const { icon: Icon, label, to } = leaf;
  const guard = useGuestGate();
  const handleClick = isGuestAllowedPath(to) ? undefined : guard();
  return (
    <SidebarMenuItem>
      <SidebarMenuButton asChild isActive={isLeafActive(pathname, to)} tooltip={label}>
        <Link
          className="!py-2.5"
          onClick={handleClick}
          search={(e) => ({
            projectId: e.projectId,
            workspaceTab: undefined,
            ...(to === "/observability" ? { view: "sessions" } : {}),
          })}
          to={to}
        >
          <Icon className="!size-[17px]" />
          <span className="sidebar-label">{label}</span>
          {badge ? <NavJobCountBadge badge={badge} /> : null}
        </Link>
      </SidebarMenuButton>
    </SidebarMenuItem>
  );
}

// The trigger deliberately takes no `tooltip` prop: `CollapsibleTrigger asChild`
// and the tooltip wrapper clash over the ref and swallow the toggle click.
function NavGroupItem({
  group,
  pathname,
  badges,
}: {
  group: NavGroup;
  pathname: string;
  badges: Record<string, NavJobBadge>;
}) {
  const { icon: IconCmp, items, label } = group;
  const guard = useGuestGate();
  const hasActiveChild = items.some((item) => isLeafActive(pathname, item.to));
  return (
    <Collapsible asChild className="group/collapsible" defaultOpen>
      <SidebarMenuItem>
        <CollapsibleTrigger asChild>
          <SidebarMenuButton className="!py-2.5" isActive={hasActiveChild}>
            <IconCmp className="!size-[17px]" />
            <span className="sidebar-label flex-1">{label}</span>
            <Icon.chevronRight className="ml-auto !size-4 shrink-0 text-muted-foreground transition-transform duration-200 group-data-[state=open]/collapsible:rotate-90" />
          </SidebarMenuButton>
        </CollapsibleTrigger>
        <CollapsibleContent>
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
                  className={cn("sidebar-elbow", active && "z-10")}
                  key={item.to}
                  style={
                    {
                      "--elbow-h": `calc(${index} * 2rem + 0.75rem)`,
                      ...(active && { "--elbow-color": "var(--sidebar-foreground)" }),
                    } as CSSProperties
                  }
                >
                  <SidebarMenuSubButton asChild isActive={active}>
                    <Link
                      onClick={isGuestAllowedPath(item.to) ? undefined : guard()}
                      search={(e) => ({ projectId: e.projectId, workspaceTab: undefined })}
                      to={item.to}
                    >
                      <ItemIcon className="!size-[15px]" />
                      <span className="sidebar-label">{item.label}</span>
                      {badges[item.to] ? <NavJobCountBadge badge={badges[item.to]} /> : null}
                    </Link>
                  </SidebarMenuSubButton>
                </SidebarMenuSubItem>
              );
            })}
          </SidebarMenuSub>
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
        return iconOnly ? (
          entry.items.map((leaf) => (
            <NavLink badge={badges[leaf.to]} key={leaf.to} leaf={leaf} pathname={pathname} />
          ))
        ) : (
          <NavGroupItem badges={badges} group={entry} key={entry.label} pathname={pathname} />
        );
      })}
    </>
  );
}

function ExternalNavLink({ href, icon: Icon, label }: (typeof externalLinks)[number]) {
  return (
    <SidebarMenuItem>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button asChild size="icon" variant="ghost">
            <a aria-label={label} href={href} rel="noreferrer" target="_blank">
              <Icon className="size-[17px]" />
            </a>
          </Button>
        </TooltipTrigger>
        <TooltipContent side="right">{label}</TooltipContent>
      </Tooltip>
    </SidebarMenuItem>
  );
}

interface AppSidebarProps {
  onSearchOpen?: () => void;
  /** `"icon"` collapses to a 3 rem rail; focus layouts (the workshop console)
   *  pass `"offcanvas"` to hide the sidebar entirely. */
  collapsible?: "icon" | "offcanvas" | "none";
}

export function AppSidebar({ collapsible = "icon", onSearchOpen }: AppSidebarProps) {
  const { location } = useRouterState();
  const { state, isMobile, toggleSidebar, openMobile } = useSidebar();
  // The 3 rem rail has no room for dropdown groups, so it flattens to leaves.
  const iconOnly = state === "collapsed" && !isMobile;
  const { isSignedIn, isGuest, requestUpgrade, user } = useAuthContext();
  const navJobBadges = useNavJobBadges();
  const { data: me } = useOnboardingStatus(isSignedIn);
  const planLabel = me?.plan === "pro" ? "Pro" : "Free";
  const showPlan = me?.billingEnabled === true;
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
    <Sidebar collapsible={collapsible}>
      {/* px-3 plus a size-8 slot matches the nav column's 12px inset
          (SidebarContent px-1 + SidebarGroup p-2), so the collapsed rail's logo
          lands on the same axis as the icons below it. */}
      <SidebarHeader className="mt-2 flex h-14 shrink-0 flex-row items-center gap-2 px-3 py-0">
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              aria-expanded={isMobile ? openMobile : state === "expanded"}
              aria-label={iconOnly ? "Expand sidebar" : "Collapse sidebar"}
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
                {iconOnly ? <Icon.panelLeftOpen /> : <Icon.panelLeftClose />}
              </span>
            </Button>
          </TooltipTrigger>
          <TooltipContent side="right">
            {iconOnly ? "Expand sidebar" : "Collapse sidebar"}
          </TooltipContent>
        </Tooltip>
        <button
          className="flex h-8 min-w-0 flex-1 items-center gap-2 rounded-md border border-border bg-wash-subtle px-2 text-left text-sm text-muted-foreground transition-colors hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/60 group-data-[collapsible=icon]:hidden"
          onClick={onSearchOpen}
          type="button"
        >
          <Icon.search className="!size-[17px] shrink-0" />
          <span className="sidebar-label flex-1 truncate">Search</span>
          <span className="sidebar-label ml-auto hidden items-center gap-1 sm:flex">
            <kbd className="inline-flex h-5 items-center justify-center rounded-sm border border-border bg-muted px-1.5 font-mono text-xs font-medium text-foreground">
              {isMac ? "⌘" : "Ctrl"}
            </kbd>
            <kbd className="inline-flex h-5 items-center justify-center rounded-sm border border-border bg-muted px-1.5 font-mono text-xs font-medium text-foreground">
              K
            </kbd>
          </span>
        </button>
      </SidebarHeader>

      <SidebarContent className="px-1 py-2">
        <SidebarGroup className="py-0">
          <SidebarGroupContent>
            <SidebarMenu className="gap-1.5">
              {/* The collapsed rail has no header search field, so it exposes a
                  Search icon here instead. */}
              {iconOnly && (
                <SidebarMenuItem>
                  <SidebarMenuButton
                    className="!py-2.5 text-muted-foreground hover:text-foreground"
                    onClick={onSearchOpen}
                    tooltip="Search"
                  >
                    <Icon.search className="!size-[17px] shrink-0" />
                    <span className="sidebar-label">Search</span>
                  </SidebarMenuButton>
                </SidebarMenuItem>
              )}
              <NavSection
                badges={navJobBadges}
                entries={platformNav}
                iconOnly={iconOnly}
                pathname={location.pathname}
              />
            </SidebarMenu>
          </SidebarGroupContent>
        </SidebarGroup>

        <SidebarGroup aria-label="Workspace controls" className="mt-auto pb-0 pt-4">
          <SidebarGroupContent>
            <SidebarMenu>
              {!isGuest && (
                <SidebarMenuItem>
                  <RunningJobsButton />
                </SidebarMenuItem>
              )}
              <SidebarMenuItem>
                <SettingsMenuButton />
              </SidebarMenuItem>
            </SidebarMenu>
          </SidebarGroupContent>
        </SidebarGroup>
        <SidebarGroup aria-label="Help and community" className="py-0">
          <SidebarGroupContent>
            <SidebarMenu className="flex-row gap-1 group-data-[collapsible=icon]:flex-col">
              {externalLinks.map((link) => (
                <ExternalNavLink key={link.label} {...link} />
              ))}
              <SidebarMenuItem>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      aria-label="Feedback"
                      onClick={() => setFeedbackOpen(true)}
                      size="icon"
                      variant="ghost"
                    >
                      <Icon.megaphone className="size-[17px]" />
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent side="right">Feedback</TooltipContent>
                </Tooltip>
              </SidebarMenuItem>
            </SidebarMenu>
          </SidebarGroupContent>
        </SidebarGroup>
      </SidebarContent>

      <SidebarFooter className="mx-3 mb-2 gap-1 border-t border-border/70 px-0 pb-0 pt-2 group-data-[collapsible=icon]:mr-1">
        {!isGuest && (
          <div className="px-2 group-data-[collapsible=icon]:hidden">
            <HeaderCredits />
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
                <span className="sidebar-label">Create account</span>
              </SidebarMenuButton>
            </SidebarMenuItem>
          ) : isSignedIn ? (
            <SidebarMenuItem>
              <div className="flex items-center gap-1 rounded-md transition-colors hover:bg-sidebar-accent focus-within:bg-sidebar-accent">
                <AccountMenu />
                {showPlan ? (
                  <a
                    className="chip-label mr-1 shrink-0 rounded-sm border border-border px-1.5 py-0.5 text-xs text-muted-foreground transition-colors hover:border-sidebar-accent-foreground/30 hover:text-sidebar-accent-foreground group-data-[collapsible=icon]:hidden"
                    href={PUBLIC_PRICING_URL}
                    rel="noreferrer"
                    target="_blank"
                    title="View plans"
                  >
                    {planLabel}
                  </a>
                ) : null}
              </div>
            </SidebarMenuItem>
          ) : (
            <SidebarMenuItem>
              <SidebarMenuButton asChild tooltip="Sign in">
                <Link className="!py-2.5" to="/login">
                  <Icon.login className="!size-[17px]" />
                  <span className="sidebar-label">Sign in</span>
                </Link>
              </SidebarMenuButton>
            </SidebarMenuItem>
          )}
        </SidebarMenu>
      </SidebarFooter>

      <FeedbackDialog onOpenChange={setFeedbackOpen} open={feedbackOpen} />
    </Sidebar>
  );
}
