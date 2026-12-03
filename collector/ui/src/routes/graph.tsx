import { createFileRoute } from "@tanstack/react-router"

import { RedirectToActiveProject } from "@/components/legacy-redirect"
import { parseGraphSearch } from "@/lib/page-search"

export const Route = createFileRoute("/graph")({
  validateSearch: parseGraphSearch,
  component: RedirectToActiveProject,
})
