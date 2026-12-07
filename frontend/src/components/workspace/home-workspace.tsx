import { useEffect, useRef, useState } from "react";

import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { useReducedMotion } from "motion/react";

import { AssistantComposer, type ComposerHandle } from "@/components/assistant/assistant-composer";
import { ConnectionBackground } from "@/components/connection-scene";
import { CreateProjectDialog } from "@/components/create-project";
import { WorkshopLanding } from "@/components/datasets/workshop-landing";
import { ProjectRequiredEmptyState } from "@/components/project-required-empty-state";
import { HomeQuickstart } from "@/components/quickstart/home-quickstart";
import { PageHeader } from "@/components/ui/page-header";
import { ExperimentsTable } from "@/components/workspace/experiments-table";
import { useProjectDatasetsQuery } from "@/hooks/use-datasets";
import { datasetWorkspaces } from "@/lib/dataset-workspaces";

interface HomeSearch {
  projectId?: string;
  workspace?: string;
  experiment?: string;
  createProject?: "new";
}
export function HomeWorkspace({ search, active }: { search: HomeSearch; active: boolean }) {
  const navigate = useNavigate();
  const client = useQueryClient();
  const composer = useRef<ComposerHandle>(null);
  const isActive = useRef(active);
  isActive.current = active;
  const { projectId, createProject } = search;
  const [tableFocused, setTableFocused] = useState(false);
  const [composerKey, setComposerKey] = useState(0);
  const [selected, setSelected] = useState<string[]>([]);
  const query = useProjectDatasetsQuery(projectId, active);
  const datasets = datasetWorkspaces(query.data ?? []);
  return (
    <div className="workspace-home relative isolate flex min-h-0 flex-1 flex-col overflow-hidden p-4 md:p-6">
      <CreateProjectDialog
        onOpenChange={(open) => {
          if (!open) void navigate({ search: { ...search, createProject: undefined }, to: "/" });
        }}
        open={createProject === "new"}
      />
      {!projectId ? (
        <div className="relative flex flex-1 p-6">
          <ConnectionBackground />
          <ProjectRequiredEmptyState />
        </div>
      ) : (
        <WorkshopLanding
          collection="Experiments"
          composer={
            <div className="space-y-4">
              <AssistantComposer
                datasets={datasets.filter((d) => selected.includes(d.id))}
                key={`${projectId}:${composerKey}`}
                onAddDataset={(dataset) =>
                  setSelected((old) => (old.includes(dataset.id) ? old : [...old, dataset.id]))
                }
                onRemoveDataset={(id) => setSelected((old) => old.filter((value) => value !== id))}
                onStarted={(experimentId) => {
                  void client.invalidateQueries({ queryKey: ["research-experiments", projectId] });
                  setSelected([]);
                  setComposerKey((key) => key + 1);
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
                  key={`quickstart:${projectId}`}
                  onPrompt={(draft) => {
                    if (draft.datasetId) setSelected([draft.datasetId]);
                    composer.current?.compose(draft);
                  }}
                  projectId={projectId}
                />
              )}
            </div>
          }
          focused={tableFocused}
          heading={<HomeHeading active={active && !tableFocused} />}
          label="New experiment"
          onFocusChange={setTableFocused}
          title="Ready to experiment"
        >
          <ExperimentsTable active={active} key={projectId} projectId={projectId} />
        </WorkshopLanding>
      )}
    </div>
  );
}
const HOME_ACTIONS = ["test", "train", "build", "experiment"] as const;

function HomeHeading({ active }: { active: boolean }) {
  const reduce = useReducedMotion();
  const [typing, setTyping] = useState({ deleting: false, index: 0, length: 0 });
  const word = HOME_ACTIONS[typing.index];
  useEffect(() => {
    if (!active || reduce) return;
    const complete = typing.length === word.length;
    const delay = typing.deleting ? 65 : complete ? 1800 : 120;
    const timer = window.setTimeout(() => {
      setTyping((current) => {
        if (current.deleting) {
          return current.length > 0
            ? { ...current, length: current.length - 1 }
            : { deleting: false, index: (current.index + 1) % HOME_ACTIONS.length, length: 0 };
        }
        return complete
          ? { ...current, deleting: true }
          : { ...current, length: current.length + 1 };
      });
    }, delay);
    return () => window.clearTimeout(timer);
  }, [active, reduce, typing, word]);
  return (
    <PageHeader
      className="workspace-home-heading shrink-0 justify-center text-center"
      title={
        <span
          aria-label={`Ready to ${reduce ? HOME_ACTIONS[0] : word}`}
          className="inline-block whitespace-nowrap"
        >
          <span aria-hidden="true">
            Ready to{" "}
            <span className="inline-block whitespace-pre">
              {reduce ? HOME_ACTIONS[0] : word.slice(0, typing.length)}
              {!reduce && <span className="home-typing-cursor" data-active={active} />}
            </span>
          </span>
        </span>
      }
    />
  );
}
