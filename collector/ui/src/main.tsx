import { ClerkProvider } from "@clerk/clerk-react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { RouterProvider, createRouter } from "@tanstack/react-router"
import { StrictMode } from "react"
import { createRoot } from "react-dom/client"

import { ClerkBridge } from "@/components/clerk-bridge"
import { installAutohideScrollbars } from "@/lib/autohide-scrollbars"
import { routeTree } from "./routeTree.gen"
import "./index.css"

installAutohideScrollbars()

const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: 1 } },
})

const router = createRouter({
  routeTree,
  context: { queryClient },
  defaultPreload: "intent",
  search: { strict: true },
})

declare module "@tanstack/react-router" {
  interface Register {
    router: typeof router
  }
}

const root = document.getElementById("root")
if (!root) throw new Error("root element missing")

const tree = (
  <QueryClientProvider client={queryClient}>
    <RouterProvider router={router} />
  </QueryClientProvider>
)

async function clerkPublishableKey(): Promise<string> {
  try {
    const response = await fetch("/api/controlplane/auth/config")
    if (!response.ok) return ""
    const body = (await response.json()) as { clerk_publishable_key?: string }
    return body.clerk_publishable_key?.trim() ?? ""
  } catch {
    return ""
  }
}

void clerkPublishableKey().then((publishableKey) => {
  createRoot(root).render(
    <StrictMode>
      {publishableKey ? (
        <ClerkProvider publishableKey={publishableKey}>
          <ClerkBridge />
          {tree}
        </ClerkProvider>
      ) : (
        tree
      )}
    </StrictMode>,
  )
})
