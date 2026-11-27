import { Link, Outlet, createRootRouteWithContext } from "@tanstack/react-router"
import type { QueryClient } from "@tanstack/react-query"

import overmindEyeIcon from "@/assets/overmind-eye-copper.svg"
import { ProjectSwitcher } from "@/components/project-switcher"
import { TooltipProvider } from "@/components/ui/tooltip"
import { ProjectProvider } from "@/lib/controlplane"
import { parseTracesSearch } from "@/lib/search"

export const Route = createRootRouteWithContext<{ queryClient: QueryClient }>()({
  validateSearch: parseTracesSearch,
  component: RootLayout,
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
          <header className="flex h-14 items-center gap-6 border-b border-sidebar-border bg-sidebar px-4">
            <Link to="/" className="flex items-center gap-2.5">
              <img
                src={overmindEyeIcon}
                alt="Overmind"
                className="size-6 shrink-0 object-contain"
              />
              <span className="font-display text-2xl leading-none tracking-[0.025em] text-foreground">
                overmind
              </span>
              <span className="chip-label rounded-sm border border-sidebar-border bg-card px-1.5 py-0.5 text-xs text-muted-foreground">
                otel
              </span>
            </Link>
            <nav className="flex items-center gap-1">
              <Link
                to="/"
                activeOptions={{ exact: true }}
                className={navBase}
                inactiveProps={{ className: navInactive }}
                activeProps={{ className: navActive }}
              >
                <span className="sidebar-label">Signals</span>
              </Link>
              <Link
                to="/graph"
                className={navBase}
                inactiveProps={{ className: navInactive }}
                activeProps={{ className: navActive }}
              >
                <span className="sidebar-label">Graph</span>
              </Link>
              <Link
                to="/traces"
                search={(prev) => prev}
                className={navBase}
                inactiveProps={{ className: navInactive }}
                activeProps={{ className: navActive }}
              >
                <span className="sidebar-label">Traces</span>
              </Link>
              <Link
                to="/metrics"
                className={navBase}
                inactiveProps={{ className: navInactive }}
                activeProps={{ className: navActive }}
              >
                <span className="sidebar-label">Metrics</span>
              </Link>
              <Link
                to="/logs"
                className={navBase}
                inactiveProps={{ className: navInactive }}
                activeProps={{ className: navActive }}
              >
                <span className="sidebar-label">Logs</span>
              </Link>
            </nav>
            <ProjectSwitcher />
          </header>
          <Outlet />
        </div>
      </TooltipProvider>
    </ProjectProvider>
  )
}
