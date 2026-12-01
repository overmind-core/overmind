import { createFileRoute } from "@tanstack/react-router";

import { AgentPage } from "@/components/agent-page";

// Home shows the project map until the Home page lands.
export const Route = createFileRoute("/_auth/")({
  component: AgentPage,
});
