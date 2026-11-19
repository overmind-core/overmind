import { useEffect, useRef, useState } from "react";

import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "@tanstack/react-router";
import { motion, useReducedMotion } from "motion/react";

import apiClient from "@/client";
import { AssistantComposer } from "@/components/assistant/assistant-composer";
import { ConnectionBackground } from "@/components/connection-scene";
import { CreateProjectDialog } from "@/components/create-project";
import { ProjectRequiredEmptyState } from "@/components/project-required-empty-state";
import { ExperimentAgent } from "@/components/research/agent";
import type { ExperimentRecord } from "@/components/research/document";
import { Alert } from "@/components/ui/alert";
import { PageHeader } from "@/components/ui/page-header";
import { LoadingState } from "@/components/ui/spinner";
import { useProjectDatasetsQuery } from "@/hooks/use-datasets";
import { datasetWorkspaces } from "@/lib/dataset-workspaces";
import { errorMessage } from "@/lib/notify";

interface HomeSearch {
  projectId?: string;
  workspace?: string;
  experiment?: string;
  createProject?: "new";
}
export function HomeWorkspace({ search, active }: { search: HomeSearch; active: boolean }) {
  const navigate = useNavigate();
  const isActive = useRef(active);
  isActive.current = active;
  const { projectId, createProject } = search;
  const [experiment, setExperiment] = useState(search.experiment);
  const [selected, setSelected] = useState<string[]>([]);
  const query = useProjectDatasetsQuery(projectId);
  const datasets = datasetWorkspaces(query.data ?? []);
  return (
    <div className="workspace-home relative isolate flex min-h-0 flex-1 flex-col overflow-hidden">
      <ConnectionBackground />
      <CreateProjectDialog
        onOpenChange={(open) => {
          if (!open) void navigate({ search: { ...search, createProject: undefined }, to: "/" });
        }}
        open={createProject === "new"}
      />
      {!projectId ? (
        <div className="relative flex flex-1 p-6">
          <ProjectRequiredEmptyState />
        </div>
      ) : experiment ? (
        <HomeConversation experimentId={experiment} key={experiment} projectId={projectId} />
      ) : (
        <div className="relative flex min-h-0 flex-1 flex-col items-center justify-center gap-7 overflow-y-auto px-5 py-10">
          <HomeHeading active={active} />
          <div className="w-full max-w-3xl space-y-3">
            <AssistantComposer
              datasets={datasets.filter((d) => selected.includes(d.id))}
              key={projectId}
              onAddDataset={(dataset) =>
                setSelected((old) => (old.includes(dataset.id) ? old : [...old, dataset.id]))
              }
              onRemoveDataset={(id) => setSelected((old) => old.filter((value) => value !== id))}
              onStarted={(experimentId) => {
                setExperiment(experimentId);
                if (isActive.current)
                  void navigate({ search: { ...search, experiment: experimentId }, to: "/" });
              }}
              projectId={projectId}
            />
          </div>
        </div>
      )}
    </div>
  );
}
function HomeConversation({
  projectId,
  experimentId,
}: {
  projectId: string;
  experimentId: string;
}) {
  const navigate = useNavigate();
  const query = useQuery({
    queryFn: () => apiClient.researchExperiments.researchExperimentsRetrieve({ id: experimentId }),
    queryKey: ["research-experiment", experimentId],
    refetchInterval: 4000,
  });
  if (!query.data)
    return query.error ? (
      <Alert variant="destructive">{errorMessage(query.error)}</Alert>
    ) : (
      <LoadingState fullPage label="Loading experiment" />
    );
  if (query.data.project !== projectId)
    return <Alert variant="destructive">This experiment belongs to another project.</Alert>;
  const record = query.data.record as unknown as ExperimentRecord;
  return (
    <div className="relative flex min-h-0 flex-1 flex-col p-4">
      <ExperimentAgent
        beforeSend={async () => record.version}
        connectionError={query.error}
        fullScreen
        messages={query.data.messages}
        onSelect={() =>
          void navigate({
            params: { experimentId },
            search: { projectId },
            to: "/experiments/$experimentId",
          })
        }
        readOnly={false}
        record={record}
      />
    </div>
  );
}

const HOME_ACTIONS = ["Test", "Train", "Build", "Experiment"] as const;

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
      className="workspace-home-heading justify-center text-center"
      title={
        <motion.span
          aria-label={`Ready To ${reduce ? HOME_ACTIONS[0] : word}`}
          className="inline-block whitespace-nowrap"
          layout={reduce ? false : "position"}
          transition={{ layout: { damping: 30, stiffness: 220, type: "spring" } }}
        >
          <span aria-hidden="true">
            Ready To{" "}
            <span className="inline-block whitespace-pre">
              {reduce ? HOME_ACTIONS[0] : word.slice(0, typing.length)}
              {!reduce && <span className="home-typing-cursor" data-active={active} />}
            </span>
          </span>
        </motion.span>
      }
    />
  );
}
