import { Outlet, createFileRoute, stripSearchParams } from "@tanstack/react-router"

import { parseTracesSearch } from "@/lib/search"

export const Route = createFileRoute("/$projectId/traces")({
  validateSearch: parseTracesSearch,
  search: {
    middlewares: [
      stripSearchParams({
        range: "24h",
        order: "start",
        status: "any",
        asc: false,
        llm: false,
      }),
    ],
  },
  component: () => <Outlet />,
})
