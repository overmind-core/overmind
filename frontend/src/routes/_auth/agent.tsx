import { createFileRoute } from "@tanstack/react-router";

import { AgentPage } from "@/components/agent-page";

export const Route = createFileRoute("/_auth/agent")({ component: AgentPage });
