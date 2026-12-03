import {
  CheckIcon,
  CopyIcon,
  DatabaseIcon,
  FolderKanbanIcon,
  KeyRoundIcon,
  PlusIcon,
  Settings2Icon,
  Trash2Icon,
  UserIcon,
} from "lucide-react"
import { useCallback, useState, type FormEvent } from "react"
import { useParams, useRouter, useRouterState } from "@tanstack/react-router"

import { AccountPanel } from "@/components/account-panel"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { ScrollArea } from "@/components/ui/scroll-area"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
  SheetTrigger,
} from "@/components/ui/sheet"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  apiBaseUrl,
  createProject,
  createProjectApiKey,
  deleteProject,
  fetchProjectApiKeys,
  revokeProjectApiKey,
  useProject,
  type ControlPlaneApiKey,
} from "@/lib/controlplane"

function shortUlid(id: string): string {
  return id.length > 8 ? id.slice(-6) : id
}

function formatTimestamp(ms: number | null): string {
  if (!ms) return "never"
  return new Date(ms).toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
  })
}

export function ProjectSwitcher() {
  const {
    projects,
    activeProjectId,
    defaultProjectId,
    loading,
    selectProject,
    refresh,
  } = useProject()
  const router = useRouter()
  const params = useParams({ strict: false })
  const pathname = useRouterState({ select: (state) => state.location.pathname })
  const searchStr = useRouterState({ select: (state) => state.location.searchStr })
  const hash = useRouterState({ select: (state) => state.location.hash })
  const urlProjectId = typeof params.projectId === "string" ? params.projectId : null
  const currentId = urlProjectId ?? activeProjectId
  const currentProject = projects.find((project) => project.id === currentId) ?? null
  const listed = Boolean(currentId && projects.some((project) => project.id === currentId))

  const goToProject = (nextId: string) => {
    if (!nextId || nextId === currentId) return
    selectProject(nextId)
    const hashSuffix = hash ? `#${hash}` : ""
    const nextPath = urlProjectId
      ? pathname.replace(/^\/[^/]+/, `/${nextId}`)
      : `/${nextId}${pathname === "/" ? "" : pathname}`
    router.history.push(`${nextPath}${searchStr}${hashSuffix}`)
  }

  const [open, setOpen] = useState(false)
  const [activeTab, setActiveTab] = useState("projects")

  // Projects tab state
  const [newProjectName, setNewProjectName] = useState("")
  const [newProjectSlug, setNewProjectSlug] = useState("")
  const [projectBusy, setProjectBusy] = useState(false)
  const [projectError, setProjectError] = useState<string | null>(null)

  // API Keys tab state
  const [apiKeys, setApiKeys] = useState<ControlPlaneApiKey[]>([])
  const [keysLoading, setKeysLoading] = useState(false)
  const [keysError, setKeysError] = useState<string | null>(null)
  const [newKeyName, setNewKeyName] = useState("")
  const [createdRawKey, setCreatedRawKey] = useState<string | null>(null)
  const [copiedField, setCopiedField] = useState<"key" | "curl" | null>(null)

  const loadApiKeys = useCallback(async (projectId: string | null) => {
    if (!projectId) {
      setApiKeys([])
      return
    }
    setKeysLoading(true)
    setKeysError(null)
    try {
      const res = await fetchProjectApiKeys(projectId)
      setApiKeys(res.api_keys)
    } catch (err) {
      setKeysError(err instanceof Error ? err.message : "Failed to load API keys")
    } finally {
      setKeysLoading(false)
    }
  }, [])

  const handleCopy = async (text: string, field: "key" | "curl") => {
    try {
      await navigator.clipboard.writeText(text)
      setCopiedField(field)
      window.setTimeout(() => setCopiedField(null), 1800)
    } catch {
      // Clipboard may be blocked outside secure contexts.
    }
  }

  const handleCreateProject = async (e: FormEvent) => {
    e.preventDefault()
    if (!newProjectName.trim()) return
    setProjectBusy(true)
    setProjectError(null)
    try {
      const res = await createProject({
        name: newProjectName.trim(),
        slug: newProjectSlug.trim() || undefined,
      })
      setNewProjectName("")
      setNewProjectSlug("")
      await refresh()
      goToProject(res.project.id)
    } catch (err) {
      setProjectError(err instanceof Error ? err.message : "Failed to create project")
    } finally {
      setProjectBusy(false)
    }
  }

  const handleDeleteProject = async (projectId: string) => {
    setProjectBusy(true)
    setProjectError(null)
    try {
      await deleteProject(projectId)
      await refresh()
    } catch (err) {
      setProjectError(err instanceof Error ? err.message : "Failed to delete project")
    } finally {
      setProjectBusy(false)
    }
  }

  const handleCreateApiKey = async (e: FormEvent) => {
    e.preventDefault()
    if (!currentId || !newKeyName.trim()) return
    setKeysLoading(true)
    setKeysError(null)
    try {
      const res = await createProjectApiKey(currentId, {
        name: newKeyName.trim(),
        scopes: ["ingest", "read"],
      })
      setCreatedRawKey(res.raw_key)
      setNewKeyName("")
      await loadApiKeys(currentId)
    } catch (err) {
      setKeysError(err instanceof Error ? err.message : "Failed to create API key")
    } finally {
      setKeysLoading(false)
    }
  }

  const handleRevokeApiKey = async (keyId: string) => {
    if (!currentId) return
    setKeysLoading(true)
    setKeysError(null)
    try {
      await revokeProjectApiKey(currentId, keyId)
      await loadApiKeys(currentId)
    } catch (err) {
      setKeysError(err instanceof Error ? err.message : "Failed to revoke API key")
    } finally {
      setKeysLoading(false)
    }
  }

  const ingestCurlSnippet = createdRawKey
    ? [
        `curl -X POST "${apiBaseUrl()}/v1/traces" \\`,
        `  -H "Content-Type: application/json" \\`,
        `  -H "Authorization: Bearer ${createdRawKey}" \\`,
        `  -d '{"resourceSpans":[{"resource":{"attributes":[{"key":"service.name","value":{"stringValue":"my-agent"}}]},"scopeSpans":[{"spans":[{"traceId":"0af7651916cd43dd8448eb211c80319c","spanId":"b7ad6b7169203331","name":"agent.run","kind":1,"startTimeUnixNano":"1730000000000000000","endTimeUnixNano":"1730000000500000000","status":{"code":1}}]}]}]}'`,
      ].join("\n")
    : ""

  return (
    <div className="ml-auto flex items-center gap-2">
      <Select
        value={listed ? currentId ?? undefined : undefined}
        onValueChange={(value) => {
          setCreatedRawKey(null)
          goToProject(value)
          if (open && activeTab === "keys") {
            void loadApiKeys(value)
          }
        }}
        disabled={loading || projects.length === 0}
      >
        <SelectTrigger
          size="sm"
          aria-label="Active project"
          className="h-8 min-w-[190px] max-w-[260px] border border-sidebar-border bg-card text-foreground hover:bg-wash-subtle"
        >
          <FolderKanbanIcon className="size-3.5 text-muted-foreground" />
          <SelectValue
            placeholder={
              loading ? "Loading..." : currentId && !listed ? `Unknown · ${shortUlid(currentId)}` : "Select project"
            }
          >
            {currentProject ? (
              <span className="flex items-center gap-1.5 truncate">
                <span className="truncate font-medium">{currentProject.name}</span>
                <span className="font-mono text-[11px] text-muted-foreground">
                  · {shortUlid(currentProject.id)}
                </span>
              </span>
            ) : null}
          </SelectValue>
        </SelectTrigger>
        <SelectContent position="popper" align="end">
          {projects.map((proj) => (
            <SelectItem key={proj.id} value={proj.id}>
              <span className="flex items-center gap-2">
                <span>{proj.name}</span>
                <span className="font-mono text-xs text-muted-foreground">
                  {shortUlid(proj.id)}
                </span>
              </span>
            </SelectItem>
          ))}
        </SelectContent>
      </Select>

      <Sheet
        open={open}
        onOpenChange={(next) => {
          setOpen(next)
          if (!next) {
            setCreatedRawKey(null)
          } else if (activeTab === "keys") {
            void loadApiKeys(currentId)
          }
        }}
      >
        <SheetTrigger asChild>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-8 gap-1.5 border-sidebar-border bg-card text-foreground hover:bg-wash-subtle"
          >
            <Settings2Icon className="size-3.5 text-muted-foreground" />
            <span>Manage</span>
          </Button>
        </SheetTrigger>

        <SheetContent side="right" className="w-full gap-0 p-0 sm:max-w-lg">
          <SheetHeader className="border-b border-border/70 bg-card px-5 py-4">
            <SheetTitle>Projects &amp; Access</SheetTitle>
            <SheetDescription>
              Isolated DuckDB projects, ingest API keys, and account sessions.
            </SheetDescription>
          </SheetHeader>

          <Tabs
            value={activeTab}
            onValueChange={(tab) => {
              setActiveTab(tab)
              setCreatedRawKey(null)
              if (tab === "keys") {
                void loadApiKeys(currentId)
              }
            }}
            className="flex min-h-0 flex-1 flex-col"
          >
            <div className="border-b border-border/70 bg-wash-subtle px-5 py-2.5">
              <TabsList className="w-full">
                <TabsTrigger value="projects" className="flex-1 gap-1.5">
                  <DatabaseIcon className="size-3.5" />
                  Projects
                </TabsTrigger>
                <TabsTrigger value="keys" className="flex-1 gap-1.5">
                  <KeyRoundIcon className="size-3.5" />
                  API Keys
                </TabsTrigger>
                <TabsTrigger value="account" className="flex-1 gap-1.5">
                  <UserIcon className="size-3.5" />
                  Account
                </TabsTrigger>
              </TabsList>
            </div>

            <ScrollArea className="min-h-0 flex-1">
              <TabsContent value="projects" className="space-y-4 p-5">
                <form
                  onSubmit={handleCreateProject}
                  className="space-y-3 rounded-md border border-border/70 bg-card p-4"
                >
                  <div className="pixel-label text-xs text-muted-foreground">New Project</div>
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <div className="space-y-1.5">
                      <Label htmlFor="cp-project-name">Name</Label>
                      <Input
                        id="cp-project-name"
                        placeholder="Support Agent"
                        value={newProjectName}
                        onChange={(e) => setNewProjectName(e.target.value)}
                        required
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="cp-project-slug">Slug (optional)</Label>
                      <Input
                        id="cp-project-slug"
                        placeholder="support-agent"
                        value={newProjectSlug}
                        onChange={(e) => setNewProjectSlug(e.target.value)}
                      />
                    </div>
                  </div>
                  {projectError ? (
                    <p className="text-xs text-destructive">{projectError}</p>
                  ) : null}
                  <Button type="submit" size="sm" disabled={projectBusy || !newProjectName.trim()}>
                    <PlusIcon className="size-3.5" />
                    Create project
                  </Button>
                </form>

                <div className="space-y-2">
                  <div className="flex items-center justify-between">
                    <span className="pixel-label text-xs text-muted-foreground">
                      Active Projects ({projects.length})
                    </span>
                  </div>
                  {projects.map((proj) => {
                    const isActive = proj.id === currentId
                    const isDefault = proj.id === defaultProjectId || proj.slug === "default"
                    return (
                      <div
                        key={proj.id}
                        className="flex items-start justify-between gap-3 rounded-md border border-border/70 bg-card p-3.5"
                      >
                        <div className="min-w-0 space-y-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="truncate text-sm font-medium text-foreground">
                              {proj.name}
                            </span>
                            {isActive ? <Badge variant="secondary">active</Badge> : null}
                            {isDefault ? <Badge variant="outline">default</Badge> : null}
                          </div>
                          <div className="font-mono text-xs text-muted-foreground">{proj.id}</div>
                          <div className="inline-flex items-center gap-1.5 rounded-sm border border-border/60 bg-wash-subtle px-2 py-0.5 font-mono text-[11px] text-muted-foreground">
                            <DatabaseIcon className="size-3" />
                            <span>{proj.id}.duckdb</span>
                          </div>
                        </div>
                        <div className="flex shrink-0 items-center gap-1.5">
                          {!isActive ? (
                            <Button
                              type="button"
                              size="sm"
                              variant="secondary"
                              onClick={() => goToProject(proj.id)}
                            >
                              Switch
                            </Button>
                          ) : null}
                          {!isDefault ? (
                            <Button
                              type="button"
                              size="icon-sm"
                              variant="ghost"
                              aria-label={`Delete ${proj.name}`}
                              disabled={projectBusy}
                              onClick={() => void handleDeleteProject(proj.id)}
                              className="text-muted-foreground hover:text-destructive"
                            >
                              <Trash2Icon className="size-3.5" />
                            </Button>
                          ) : null}
                        </div>
                      </div>
                    )
                  })}
                </div>
              </TabsContent>

              <TabsContent value="keys" className="space-y-4 p-5">
                {currentProject ? (
                  <div className="rounded-md border border-border/70 bg-wash-subtle px-3.5 py-2.5 text-xs text-muted-foreground">
                    Scoped to{" "}
                    <span className="font-medium text-foreground">{currentProject.name}</span>{" "}
                    <span className="font-mono">({currentProject.id})</span>
                  </div>
                ) : null}

                <form
                  onSubmit={handleCreateApiKey}
                  className="space-y-3 rounded-md border border-border/70 bg-card p-4"
                >
                  <div className="pixel-label text-xs text-muted-foreground">Create API Key</div>
                  <div className="flex items-end gap-2">
                    <div className="flex-1 space-y-1.5">
                      <Label htmlFor="cp-key-name">Key name</Label>
                      <Input
                        id="cp-key-name"
                        placeholder="production-ingest"
                        value={newKeyName}
                        onChange={(e) => setNewKeyName(e.target.value)}
                        disabled={!currentId}
                        required
                      />
                    </div>
                    <Button
                      type="submit"
                      size="sm"
                      disabled={keysLoading || !currentId || !newKeyName.trim()}
                    >
                      <PlusIcon className="size-3.5" />
                      Create
                    </Button>
                  </div>
                  {keysError ? <p className="text-xs text-destructive">{keysError}</p> : null}
                </form>

                {createdRawKey ? (
                  <div className="space-y-3 rounded-md border border-success/40 bg-success/10 p-4">
                    <div className="flex items-center justify-between gap-2">
                      <span className="pixel-label text-xs text-success">
                        Key Created — Shown Once
                      </span>
                      <Button
                        type="button"
                        size="sm"
                        variant="secondary"
                        onClick={() => void handleCopy(createdRawKey, "key")}
                        className="h-7 gap-1.5 px-2 text-xs"
                      >
                        {copiedField === "key" ? (
                          <CheckIcon className="size-3.5 text-success" />
                        ) : (
                          <CopyIcon className="size-3.5" />
                        )}
                        {copiedField === "key" ? "Copied" : "Copy key"}
                      </Button>
                    </div>
                    <pre className="overflow-x-auto rounded-sm border border-border/70 bg-code-surface p-2.5 font-mono text-xs text-code-fg">
                      {createdRawKey}
                    </pre>
                    <div className="space-y-1.5">
                      <div className="flex items-center justify-between">
                        <span className="pixel-label text-[11px] text-muted-foreground">
                          OTLP Ingest Snippet
                        </span>
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          onClick={() => void handleCopy(ingestCurlSnippet, "curl")}
                          className="h-6 gap-1 px-2 text-xs"
                        >
                          {copiedField === "curl" ? (
                            <CheckIcon className="size-3 text-success" />
                          ) : (
                            <CopyIcon className="size-3" />
                          )}
                          {copiedField === "curl" ? "Copied" : "Copy curl"}
                        </Button>
                      </div>
                      <pre className="overflow-x-auto rounded-sm border border-border/70 bg-code-surface p-2.5 font-mono text-[11px] leading-relaxed text-code-fg">
                        {ingestCurlSnippet}
                      </pre>
                    </div>
                  </div>
                ) : null}

                <div className="space-y-2">
                  <div className="pixel-label text-xs text-muted-foreground">
                    Project Keys ({apiKeys.length})
                  </div>
                  {apiKeys.length === 0 ? (
                    <div className="rounded-md border border-border/60 bg-card p-4 text-xs text-muted-foreground">
                      {keysLoading ? "Loading keys..." : "No API keys created for this project."}
                    </div>
                  ) : (
                    apiKeys.map((key) => {
                      const revoked = key.revoked_at_ms !== null
                      return (
                        <div
                          key={key.id}
                          className="flex items-center justify-between gap-3 rounded-md border border-border/70 bg-card p-3.5"
                        >
                          <div className="min-w-0 space-y-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <span className="truncate text-sm font-medium text-foreground">
                                {key.name}
                              </span>
                              {revoked ? (
                                <Badge variant="destructive">revoked</Badge>
                              ) : (
                                <Badge variant="secondary">active</Badge>
                              )}
                            </div>
                            <div className="font-mono text-xs text-muted-foreground">
                              {key.key_prefix}… · {key.scopes.join(", ")}
                            </div>
                            <div className="text-[11px] text-muted-foreground">
                              Created {formatTimestamp(key.created_at_ms)} · Last used{" "}
                              {formatTimestamp(key.last_used_at_ms)}
                            </div>
                          </div>
                          {!revoked ? (
                            <Button
                              type="button"
                              size="sm"
                              variant="ghost"
                              disabled={keysLoading}
                              onClick={() => void handleRevokeApiKey(key.id)}
                              className="text-muted-foreground hover:text-destructive"
                            >
                              Revoke
                            </Button>
                          ) : null}
                        </div>
                      )
                    })
                  )}
                </div>
              </TabsContent>

              <TabsContent value="account" className="space-y-4 p-5">
                <AccountPanel />
              </TabsContent>
            </ScrollArea>
          </Tabs>
        </SheetContent>
      </Sheet>
    </div>
  )
}
