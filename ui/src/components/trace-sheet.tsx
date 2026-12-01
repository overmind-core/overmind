import { useQuery } from "@tanstack/react-query"
import { Link, useNavigate, useParams, useSearch } from "@tanstack/react-router"
import { Maximize2Icon, XIcon } from "lucide-react"

import { StatusBadge } from "@/components/status-badge"
import { TraceView, usageLine } from "@/components/trace-view"
import { Button } from "@/components/ui/button"
import {
  Sheet,
  SheetClose,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { Skeleton } from "@/components/ui/skeleton"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import { errorMessage } from "@/lib/error"
import { formatDuration } from "@/lib/format"
import { traceQuery } from "@/lib/queries"

export function TraceSheet() {
  const { projectId } = useParams({ from: "/$projectId" })
  const search = useSearch({ from: "/$projectId/traces" })
  const navigate = useNavigate({ from: "/$projectId/traces" })
  const traceId = search.trace
  const trace = useQuery({ ...traceQuery(traceId ?? "none"), enabled: Boolean(traceId) })
  const root = trace.data?.root

  function close() {
    void navigate({
      search: (prev) => ({ ...prev, trace: undefined }),
      replace: true,
      resetScroll: false,
    })
  }

  return (
    <Sheet modal={false} open={Boolean(traceId)} onOpenChange={(open) => { if (!open) close() }}>
      <SheetContent
        side="right"
        overlay={false}
        showCloseButton={false}
        className="w-full gap-0 border-l border-border bg-background p-0 sm:max-w-3xl"
        onOpenAutoFocus={(event) => event.preventDefault()}
        onInteractOutside={(event) => event.preventDefault()}
        onPointerDownOutside={(event) => event.preventDefault()}
        onFocusOutside={(event) => event.preventDefault()}
      >
        <SheetHeader className="gap-2">
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0">
              <SheetTitle className="truncate">{root?.name ?? "Trace"}</SheetTitle>
              <SheetDescription className="truncate">
                {root?.serviceName || "unknown service"}
                {trace.data ? ` · ${trace.data.spanCount.toLocaleString()} spans` : ""}
                {root ? ` · ${formatDuration(root.durationNs)}` : ""}
              </SheetDescription>
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              {traceId ? (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button variant="secondary" size="icon-sm" asChild>
                      <Link
                        from="/$projectId/traces"
                        to="/$projectId/traces/$traceId"
                        params={{ projectId, traceId }}
                        search={true}
                        aria-label="Expand trace"
                      >
                        <Maximize2Icon />
                      </Link>
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent>Expand</TooltipContent>
                </Tooltip>
              ) : null}
              <Tooltip>
                <TooltipTrigger asChild>
                  <SheetClose asChild>
                    <Button variant="secondary" size="sm" aria-label="Close">
                      <XIcon />
                      <kbd className="rounded-xs border border-border bg-card px-1 font-mono text-xs text-muted-foreground">
                        Esc
                      </kbd>
                    </Button>
                  </SheetClose>
                </TooltipTrigger>
                <TooltipContent>Close</TooltipContent>
              </Tooltip>
            </div>
          </div>
          {root ? (
            <div className="flex items-center gap-3 text-sm">
              <StatusBadge code={root.statusCode} />
              <span className="truncate text-muted-foreground">
                {usageLine(trace.data?.usage?.totalTokens, trace.data?.usage?.totalCost, trace.data?.usage?.model)}
              </span>
            </div>
          ) : null}
        </SheetHeader>
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
          {trace.isPending ? (
            <div className="grid gap-2">
              <Skeleton className="h-16 w-full" />
              <Skeleton className="h-64 w-full" />
            </div>
          ) : trace.isError ? (
            <p className="text-sm text-destructive">{errorMessage(trace.error)}</p>
          ) : trace.data ? (
            <TraceView spans={trace.data.spans} />
          ) : null}
        </div>
      </SheetContent>
    </Sheet>
  )
}
