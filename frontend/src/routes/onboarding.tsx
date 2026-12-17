import { useCallback, useEffect, useRef, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { createFileRoute, Navigate, redirect } from "@tanstack/react-router";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { z } from "zod";

import api from "@/client";
import { ConnectionBackground } from "@/components/connection-scene";
import { CodingAgentDemo } from "@/components/onboarding/coding-agent-demo";
import { IntegrationDemo } from "@/components/onboarding/integration-demo";
import { IntegrationsSetup } from "@/components/onboarding/integrations-setup";
import { McpSetup } from "@/components/onboarding/mcp-setup";
import styles from "@/components/onboarding/primitives.module.css";
import { CliInstall, SetupPath, TerminalDemo } from "@/components/onboarding/setup-path";
import {
  TraceListener,
  TracingDemo,
  TracingSetup,
  useTraceListener,
} from "@/components/onboarding/tracing-setup";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { PageHeader } from "@/components/ui/page-header";
import { Progress } from "@/components/ui/progress";
import { LoadingState } from "@/components/ui/spinner";
import { useAuthContext } from "@/contexts/auth-context";
import { setStoredProjectId } from "@/hooks/use-project-search-sync";
import { useProjectsList } from "@/hooks/use-projects";
import { useOnboardingStatus } from "@/hooks/use-query";
import type { UserMe } from "@/openapi";

const stages = ["start", "cli", "integrations", "mcp", "tracing"] as const;
type Stage = (typeof stages)[number];
const headings = {
  cli: {
    description: "Run this command in a terminal with Python 3.10 or later.",
    title: "Install the Overmind CLI",
  },
  integrations: {
    description: "Connect the tools you use to Overmind.",
    title: "Connect your stack",
  },
  mcp: {
    description: "Set up Overmind MCP in your coding agent.",
    title: "Connect your coding agent",
  },
  tracing: { description: "Send traces from your app to Overmind.", title: "Set up tracing" },
};

export const Route = createFileRoute("/onboarding")({
  beforeLoad: ({ context, location }) => {
    if (!context.auth.isLoaded || context.auth.isSignedIn) return;
    throw redirect({ replace: true, search: { next: location.href }, to: "/login" });
  },
  component: OnboardingPage,
  validateSearch: z.object({
    integration: z.enum(["slack", "huggingface"]).optional(),
    path: z.literal("cli").optional().catch(undefined),
    projectId: z.string().optional(),
    step: z.enum(stages).optional().catch(undefined),
  }),
});

function OnboardingPage() {
  const auth = useAuthContext();
  if (!auth.isLoaded || !auth.isSignedIn)
    return <LoadingState fullPage label="Loading onboarding" />;
  if (auth.isGuest) return <Navigate replace to="/login" />;
  return <OnboardingFlow />;
}

function OnboardingFlow() {
  const search = Route.useSearch();
  const reducedMotion = useReducedMotion();
  const [demo, setDemo] = useState({
    integration: search.integration === "huggingface" ? "huggingface" : "langfuse",
    replay: 0,
  });
  const preview = useCallback(
    (integration: string) => setDemo((current) => ({ integration, replay: current.replay + 1 })),
    []
  );
  const navigate = Route.useNavigate();
  const qc = useQueryClient();
  const me = useOnboardingStatus();
  const record = useQuery({
    queryFn: () => api.auth.authOnboardingRetrieve(),
    queryKey: ["onboarding"],
  });
  const projects = useProjectsList();
  const project =
    projects.data?.projects.find((p) => p.projectId === search.projectId) ??
    projects.data?.projects[0];
  const projectId = project?.projectId ?? "";
  const savedStep =
    record.data?.step === "agent" ? "mcp" : stages.find((value) => value === record.data?.step);
  const step =
    search.step ??
    (search.integration ? "integrations" : undefined) ??
    (me.data?.hasCompletedOnboarding ? "start" : savedStep) ??
    "start";
  const listener = useTraceListener(step === "tracing" ? projectId : "");
  const cli = step === "cli" || search.path === "cli";
  const steps: readonly Stage[] = cli ? stages : stages.filter((item) => item !== "cli");
  const index = steps.indexOf(step);
  const [projectOpen, setProjectOpen] = useState(false);
  const [projectName, setProjectName] = useState("");
  const heading = useRef<HTMLElement>(null);
  // biome-ignore lint/correctness/useExhaustiveDependencies: focus follows the current step
  useEffect(() => {
    heading.current?.focus({ preventScroll: true });
  }, [step]);
  const move = useMutation({
    mutationFn: async (next: Stage | "done") => {
      const updated = await api.auth.authOnboardingPartialUpdate({
        patchedUserOnboardingRequest: {
          status: next === "done" || me.data?.hasCompletedOnboarding ? "completed" : "in_progress",
          step: next === "done" ? "tracing" : next,
        },
      });
      qc.setQueryData(["onboarding"], updated);
      if (next === "done") {
        qc.setQueryData<UserMe>(["auth-me"], (current) =>
          current ? { ...current, hasCompletedOnboarding: true } : current
        );
        void qc.invalidateQueries({ queryKey: ["auth-me"] });
        await navigate({ search: { projectId: projectId || undefined }, to: "/" });
      } else {
        await navigate({
          search: {
            path: next !== "start" && (cli || next === "cli") ? "cli" : undefined,
            projectId: projectId || undefined,
            step: next,
          },
          to: "/onboarding",
        });
      }
    },
  });
  const createProject = useMutation({
    mutationFn: async () => {
      // Membership counts as onboarded unless setup is explicitly in progress.
      if (!me.data?.hasCompletedOnboarding)
        await api.auth.authOnboardingPartialUpdate({
          patchedUserOnboardingRequest: { status: "in_progress", step },
        });
      return api.projects.projectsCreate({
        projectRequest: { name: projectName.trim(), slug: `project-${crypto.randomUUID()}` },
      });
    },
    onSuccess: async (project) => {
      await qc.invalidateQueries({ queryKey: ["projects"] });
      setStoredProjectId(project.id);
      await navigate({ replace: true, search: { path: search.path, projectId: project.id, step } });
      setProjectOpen(false);
      setProjectName("");
    },
  });
  const advance = () => move.mutate(index === steps.length - 1 ? "done" : steps[index + 1]);
  const unavailable =
    move.isPending || me.isPending || record.isPending || me.isError || record.isError;
  const feedback = (
    <>
      {move.isError && (
        <Alert variant="destructive">Could not save setup progress. Try again.</Alert>
      )}
      {(me.isError || record.isError) && (
        <Alert variant="destructive">
          Could not load onboarding.{" "}
          <Button
            onClick={() => {
              void me.refetch();
              void record.refetch();
            }}
            size="sm"
            variant="secondary"
          >
            Retry
          </Button>
        </Alert>
      )}
    </>
  );
  if (step === "start") {
    return (
      <main className={styles.page}>
        <ConnectionBackground className="fixed" />
        <section
          aria-label="Onboarding"
          className={`${styles.theme} ${styles.pathPanel}`}
          ref={heading}
          tabIndex={-1}
        >
          <SetupPath disabled={unavailable} onChoose={(next) => move.mutate(next)} />
          {feedback}
        </section>
      </main>
    );
  }
  return (
    <main className={styles.page}>
      <ConnectionBackground className="fixed" />
      <div
        className={`${styles.theme} ${styles.split} ${step === "cli" ? styles.cliStep : step === "tracing" ? styles.traceStep : ""}`}
      >
        <div className={styles.previewStage}>
          <AnimatePresence initial={false}>
            <motion.div
              animate={{ opacity: 1 }}
              className={styles.previewLayer}
              exit={{ opacity: 0 }}
              initial={{ opacity: 0 }}
              key={step}
              transition={{ duration: reducedMotion ? 0 : 0.2, ease: "easeOut" }}
            >
              {step === "integrations" ? (
                <IntegrationDemo {...demo} />
              ) : step === "cli" ? (
                <TerminalDemo />
              ) : step === "tracing" ? (
                <TracingDemo rows={listener.data?.results} />
              ) : (
                <CodingAgentDemo />
              )}
            </motion.div>
          </AnimatePresence>
        </div>
        <section aria-label="Onboarding" className={`${styles.theme} ${styles.panel}`}>
          <div
            className={`${styles.stepContent} ${step !== "integrations" ? styles.centeredStep : ""}`}
            key={step}
          >
            <header className="outline-none" ref={heading} tabIndex={-1}>
              <PageHeader className={styles.heading} {...headings[step]} />
            </header>
            {me.isPending || record.isPending ? (
              <LoadingState label="Loading setup" />
            ) : me.isError || record.isError ? (
              feedback
            ) : (
              <>
                {step === "cli" && <CliInstall />}
                {(step === "integrations" || step === "tracing") &&
                  (projects.isError ? (
                    <Alert variant="destructive">
                      Could not load projects.{" "}
                      <Button onClick={() => void projects.refetch()} size="sm" variant="secondary">
                        Retry
                      </Button>
                    </Alert>
                  ) : projects.isPending ? (
                    <LoadingState label="Loading projects" />
                  ) : step === "tracing" ? (
                    projectId ? (
                      <TracingSetup projectId={projectId} />
                    ) : (
                      <Button className="self-start" onClick={() => setProjectOpen(true)} size="sm">
                        Create project
                      </Button>
                    )
                  ) : (
                    <IntegrationsSetup
                      onPreview={preview}
                      onRequireProject={() => setProjectOpen(true)}
                      projectId={projectId}
                    />
                  ))}
                {step === "mcp" && <McpSetup projectId={projectId || undefined} />}
                {feedback}
              </>
            )}
          </div>
          {step === "tracing" && project && (
            <TraceListener listener={listener} projectName={project.name} />
          )}
          <nav aria-label="Onboarding navigation" className={styles.footer}>
            <Button
              className="text-auth-text-label no-underline hover:text-auth-text hover:no-underline"
              disabled={index === 0 || unavailable}
              onClick={() => move.mutate(steps[index - 1])}
              size="sm"
              variant="link"
            >
              <Icon.back />
              Back
            </Button>

            <Progress
              label={`Onboarding step ${index + 1} of ${steps.length}`}
              percent={((index + 1) / steps.length) * 100}
            />
            <Button
              className={styles.skip}
              disabled={unavailable}
              onClick={advance}
              size="sm"
              variant="link"
            >
              {index === steps.length - 1 ? "Finish" : step === "cli" ? "Continue" : "Skip"}
              <Icon.forward />
            </Button>
          </nav>
        </section>
      </div>
      <Dialog onOpenChange={setProjectOpen} open={projectOpen}>
        <DialogContent className={styles.theme} size="sm">
          <DialogHeader>
            <DialogTitle>New project</DialogTitle>
          </DialogHeader>
          <DialogBody>
            <form
              className="space-y-4"
              onSubmit={(event) => {
                event.preventDefault();
                if (projectName.trim()) createProject.mutate();
              }}
            >
              <div className="space-y-2">
                <Label htmlFor="onboarding-project-name">Project name</Label>
                <Input
                  id="onboarding-project-name"
                  onChange={(event) => setProjectName(event.target.value)}
                  required
                  value={projectName}
                />
              </div>
              {createProject.isError && (
                <Alert variant="destructive">Could not create project. Try again.</Alert>
              )}
              <Button disabled={!projectName.trim() || createProject.isPending} type="submit">
                {createProject.isPending ? "Creating…" : "Create project"}
              </Button>
            </form>
          </DialogBody>
        </DialogContent>
      </Dialog>
    </main>
  );
}
