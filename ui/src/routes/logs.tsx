import { createFileRoute } from "@tanstack/react-router"

import { RedirectToActiveProject } from "@/components/legacy-redirect"
import { parseLogsSearch } from "@/lib/page-search"

export const Route = createFileRoute("/logs")({
  validateSearch: parseLogsSearch,
  component: RedirectToActiveProject,
})
