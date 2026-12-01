import { Link, Outlet, createRootRouteWithContext, useParams, useRouterState } from "@tanstack/react-router"
import type { QueryClient } from "@tanstack/react-query"

import overmindEyeIcon from "@/assets/overmind-eye-copper.svg"
import { ProjectSwitcher } from "@/components/project-switcher"
import { TooltipProvider } from "@/components/ui/tooltip"
import { ProjectProvider } from "@/lib/controlplane"
import { canonicalProjectId } from "@/lib/project-id"

export const Route = createRootRouteWithContext<{ queryClient: QueryClient }>()({
  component: RootLayout,
  notFoundComponent: NotFound,
})

const navBase =
  "inline-flex h-8 items-center rounded-sm px-2.5 text-sm transition-colors duration-150 outline-none focus-visible:ring-2 focus-visible:ring-ring/60"
const navInactive = "text-muted-foreground hover:bg-foreground/4 hover:text-foreground"
const navActive = "bg-foreground/8 text-foreground [&_.sidebar-label]:font-bold"

function RootLayout() {
  return (
    <ProjectProvider>
      <TooltipProvider>
        <div className="min-h-svh bg-background text-foreground">
          <AppHeader />
          <Outlet />
        </div>
      </TooltipProvider>
    </ProjectProvider>
  )
}

function AppHeader() {
  const params = useParams({ strict: false })
  const pathname = useRouterState({ select: (state) => state.location.pathname })
  const rawProjectId = typeof params.projectId === "string" ? params.projectId : undefined
  const projectId = rawProjectId ? canonicalProjectId(rawProjectId) ?? undefined : undefined
  const section = projectSection(pathname, projectId)

  return (
    <header className="flex h-14 items-center gap-6 border-b border-sidebar-border bg-sidebar px-4">
      {projectId ? (
        <Link
          to="/$projectId"
          params={{ projectId }}
          search={section === "signals" ? true : {}}
          className="flex items-center gap-2.5"
        >
          <Brand />
        </Link>
      ) : (
        <Link to="/" className="flex items-center gap-2.5">
          <Brand />
        </Link>
      )}
      <nav className="flex items-center gap-1">
        <SectionLink projectId={projectId} section={section} name="signals" label="Signals" />
        <SectionLink projectId={projectId} section={section} name="graph" label="Graph" />
        <SectionLink projectId={projectId} section={section} name="traces" label="Traces" />
        <SectionLink projectId={projectId} section={section} name="metrics" label="Metrics" />
        <SectionLink projectId={projectId} section={section} name="logs" label="Logs" />
      </nav>
      <ProjectSwitcher />
    </header>
  )
}

function Brand() {
  return (
    <>
      <img src={overmindEyeIcon} alt="Overmind" className="size-6 shrink-0 object-contain" />
      <span className="font-display text-2xl leading-none tracking-[0.025em] text-foreground">
        overmind
      </span>
      <span className="chip-label rounded-sm border border-sidebar-border bg-card px-1.5 py-0.5 text-xs text-muted-foreground">
        otel
      </span>
    </>
  )
}

function SectionLink({
  projectId,
  section,
  name,
  label,
}: {
  projectId: string | undefined
  section: Section | null
  name: Section
  label: string
}) {
  const search = section === name ? true : {}
  const className = navBase
  if (!projectId) {
    const legacy = legacyPath(name)
    return (
      <Link
        to={legacy}
        activeOptions={{ exact: name === "signals" }}
        className={className}
        inactiveProps={{ className: navInactive }}
        activeProps={{ className: navActive }}
      >
        <span className="sidebar-label">{label}</span>
      </Link>
    )
  }
  if (name === "signals") {
    return (
      <Link
        to="/$projectId"
        params={{ projectId }}
        search={search}
        activeOptions={{ exact: true }}
        className={className}
        inactiveProps={{ className: navInactive }}
        activeProps={{ className: navActive }}
      >
        <span className="sidebar-label">{label}</span>
      </Link>
    )
  }
  if (name === "graph") {
    return (
      <Link
        to="/$projectId/graph"
        params={{ projectId }}
        search={search}
        className={className}
        inactiveProps={{ className: navInactive }}
        activeProps={{ className: navActive }}
      >
        <span className="sidebar-label">{label}</span>
      </Link>
    )
  }
  if (name === "traces") {
    return (
      <Link
        to="/$projectId/traces"
        params={{ projectId }}
        search={search}
        className={className}
        inactiveProps={{ className: navInactive }}
        activeProps={{ className: navActive }}
      >
        <span className="sidebar-label">{label}</span>
      </Link>
    )
  }
  if (name === "metrics") {
    return (
      <Link
        to="/$projectId/metrics"
        params={{ projectId }}
        search={search}
        className={className}
        inactiveProps={{ className: navInactive }}
        activeProps={{ className: navActive }}
      >
        <span className="sidebar-label">{label}</span>
      </Link>
    )
  }
  return (
    <Link
      to="/$projectId/logs"
      params={{ projectId }}
      search={search}
      className={className}
      inactiveProps={{ className: navInactive }}
      activeProps={{ className: navActive }}
    >
      <span className="sidebar-label">{label}</span>
    </Link>
  )
}

function NotFound() {
  return <p className="prose-body p-6 text-sm text-muted-foreground">Project not found.</p>
}

type Section = "signals" | "graph" | "traces" | "metrics" | "logs"

function legacyPath(section: Section): "/" | "/graph" | "/traces" | "/metrics" | "/logs" {
  if (section === "signals") return "/"
  if (section === "graph") return "/graph"
  if (section === "traces") return "/traces"
  if (section === "metrics") return "/metrics"
  return "/logs"
}

function projectSection(pathname: string, projectId: string | undefined): Section | null {
  if (!projectId) return null
  const prefix = `/${projectId}`
  if (pathname !== prefix && !pathname.startsWith(`${prefix}/`)) return null
  const rest = pathname.slice(prefix.length)
  if (rest === "" || rest === "/") return "signals"
  if (rest.startsWith("/graph")) return "graph"
  if (rest.startsWith("/traces")) return "traces"
  if (rest.startsWith("/metrics")) return "metrics"
  if (rest.startsWith("/logs")) return "logs"
  return null
}
