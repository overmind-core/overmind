import { useEffect, useRef, useState } from "react";

import { useNavigate } from "@tanstack/react-router";
import { useReducedMotion } from "motion/react";

import { ConnectionBackground } from "@/components/connection-scene";
import { CreateProjectDialog } from "@/components/create-project";
import { ProjectRequiredEmptyState } from "@/components/project-required-empty-state";
import { HomeQuickstart } from "@/components/quickstart/home-quickstart";
import { type ComposerHandle, HomeComposer } from "./home-composer";

export interface HomeSearch {
  projectId?: string;
  /** A second Home chat's id; Home itself has none. */
  workspace?: string;
  createProject?: "new";
}

const ACTIONS = ["test", "train", "build", "experiment"] as const;

/** "Ready to …", typing through what an experiment does. Still while Home is not shown. */
function HomeHeading({ active }: { active: boolean }) {
  const reduce = useReducedMotion();
  const [typing, setTyping] = useState({ deleting: false, index: 0, length: 0 });
  const word = ACTIONS[typing.index];
  useEffect(() => {
    if (!active || reduce) return;
    const complete = typing.length === word.length;
    const delay = typing.deleting ? 65 : complete ? 1800 : 120;
    const timer = window.setTimeout(
      () =>
        setTyping((current) =>
          current.deleting
            ? current.length > 0
              ? { ...current, length: current.length - 1 }
              : { deleting: false, index: (current.index + 1) % ACTIONS.length, length: 0 }
            : complete
              ? { ...current, deleting: true }
              : { ...current, length: current.length + 1 }
        ),
      delay
    );
    return () => window.clearTimeout(timer);
  }, [active, reduce, typing, word]);
  const shown = reduce ? ACTIONS[0] : word;
  return (
    <h1
      aria-label={`Ready to ${shown}`}
      className="workspace-home-heading shrink-0 text-center whitespace-nowrap"
    >
      <span aria-hidden="true">
        Ready to{" "}
        <span className="inline-block whitespace-pre">
          {reduce ? shown : word.slice(0, typing.length)}
          {!reduce && <span className="home-typing-cursor" data-active={active} />}
        </span>
      </span>
    </h1>
  );
}

/** Home: one composer that starts an experiment, and the project's next setup step. Each
 *  Home chat stays mounted while another tab shows, so its draft is kept. */
export function HomeWorkspace({ search, active }: { search: HomeSearch; active: boolean }) {
  const navigate = useNavigate();
  const composer = useRef<ComposerHandle>(null);
  const isActive = useRef(active);
  isActive.current = active;
  const { projectId, createProject } = search;
  return (
    <div className="workspace-home relative isolate flex min-h-0 flex-1 flex-col overflow-hidden">
      <ConnectionBackground />
      <CreateProjectDialog
        onOpenChange={(open) => {
          if (!open) void navigate({ search: { ...search, createProject: undefined }, to: "/" });
        }}
        open={active && createProject === "new"}
      />
      {!projectId ? (
        <div className="relative flex flex-1 p-6">
          <ProjectRequiredEmptyState />
        </div>
      ) : (
        <div className="relative flex min-h-0 flex-1 flex-col items-center justify-center-safe gap-7 overflow-y-auto scroll-fade-y px-5 py-10">
          <HomeHeading active={active} />
          <div className="w-full max-w-3xl shrink-0 space-y-4">
            <HomeComposer
              key={projectId}
              onStarted={(experimentId) => {
                // A start that ends after the user left this Home chat moves nobody.
                if (isActive.current)
                  void navigate({
                    params: { experimentId },
                    search: { projectId, workspaceTab: `/experiments:${experimentId}` },
                    to: "/experiments/$experimentId",
                  });
              }}
              projectId={projectId}
              ref={composer}
            />
            {active && (
              <HomeQuickstart
                onPrompt={(draft) => composer.current?.compose(draft)}
                projectId={projectId}
              />
            )}
          </div>
        </div>
      )}
    </div>
  );
}
