import { createFileRoute } from "@tanstack/react-router"

import { RedirectToActiveProject } from "@/components/legacy-redirect"
import { parseTracesSearch } from "@/lib/search"

export const Route = createFileRoute("/traces/")({
  validateSearch: parseTracesSearch,
  component: RedirectToActiveProject,
})
