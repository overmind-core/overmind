import { createFileRoute, redirect, stripSearchParams } from "@tanstack/react-router";

import { parseTracesSearch } from "@/lib/otel-rpc/search";

export const Route = createFileRoute("/_auth/telemetry/")({
  beforeLoad: ({ search }) => {
    throw redirect({
      replace: true,
      search: { projectId: search.projectId },
      to: "/observability",
    });
  },
  component: () => null,
  search: {
    middlewares: [
      stripSearchParams({
        asc: false,
        llm: false,
        order: "start",
        range: "24h",
        status: "any",
      }),
    ],
  },
  validateSearch: parseTracesSearch,
});
