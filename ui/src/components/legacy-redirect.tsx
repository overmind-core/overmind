import { useRouter, useRouterState } from "@tanstack/react-router"
import { useEffect, useRef } from "react"

import { SignInRequired } from "@/components/account-panel"
import { getActiveProjectId, useProject } from "@/lib/controlplane"

export function RedirectToActiveProject() {
  const router = useRouter()
  const pathname = useRouterState({ select: (state) => state.location.pathname })
  const searchStr = useRouterState({ select: (state) => state.location.searchStr })
  const hash = useRouterState({ select: (state) => state.location.hash })
  const { projects, defaultProjectId, loading, error, needsAuth } = useProject()
  const started = useRef(false)

  const stored = getActiveProjectId()
  const knownStored = stored && projects.some((project) => project.id === stored) ? stored : null
  const knownDefault =
    defaultProjectId && projects.some((project) => project.id === defaultProjectId)
      ? defaultProjectId
      : null
  const projectId = knownStored ?? knownDefault ?? projects[0]?.id ?? null

  useEffect(() => {
    if (!projectId || started.current) return
    started.current = true
    const tail = pathname === "/" ? "" : pathname
    const hashSuffix = hash ? `#${hash}` : ""
    router.history.replace(`/${projectId}${tail}${searchStr}${hashSuffix}`)
  }, [hash, pathname, projectId, router, searchStr])

  if (loading || projectId) {
    return <p className="prose-body p-6 text-sm text-muted-foreground">Loading project…</p>
  }
  if (error) {
    return <p className="p-6 text-sm text-destructive">{error}</p>
  }
  if (needsAuth) return <SignInRequired />
  return <p className="prose-body p-6 text-sm text-muted-foreground">No projects.</p>
}
