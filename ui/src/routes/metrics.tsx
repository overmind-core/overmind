import { createFileRoute } from "@tanstack/react-router"

import { RedirectToActiveProject } from "@/components/legacy-redirect"
import { parseMetricsSearch } from "@/lib/page-search"

export const Route = createFileRoute("/metrics")({
  validateSearch: parseMetricsSearch,
  component: RedirectToActiveProject,
})
