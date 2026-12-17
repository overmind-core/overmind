import type { useNavigate } from "@tanstack/react-router";

import { newWorkspaceTab, workspaceTabDestination } from "@/lib/workspace-navigation";
import type { AgentRunRef } from "./agent-run-refs";
import type { CitationKind, CitationTarget } from "./chat-inline-citation";

const REF_KIND: Record<AgentRunRef["kind"], { section: string; citation: CitationKind }> = {
  agentRun: { citation: "Agent run", section: "/bots" },
  capability: { citation: "Capability", section: "/capabilities" },
  dataset: { citation: "Dataset", section: "/datasets" },
  evalRun: { citation: "Evaluation run", section: "/evaluations" },
  job: { citation: "Training run", section: "/training" },
  model: { citation: "Model", section: "/inference" },
  project: { citation: "Experiment", section: "/projects" },
  trace: { citation: "Trace", section: "/observability" },
};

const UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const MENTION = new RegExp(
  `(?<![A-Za-z0-9_./-])\`?(?:(dataset|cell|capability|trace|native_evaluation|eval_run|finetuning_job|job|model|training_run|training_preparation):)?(${UUID})\`?(?![A-Za-z0-9_-])`,
  "gi"
);

type MentionKind = AgentRunRef["kind"] | "cell" | "preparation";

function linkLabel(raw: string): string {
  return raw.replace(/[[\]()]/g, "").trim() || "Record";
}

function mentionHref(
  kind: MentionKind,
  id: string,
  projectId: string,
  datasetId?: string,
  cellId?: string
): string | undefined {
  if ((kind === "cell" || kind === "preparation") && !datasetId) return;
  const refKind = kind === "preparation" || kind === "cell" ? "dataset" : kind;
  const params = new URLSearchParams({
    projectId,
    workspaceTab: newWorkspaceTab(REF_KIND[refKind].section),
  });
  if (kind === "dataset") return `/datasets/${id}?${params}`;
  if (kind === "cell" || kind === "preparation") {
    params.set("cell", kind === "cell" ? id : (cellId ?? ""));
    if (!params.get("cell")) params.delete("cell");
    return `/datasets/${datasetId}?${params}`;
  }
  if (kind === "evalRun") return `/evaluations/runs/${id}?${params}`;
  if (kind === "job") {
    params.set("job", id);
    return `/training?${params}`;
  }
  if (kind === "model") return `/inference/${id}?${params}`;
  if (kind === "capability") return `/capabilities/${id}?${params}`;
  if (kind === "trace") return `/observability/${id}?${params}`;
  if (kind === "agentRun") {
    params.set("run", id);
    return `/bots?${params}`;
  }
  return `/projects/${id}?${params}`;
}

/**
 * Turns typed ids (`dataset:…`, `training_run:…`) and bare ids we can place
 * into markdown links. One left-to-right pass so a link target is not rewritten.
 */
export function embedInlineRefs(text: string, refs: AgentRunRef[], projectId: string): string {
  const byId = new Map(refs.map((refItem) => [refItem.id, refItem]));
  const firstDataset = text.match(new RegExp(`dataset:(${UUID})`, "i"))?.[1];
  let datasetId = firstDataset;
  let cellId: string | undefined;
  let out = "";
  let cursor = 0;

  for (const match of text.matchAll(MENTION)) {
    const prefix = match[1]?.toLowerCase();
    const id = match[2];
    const index = match.index ?? 0;
    const known = byId.get(id);
    let kind: MentionKind | undefined;
    if (prefix === "dataset" || (!prefix && known?.kind === "dataset")) kind = "dataset";
    else if (prefix === "cell" || (!prefix && known?.kind === "dataset" && known.cellId === id))
      kind = "cell";
    else if (
      prefix === "training_run" ||
      prefix === "job" ||
      prefix === "finetuning_job" ||
      (!prefix && known?.kind === "job")
    )
      kind = "job";
    else if (
      prefix === "eval_run" ||
      prefix === "native_evaluation" ||
      (!prefix && known?.kind === "evalRun")
    )
      kind = "evalRun";
    else if (prefix === "capability" || (!prefix && known?.kind === "capability"))
      kind = "capability";
    else if (prefix === "trace" || (!prefix && known?.kind === "trace")) kind = "trace";
    else if (prefix === "model" || (!prefix && known?.kind === "model")) kind = "model";
    else if (prefix === "training_preparation") kind = "preparation";
    else if (!prefix && known) kind = known.kind;

    if (prefix === "dataset" || kind === "dataset") datasetId = id;
    if (prefix === "cell" || kind === "cell") cellId = id;
    if (!kind) continue;
    const owned = refs.find((item) => item.kind === "dataset" && item.cellId === id);
    const href = mentionHref(kind, id, projectId, datasetId ?? owned?.id, cellId);
    const after = text.slice(index + match[0].length);
    const quoted = after.match(/^\s+[—–-]\s+[“"]([^”"]{1,160})[”"]/);
    const named = quoted ? undefined : after.match(/^,\s*([A-Za-z0-9][\w+-]{0,48})(?=,|;|\)|\.|$)/);
    const label = linkLabel(
      quoted?.[1] ??
        named?.[1] ??
        known?.label ??
        owned?.label ??
        (kind === "cell"
          ? "Dataset version"
          : kind === "preparation"
            ? "Preparation"
            : REF_KIND[kind].citation)
    );
    const eaten = quoted?.[0].length ?? named?.[0].length ?? 0;
    out += text.slice(cursor, index);
    out += href ? `[${label}](${href})` : label;
    cursor = index + match[0].length + eaten;
  }
  return out + text.slice(cursor);
}

export function citationForHref(
  href: string,
  navigate: ReturnType<typeof useNavigate>
): CitationTarget | undefined {
  let url: URL;
  try {
    url = new URL(href, "https://overmind.invalid");
  } catch {
    return;
  }
  if (url.origin !== "https://overmind.invalid") return;
  const path = url.pathname;
  let kind: CitationKind | undefined;
  if (/^\/datasets\/[^/]+\/?$/.test(path))
    kind = url.searchParams.has("cell") ? "Dataset version" : "Dataset";
  else if (/^\/evaluations\/runs\/[^/]+\/?$/.test(path)) kind = "Evaluation run";
  else if (/^\/capabilities\/[^/]+\/?$/.test(path)) kind = "Capability";
  else if (/^\/inference\/[^/]+\/?$/.test(path)) kind = "Model";
  else if (/^\/observability\/[^/]+\/?$/.test(path)) kind = "Trace";
  else if (/^\/training\/?$/.test(path) && url.searchParams.get("job")) kind = "Training run";
  else if (/^\/bots\/?$/.test(path) && url.searchParams.get("run")) kind = "Agent run";
  else if (/^\/projects\/[^/]+\/?$/.test(path)) kind = "Experiment";
  if (!kind) return;
  return { kind, onOpen: () => void navigate(workspaceTabDestination(href)) };
}
