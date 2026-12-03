import { Outlet, createFileRoute, redirect } from "@tanstack/react-router"

import { SignInRequired } from "@/components/account-panel"
import { getActiveProjectId, setActiveProjectIdSync, useProject } from "@/lib/controlplane"
import { canonicalProjectId } from "@/lib/project-id"

export const Route = createFileRoute("/$projectId")({
  params: {
    parse: (params) => {
      const projectId = canonicalProjectId(params.projectId)
      if (!projectId) return false
      return { projectId }
    },
    stringify: (params) => ({ projectId: params.projectId }),
  },
  beforeLoad: ({ params, location, context }) => {
    const segment = location.pathname.split("/").filter(Boolean)[0]
    if (segment && segment !== params.projectId) {
      throw redirect({
        href: location.href.replace(/^\/[^/?#]+/, `/${params.projectId}`),
        replace: true,
      })
    }
    const previous = getActiveProjectId()
    if (previous !== params.projectId) {
      setActiveProjectIdSync(params.projectId)
      void context.queryClient.invalidateQueries()
    }
  },
  component: ProjectLayout,
})

function ProjectLayout() {
  const { projectId } = Route.useParams()
  const { projects, loading, error, needsAuth } = useProject()
  const known = projects.some((project) => project.id === projectId)

  if (loading) return <Outlet />
  if (needsAuth) return <SignInRequired />
  if (error && projects.length === 0) {
    return <p className="p-6 text-sm text-destructive">{error}</p>
  }
  if (!known) {
    return (
      <p className="prose-body p-6 text-sm text-muted-foreground">
        Project {projectId} is not available.
      </p>
    )
  }
  return <Outlet />
}
