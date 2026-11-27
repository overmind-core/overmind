import { useQueryClient } from "@tanstack/react-query"
import {
  createContext,
  createElement,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react"

export interface ControlPlaneUser {
  id: string
  email: string
  display_name: string
  created_at_ms: number
  disabled_at_ms: number | null
}

export interface ControlPlaneProject {
  id: string
  slug: string
  name: string
  owner_user_id: string
  created_at_ms: number
  deleted_at_ms: number | null
}

export interface ControlPlaneProjectMember {
  id: string
  project_id: string
  user_id: string
  email: string | null
  display_name: string | null
  role: "owner" | "admin" | "member" | "viewer"
  created_at_ms: number
}

export type ApiKeyScope = "ingest" | "read" | "admin"

export interface ControlPlaneApiKey {
  id: string
  project_id: string
  name: string
  key_prefix: string
  scopes: ApiKeyScope[]
  revoked_at_ms: number | null
  last_used_at_ms: number | null
  created_at_ms: number
}

export interface AuthResponse {
  user: ControlPlaneUser
  session_token: string
}

export interface MeResponse {
  user: ControlPlaneUser | null
  auth_required: boolean
  default_project_id: string
}

export interface ListProjectsResponse {
  projects: ControlPlaneProject[]
  default_project_id: string
}

const PROJECT_STORAGE_KEY = "overmind.active_project_id"
const SESSION_STORAGE_KEY = "overmind.session_token"

let activeProjectIdMemory: string | null = readStorage(PROJECT_STORAGE_KEY)
let sessionTokenMemory: string | null = readStorage(SESSION_STORAGE_KEY)

function readStorage(key: string): string | null {
  if (typeof window === "undefined") return null
  try {
    const value = window.localStorage.getItem(key)
    return value && value.trim().length > 0 ? value.trim() : null
  } catch {
    return null
  }
}

function writeStorage(key: string, value: string | null): void {
  if (typeof window === "undefined") return
  try {
    if (value && value.trim().length > 0) {
      window.localStorage.setItem(key, value.trim())
    } else {
      window.localStorage.removeItem(key)
    }
  } catch {
    // Ignore storage quota or private-mode errors.
  }
}

export function getActiveProjectId(): string | null {
  return activeProjectIdMemory
}

export function setActiveProjectIdSync(projectId: string | null): void {
  activeProjectIdMemory = projectId
  writeStorage(PROJECT_STORAGE_KEY, projectId)
}

export function getSessionToken(): string | null {
  return sessionTokenMemory
}

export function setSessionTokenSync(token: string | null): void {
  sessionTokenMemory = token
  writeStorage(SESSION_STORAGE_KEY, token)
}

export function apiBaseUrl(): string {
  const configured = import.meta.env.VITE_OTEL_URL
  if (configured) return configured.replace(/\/$/, "")
  if (typeof window !== "undefined") return window.location.origin
  return "http://127.0.0.1:4318"
}

export class ControlPlaneApiError extends Error {
  status: number

  constructor(status: number, message: string) {
    super(message)
    this.name = "ControlPlaneApiError"
    this.status = status
  }
}

async function cpFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers)
  if (init?.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json")
  }
  const token = getSessionToken()
  if (token && !headers.has("Authorization")) {
    headers.set("Authorization", `Bearer ${token}`)
  }

  const res = await fetch(`${apiBaseUrl()}/api/controlplane${path}`, {
    ...init,
    headers,
  })
  const text = await res.text()
  let parsed: unknown = null
  if (text.length > 0) {
    try {
      parsed = JSON.parse(text)
    } catch {
      parsed = { error: text }
    }
  }
  if (!res.ok) {
    const msg =
      parsed && typeof parsed === "object" && "error" in parsed && typeof parsed.error === "string"
        ? parsed.error
        : `Request failed (${res.status})`
    throw new ControlPlaneApiError(res.status, msg)
  }
  return parsed as T
}

export function fetchAuthMe(): Promise<MeResponse> {
  return cpFetch<MeResponse>("/auth/me")
}

export function registerUser(input: {
  email: string
  password: string
  display_name?: string
}): Promise<AuthResponse> {
  return cpFetch<AuthResponse>("/auth/register", {
    method: "POST",
    body: JSON.stringify(input),
  })
}

export function loginUser(input: { email: string; password: string }): Promise<AuthResponse> {
  return cpFetch<AuthResponse>("/auth/login", {
    method: "POST",
    body: JSON.stringify(input),
  })
}

export function logoutUser(): Promise<{ ok: boolean }> {
  return cpFetch<{ ok: boolean }>("/auth/logout", {
    method: "POST",
  })
}

export function fetchProjects(): Promise<ListProjectsResponse> {
  return cpFetch<ListProjectsResponse>("/projects")
}

export function createProject(input: {
  name: string
  slug?: string
}): Promise<{ project: ControlPlaneProject }> {
  return cpFetch<{ project: ControlPlaneProject }>("/projects", {
    method: "POST",
    body: JSON.stringify(input),
  })
}

export function updateProject(
  projectId: string,
  input: { name: string },
): Promise<{ project: ControlPlaneProject }> {
  return cpFetch<{ project: ControlPlaneProject }>(`/projects/${encodeURIComponent(projectId)}`, {
    method: "PATCH",
    body: JSON.stringify(input),
  })
}

export function deleteProject(projectId: string): Promise<{ ok: boolean }> {
  return cpFetch<{ ok: boolean }>(`/projects/${encodeURIComponent(projectId)}`, {
    method: "DELETE",
  })
}

