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
  jwt_token: string
  jwt_expires_at_ms: number
}

export type AuthKind = "jwt" | "api_key" | "session" | "clerk"

export interface MeResponse {
  user: ControlPlaneUser | null
  auth_kind: AuthKind | null
  project_id: string | null
  scopes: ApiKeyScope[]
  auth_required: boolean
  default_project_id: string
}

export interface IssueTokenResponse {
  jwt_token: string
  token_type: "Bearer"
  expires_at_ms: number
  project_id: string | null
  scopes: ApiKeyScope[]
}

export interface ListProjectsResponse {
  projects: ControlPlaneProject[]
  default_project_id: string
}

const PROJECT_STORAGE_KEY = "overmind.active_project_id"
const AUTH_TOKEN_STORAGE_KEY = "overmind.session_token"

let activeProjectIdMemory: string | null = readStorage(PROJECT_STORAGE_KEY)
let authTokenMemory: string | null = readStorage(AUTH_TOKEN_STORAGE_KEY)
let authTokenGetter: (() => Promise<string | null>) | null = null
const projectListeners = new Set<(projectId: string | null) => void>()
const authListeners = new Set<() => void>()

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

export function subscribeActiveProjectId(
  listener: (projectId: string | null) => void,
): () => void {
  projectListeners.add(listener)
  return () => {
    projectListeners.delete(listener)
  }
}

export function setActiveProjectIdSync(projectId: string | null): void {
  const next = projectId && projectId.trim().length > 0 ? projectId.trim() : null
  if (next === activeProjectIdMemory) return
  activeProjectIdMemory = next
  writeStorage(PROJECT_STORAGE_KEY, next)
  for (const listener of projectListeners) listener(next)
}

/** A JWT (`eyJ...`), project API key (`om_live_...`) or session token (`om_sess_...`). */
export function getAuthToken(): string | null {
  return authTokenMemory
}

export function setAuthTokenSync(token: string | null): void {
  authTokenMemory = token
  writeStorage(AUTH_TOKEN_STORAGE_KEY, token)
}

export function setAuthTokenGetter(getter: (() => Promise<string | null>) | null): void {
  authTokenGetter = getter
  for (const listener of authListeners) listener()
}

export function subscribeAuthToken(listener: () => void): () => void {
  authListeners.add(listener)
  return () => authListeners.delete(listener)
}

export async function resolveAuthToken(): Promise<string | null> {
  if (authTokenGetter) {
    try {
      const token = await authTokenGetter()
      if (token) return token
    } catch {
      // A Clerk refresh failure falls through to a stored API key or session.
    }
  }
  return getAuthToken()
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
  const token = await resolveAuthToken()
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

export function issueAuthToken(input: {
  project_id?: string
  scopes?: ApiKeyScope[]
  ttl_ms?: number
}): Promise<IssueTokenResponse> {
  return cpFetch<IssueTokenResponse>("/auth/token", {
    method: "POST",
    body: JSON.stringify(input),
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
  authKind: AuthKind | null
  boundProjectId: string | null
  scopes: ApiKeyScope[]
  authRequired: boolean
  /** Auth is required and no credential is active, so no project data is reachable. */
  needsAuth: boolean
  loading: boolean
  error: string | null
  selectProject: (projectId: string) => void
  refresh: () => Promise<void>
  applyAuthSession: (auth: AuthResponse) => Promise<void>
  applyRawAuthToken: (token: string) => Promise<void>
  signOut: () => Promise<void>
}

async function fetchAuthMeClearingRejectedToken(): Promise<MeResponse> {
  try {
    return await fetchAuthMe()
  } catch (err) {
    if (!(err instanceof ControlPlaneApiError) || err.status !== 401 || !getAuthToken()) throw err
    setAuthTokenSync(null)
    return fetchAuthMe()
  }
}

const ProjectContext = createContext<ProjectContextValue | null>(null)

export function ProjectProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient()
  const [projects, setProjects] = useState<ControlPlaneProject[]>([])
  const [activeProjectId, setActiveProjectId] = useState<string | null>(() => getActiveProjectId())
  const [defaultProjectId, setDefaultProjectId] = useState<string | null>(null)
  const [user, setUser] = useState<ControlPlaneUser | null>(null)
  const [authKind, setAuthKind] = useState<AuthKind | null>(null)
  const [boundProjectId, setBoundProjectId] = useState<string | null>(null)
  const [scopes, setScopes] = useState<ApiKeyScope[]>([])
  const [authRequired, setAuthRequired] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const fetchAndSync = useCallback(async () => {
    const me = await fetchAuthMeClearingRejectedToken()
    setUser(me.user)
    setAuthKind(me.auth_kind)
    setBoundProjectId(me.project_id)
    setScopes(me.scopes)
    setAuthRequired(me.auth_required)
    setDefaultProjectId(me.default_project_id)

    if (me.auth_required && !me.auth_kind) {
      setProjects([])
      return
    }

    const list = await fetchProjects()
    setProjects(list.projects)
    setDefaultProjectId(list.default_project_id || me.default_project_id)
    const current = getActiveProjectId()
    if (list.projects.length > 0 && !list.projects.some((p) => p.id === current)) {
      setActiveProjectIdSync(list.projects[0].id)
    }
    setActiveProjectId(getActiveProjectId())
  }, [])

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

  useEffect(() => subscribeActiveProjectId(setActiveProjectId), [])

  useEffect(() => subscribeAuthToken(() => void refresh()), [refresh])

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
      setAuthTokenSync(auth.jwt_token)
      setUser(auth.user)
      await refresh()
      void queryClient.invalidateQueries()
    },
    [queryClient, refresh],
  )

  const applyRawAuthToken = useCallback(
    async (raw: string) => {
      const token = raw.trim()
      if (!token) throw new Error("Token is empty")
      const previous = getAuthToken()
      setAuthTokenSync(token)
      try {
        await fetchAuthMe()
      } catch (err) {
        setAuthTokenSync(previous)
        throw err
      }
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
    setAuthTokenSync(null)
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
      authKind,
      boundProjectId,
      scopes,
      authRequired,
      needsAuth: authRequired && !authKind,
      loading,
      error,
      selectProject,
      refresh,
      applyAuthSession,
      applyRawAuthToken,
      signOut,
    }),
    [
      projects,
      activeProjectId,
      activeProject,
      defaultProjectId,
      user,
      authKind,
      boundProjectId,
      scopes,
      authRequired,
      loading,
      error,
      selectProject,
      refresh,
      applyAuthSession,
      applyRawAuthToken,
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
