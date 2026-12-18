import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { StageBlocks } from "@/components/ui/stage-blocks";
import { formatBytes } from "@/lib/formatters";
import { StatusBadge } from "@/lib/job-status";
import type { AgentAction } from "@/openapi";
import { FileCode } from "./file-code";
import { TerminalResult, type TerminalResultStatus } from "./terminal-result";

type FileEntry = { name?: string; path?: string; size?: number };

function files(value: unknown): FileEntry[] {
  return Array.isArray(value) ? value.filter((item) => item && typeof item === "object") : [];
}

function savedFiles(action: AgentAction) {
  if (action.operation !== "execute_workspace") return [];
  const outputs = files(action.result?.plan?.outputs);
  return files(action.result?.artifacts).flatMap((file) => {
    if (typeof file.name !== "string") return [];
    const path = outputs.find((output) => output.name === file.name)?.path;
    return [{ name: typeof path === "string" ? path : file.name, size: file.size }];
  });
}

function workspaceStatus(action: AgentAction): TerminalResultStatus {
  const state = action.result.native_execution?.state ?? action.state;
  if (state === "succeeded") return "success";
  if (state === "failed") return "failed";
  if (state === "cancelled") return "stopped";
  return state === "running" ? "running" : "pending";
}

export function WorkspaceFiles({ actions, open }: { actions: AgentAction[]; open: boolean }) {
  const last = [...actions]
    .reverse()
    .find((action) => action.operation === "execute_workspace" && action.result?.plan?.title);
  const saved = actions.flatMap(savedFiles);
  if (!saved.length && (open || !last)) return null;
  return (
    <div className="mt-1.5 flex flex-wrap items-center gap-1.5 pl-2 text-xs text-muted-foreground">
      {!open && last && typeof last.result.plan.title === "string" && (
        <div className="w-full min-w-0">
          <AgentWorkspaceOutput action={last} compact status={workspaceStatus(last)} />
        </div>
      )}
      {saved.length > 0 && <span>Saved</span>}
      {saved.map(({ name, size }, index) => (
        <span
          className="inline-flex min-w-0 items-center gap-1 rounded-xs bg-wash-raised px-1.5 py-1 motion-safe:animate-in motion-safe:fade-in"
          key={name + index}
        >
          <Icon.file aria-hidden className="size-3 shrink-0 text-success" />
          <span className="wrap-anywhere text-foreground">{name}</span>
          {typeof size === "number" && <span className="shrink-0">{formatBytes(size)}</span>}
        </span>
      ))}
    </div>
  );
}

// A workspace log can mix plain text with newline-delimited kernel messages.
function logText(output: string) {
  return output
    .split(/(?<=\n)/)
    .map((line) => {
      try {
        const { content } = JSON.parse(line);
        const text = content?.text ?? content?.data?.["text/plain"];
        if (typeof text === "string") return text;
        if (Array.isArray(content?.traceback)) return content.traceback.join("\n");
      } catch {
        return line;
      }
      return line;
    })
    .join("");
}

const WORKSPACE_STAGES = [
  ["preparing", "Preparing workspace"],
  ["provisioning", "Provisioning sandbox"],
  ["checking_runtime", "Checking Python environment"],
  ["staging", "Staging inputs"],
  ["submitting", "Submitting code"],
  ["executing", "Executing Python"],
  ["collecting", "Collecting output"],
  ["cleanup", "Closing workspace"],
] as const;

export function AgentWorkspaceOutput({
  action,
  compact = false,
  status,
}: {
  action: AgentAction;
  compact?: boolean;
  status: TerminalResultStatus;
}) {
  const result = action.result;
  if (action.operation === "inspect_agent_artifact" && typeof result.content?.text === "string") {
    const name = typeof result.name === "string" ? result.name : "Artifact";
    const language = name.endsWith(".py") ? "python" : name.endsWith(".json") ? "json" : "text";
    const partial = result.content.offset > 0 || result.content.next_offset != null;
    return (
      <FileCode
        language={language}
        source={result.content.text}
        title={partial ? `${name} · excerpt` : name}
      />
    );
  }
  if (action.operation === "prepare_dataset") {
    return <FileCode language="python" source={result.plan.python} title="transform.py" />;
  }
  if (action.operation === "inspect_workspace") {
    return (
      <TerminalResult
        command="Workspace log"
        output={result.content.text}
        status={status}
        truncated={result.content.offset > 0}
      />
    );
  }
  const stage =
    status === "running"
      ? WORKSPACE_STAGES.findIndex(([key]) => key === result?.native_execution?.stage)
      : -1;
  const stageLabel = WORKSPACE_STAGES[stage]?.[1];
  const inputs = files(result?.plan?.inputs);
  const planned = files(result?.plan?.outputs);
  const log = result?.execution ?? result?.progress;
  const output = typeof log?.output === "string" ? logText(log.output) : "";
  const duration =
    typeof log?.started_at === "number" && typeof log?.finished_at === "number"
      ? (log.finished_at - log.started_at) * 1000
      : undefined;
  return (
    <Card className="min-w-0 space-y-2 p-2">
      <div className="flex items-center gap-2 text-xs">
        <Icon.terminal className="size-3.5 text-info" />
        <span className="mr-auto min-w-0 truncate text-foreground">
          {stageLabel ?? (compact ? result.plan.title : "Python workspace")}
        </span>
        <StatusBadge
          fallback="unknown"
          status={
            status === "success"
              ? "succeeded"
              : status === "stopped"
                ? "unknown"
                : status === "running" && (stage >= 0 ? stage < 5 : action.state === "prepared")
                  ? "preparing"
                  : status === "running" && action.state === "queued"
                    ? "queued"
                    : status
          }
        />
      </div>
      {stageLabel && (
        <StageBlocks
          active
          current={stage + 1}
          label="Workspace stage"
          total={WORKSPACE_STAGES.length}
          valueText={stageLabel}
        />
      )}
      {!compact && inputs.length > 0 && (
        <div className="flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
          Inputs
          {inputs.map(
            ({ path }) =>
              typeof path === "string" && (
                <span className="wrap-anywhere text-foreground" key={path}>
                  {path}
                </span>
              )
          )}
        </div>
      )}
      {status === "running" && planned.length > 0 && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          Planned outputs
          {planned.map(
            ({ path }) =>
              typeof path === "string" && (
                <span className="wrap-anywhere text-foreground" key={path}>
                  {path}
                </span>
              )
          )}
        </div>
      )}
      {typeof result?.source_code === "string" && (
        <FileCode
          defaultOpen={!compact}
          language="python"
          source={result.source_code}
          title="Workspace code"
        />
      )}
      <TerminalResult
        command={compact ? "Python output" : "Workspace output"}
        durationMs={duration}
        exitCode={log?.exit_code}
        output={output || (typeof result?.error === "string" ? result.error : "")}
        startedAt={typeof log?.started_at === "number" ? log.started_at * 1000 : undefined}
        status={status}
        tailLines={5}
        truncated={log?.offset > 0}
      />
    </Card>
  );
}