export function fetchProjectMembers(
  projectId: string,
): Promise<{ members: ControlPlaneProjectMember[] }> {
  return cpFetch<{ members: ControlPlaneProjectMember[] }>(
    `/projects/${encodeURIComponent(projectId)}/members`,
  )
}

export function addProjectMember(
  projectId: string,
  input: { email: string; role: string },
): Promise<{ member: ControlPlaneProjectMember }> {
  return cpFetch<{ member: ControlPlaneProjectMember }>(
    `/projects/${encodeURIComponent(projectId)}/members`,
    {
      method: "POST",
      body: JSON.stringify(input),
    },
  )
}

export function removeProjectMember(projectId: string, userId: string): Promise<{ ok: boolean }> {
  return cpFetch<{ ok: boolean }>(
    `/projects/${encodeURIComponent(projectId)}/members/${encodeURIComponent(userId)}`,
    { method: "DELETE" },
  )
}

export function fetchProjectApiKeys(
  projectId: string,
): Promise<{ api_keys: ControlPlaneApiKey[] }> {
  return cpFetch<{ api_keys: ControlPlaneApiKey[] }>(
    `/projects/${encodeURIComponent(projectId)}/api-keys`,
  )
}

export function createProjectApiKey(
  projectId: string,
  input: { name: string; scopes?: ApiKeyScope[] },
): Promise<{ key: ControlPlaneApiKey; raw_key: string }> {
  return cpFetch<{ key: ControlPlaneApiKey; raw_key: string }>(
    `/projects/${encodeURIComponent(projectId)}/api-keys`,
    {
      method: "POST",
      body: JSON.stringify(input),
    },
  )
}

export function revokeProjectApiKey(projectId: string, keyId: string): Promise<{ ok: boolean }> {
  return cpFetch<{ ok: boolean }>(
    `/projects/${encodeURIComponent(projectId)}/api-keys/${encodeURIComponent(keyId)}`,
    { method: "DELETE" },
  )
}

export interface ProjectContextValue {
  projects: ControlPlaneProject[]
  activeProjectId: string | null
  activeProject: ControlPlaneProject | null
  defaultProjectId: string | null
  user: ControlPlaneUser | null
  authRequired: boolean
  loading: boolean
  error: string | null
  selectProject: (projectId: string) => void
  refresh: () => Promise<void>
  applyAuthSession: (auth: AuthResponse) => Promise<void>
  signOut: () => Promise<void>
}

const ProjectContext = createContext<ProjectContextValue | null>(null)

export function ProjectProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient()
  const [projects, setProjects] = useState<ControlPlaneProject[]>([])
  const [activeProjectId, setActiveProjectId] = useState<string | null>(() => getActiveProjectId())
  const [defaultProjectId, setDefaultProjectId] = useState<string | null>(null)
  const [user, setUser] = useState<ControlPlaneUser | null>(null)
  const [authRequired, setAuthRequired] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const fetchAndSync = useCallback(async () => {
    const me = await fetchAuthMe()
    setUser(me.user)
    setAuthRequired(me.auth_required)
    setDefaultProjectId(me.default_project_id)

    if (me.auth_required && !me.user) {
      setProjects([])
      setActiveProjectId(null)
      setActiveProjectIdSync(null)
      return
    }

    const list = await fetchProjects()
    setProjects(list.projects)
    const current = getActiveProjectId()
    const validCurrent = current && list.projects.some((p) => p.id === current) ? current : null
    const resolved = validCurrent ?? list.default_project_id ?? list.projects[0]?.id ?? null
    const changed = resolved !== current
    setActiveProjectId(resolved)
    setActiveProjectIdSync(resolved)
    if (changed && resolved) {
      void queryClient.invalidateQueries()
    }
  }, [queryClient])

  const refresh = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      await fetchAndSync()
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load projects")
    } finally {
      setLoading(false)
    }
  }, [fetchAndSync])

  useEffect(() => {
    let cancelled = false
    fetchAndSync()
      .catch((err: unknown) => {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to load projects")
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [fetchAndSync])

  const selectProject = useCallback(
    (projectId: string) => {
      if (projectId === getActiveProjectId()) return
      setActiveProjectIdSync(projectId)
      setActiveProjectId(projectId)
      void queryClient.invalidateQueries()
    },
    [queryClient],
  )

  const applyAuthSession = useCallback(
    async (auth: AuthResponse) => {
      setSessionTokenSync(auth.session_token)
      setUser(auth.user)
      await refresh()
      void queryClient.invalidateQueries()
    },
    [queryClient, refresh],
  )

  const signOut = useCallback(async () => {
    try {
      await logoutUser()
    } catch {
      // Clear local session even if server token already expired.
    }
    setSessionTokenSync(null)
    setUser(null)
    await refresh()
    void queryClient.invalidateQueries()
  }, [queryClient, refresh])

  const activeProject = useMemo(
    () => projects.find((p) => p.id === activeProjectId) ?? null,
    [projects, activeProjectId],
  )

  const value = useMemo<ProjectContextValue>(
    () => ({
      projects,
      activeProjectId,
      activeProject,
      defaultProjectId,
      user,
      authRequired,
      loading,
      error,
      selectProject,
      refresh,
      applyAuthSession,
      signOut,
    }),
    [
      projects,
      activeProjectId,
      activeProject,
      defaultProjectId,
      user,
      authRequired,
      loading,
      error,
      selectProject,
      refresh,
      applyAuthSession,
      signOut,
    ],
  )

  return createElement(ProjectContext.Provider, { value }, children)
}

export function useProject(): ProjectContextValue {
  const ctx = useContext(ProjectContext)
  if (!ctx) {
    throw new Error("useProject must be used inside ProjectProvider")
  }
  return ctx
}
