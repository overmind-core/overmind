import { CheckIcon, CopyIcon, KeyRoundIcon, LogOutIcon } from "lucide-react"
import { useState, type FormEvent } from "react"
import { useRouter, useRouterState } from "@tanstack/react-router"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  getActiveProjectId,
  issueAuthToken,
  loginUser,
  registerUser,
  useProject,
  type AuthKind,
} from "@/lib/controlplane"
import { pathForProject } from "@/lib/project-id"

const AUTH_KIND_LABEL: Record<AuthKind, string> = {
  clerk: "Clerk",
  jwt: "JWT",
  api_key: "API key",
  session: "Session",
}

function errorMessage(err: unknown, fallback: string): string {
  return err instanceof Error ? err.message : fallback
}

export function AccountPanel() {
  const {
    user,
    authKind,
    boundProjectId,
    scopes,
    activeProjectId,
    applyAuthSession,
    applyRawAuthToken,
    signOut,
  } = useProject()
  const router = useRouter()
  const pathname = useRouterState({ select: (state) => state.location.pathname })

  const [authMode, setAuthMode] = useState<"login" | "register">("login")
  const [email, setEmail] = useState("")
  const [password, setPassword] = useState("")
  const [displayName, setDisplayName] = useState("")
  const [rawToken, setRawToken] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)

  const goToActiveProject = () => {
    const projectId = getActiveProjectId()
    if (projectId) router.history.push(pathForProject(pathname, projectId))
  }

  const run = async (work: () => Promise<void>, fallback: string) => {
    setBusy(true)
    setError(null)
    try {
      await work()
    } catch (err) {
      setError(errorMessage(err, fallback))
    } finally {
      setBusy(false)
    }
  }

  const handlePasswordSubmit = (e: FormEvent) => {
    e.preventDefault()
    if (!email.trim() || !password) return
    void run(async () => {
      const res =
        authMode === "register"
          ? await registerUser({
              email: email.trim(),
              password,
              display_name: displayName.trim() || undefined,
            })
          : await loginUser({ email: email.trim(), password })
      await applyAuthSession(res)
      setPassword("")
      goToActiveProject()
    }, "Authentication failed")
  }

  const handleTokenSubmit = (e: FormEvent) => {
    e.preventDefault()
    void run(async () => {
      await applyRawAuthToken(rawToken)
      setRawToken("")
      goToActiveProject()
    }, "Token rejected")
  }

  const handleCopyJwt = () =>
    run(async () => {
      const res = await issueAuthToken({ project_id: activeProjectId ?? undefined })
      await navigator.clipboard.writeText(res.jwt_token)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    }, "Failed to mint JWT")

  if (authKind) {
    return (
      <div className="space-y-4 rounded-md border border-border/70 bg-card p-4">
        <div className="flex items-center gap-2">
          <span className="pixel-label text-xs text-muted-foreground">Signed In</span>
          <Badge variant="secondary">{AUTH_KIND_LABEL[authKind] ?? authKind}</Badge>
        </div>
        {user ? (
          <div className="space-y-1">
            <div className="text-sm font-medium text-foreground">{user.display_name}</div>
            <div className="text-xs text-muted-foreground">{user.email}</div>
            <div className="font-mono text-[11px] text-muted-foreground">{user.id}</div>
          </div>
        ) : null}
        {boundProjectId ? (
          <div className="text-xs text-muted-foreground">
            Project <span className="font-mono text-foreground">{boundProjectId}</span>
          </div>
        ) : null}
        <div className="text-xs text-muted-foreground">
          Scopes <span className="font-mono text-foreground">{scopes.join(", ") || "none"}</span>
        </div>
        {error ? <p className="text-xs text-destructive">{error}</p> : null}
        <div className="flex flex-wrap gap-2">
          {user ? (
            <Button type="button" variant="secondary" size="sm" disabled={busy} onClick={() => void handleCopyJwt()}>
              {copied ? <CheckIcon className="size-3.5 text-success" /> : <CopyIcon className="size-3.5" />}
              {copied ? "Copied" : "Copy JWT"}
            </Button>
          ) : null}
          <Button type="button" variant="secondary" size="sm" disabled={busy} onClick={() => void run(signOut, "Sign out failed")}>
            <LogOutIcon className="size-3.5" />
            Sign out
          </Button>
        </div>
      </div>
    )
  }

  return (
    <div className="space-y-4">
      <form
        onSubmit={handlePasswordSubmit}
        className="space-y-3 rounded-md border border-border/70 bg-card p-4"
      >
        <div className="flex items-center justify-between">
          <span className="pixel-label text-xs text-muted-foreground">
            {authMode === "login" ? "Sign In" : "Register Account"}
          </span>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 px-2 text-xs"
            onClick={() => {
              setAuthMode(authMode === "login" ? "register" : "login")
              setError(null)
            }}
          >
            {authMode === "login" ? "Create account" : "Have an account?"}
          </Button>
        </div>

        {authMode === "register" ? (
          <div className="space-y-1.5">
            <Label htmlFor="cp-auth-name">Display name</Label>
            <Input
              id="cp-auth-name"
              placeholder="Ada Lovelace"
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
            />
          </div>
        ) : null}

        <div className="space-y-1.5">
          <Label htmlFor="cp-auth-email">Email</Label>
          <Input
            id="cp-auth-email"
            type="email"
            placeholder="you@overmind.dev"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
          />
        </div>

        <div className="space-y-1.5">
          <Label htmlFor="cp-auth-password">Password</Label>
          <Input
            id="cp-auth-password"
            type="password"
            placeholder="Minimum 8 characters"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            minLength={8}
            required
          />
        </div>

        <Button type="submit" size="sm" disabled={busy}>
          {authMode === "login" ? "Sign in" : "Create account"}
        </Button>
      </form>

      <form
        onSubmit={handleTokenSubmit}
        className="space-y-3 rounded-md border border-border/70 bg-card p-4"
      >
        <div className="pixel-label text-xs text-muted-foreground">Use API Key or JWT</div>
        <div className="space-y-1.5">
          <Label htmlFor="cp-auth-token">Token</Label>
          <Input
            id="cp-auth-token"
            type="password"
            autoComplete="off"
            placeholder="om_live_… or eyJ…"
            value={rawToken}
            onChange={(e) => setRawToken(e.target.value)}
            required
          />
        </div>
        <Button type="submit" size="sm" disabled={busy || !rawToken.trim()}>
          <KeyRoundIcon className="size-3.5" />
          Use token
        </Button>
      </form>

      {error ? <p className="text-xs text-destructive">{error}</p> : null}
    </div>
  )
}

export function SignInRequired() {
  return (
    <div className="max-w-md space-y-3 p-6">
      <p className="prose-body text-sm text-muted-foreground">Authentication required.</p>
      <AccountPanel />
    </div>
  )
}
