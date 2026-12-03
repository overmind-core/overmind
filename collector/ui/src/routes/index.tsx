import { createFileRoute } from "@tanstack/react-router"

import { RedirectToActiveProject } from "@/components/legacy-redirect"
import { parseSignalsSearch } from "@/lib/page-search"

export const Route = createFileRoute("/")({
  validateSearch: parseSignalsSearch,
  component: RedirectToActiveProject,
})
