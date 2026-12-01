import { createFileRoute } from "@tanstack/react-router"

import { RedirectToActiveProject } from "@/components/legacy-redirect"
import { parseTracesSearch } from "@/lib/search"

export const Route = createFileRoute("/traces/$traceId")({
  validateSearch: parseTracesSearch,
  component: RedirectToActiveProject,
})
