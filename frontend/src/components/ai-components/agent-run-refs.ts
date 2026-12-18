import type { EntityKind } from "@/components/entity-ref/shell";
import type { AgentTaskDetail } from "@/openapi";

export type AgentRunRef = {
  id: string;
  kind: EntityKind | "agentRun";
  label: string;
  detail?: string;
  state?: string;
  cellId?: string;
  evaluationFormat?: "decision";
};

const UUID =
  /(?:^|[^a-z0-9])([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:[^a-z0-9]|$)/i;

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function stringId(value: unknown): string | undefined {
  if (typeof value === "string" && value.trim()) return value.trim();
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return undefined;
}

function pushRef(out: AgentRunRef[], seen: Set<string>, ref: AgentRunRef) {
  const key = `${ref.kind}:${ref.id}${ref.cellId ? `:${ref.cellId}` : ""}`;
  if (seen.has(key)) return;
  seen.add(key);
  out.push(ref);
}

function collectFromResult(
  out: AgentRunRef[],
  seen: Set<string>,
  operation: string,
  result: unknown,
  state: string
) {
  const r = asRecord(result);
  if (!r) return;
  const op = operation.toLowerCase();

  const jobId = stringId(r.job) ?? stringId(r.job_id) ?? stringId(r.finetuning_job);
  if (jobId && (op.includes("train") || r.checkpoint || r.base_model || r.model)) {
    pushRef(out, seen, {
      detail: stringId(r.model) ?? stringId(r.base_model),
      id: jobId,
      kind: "job",
      label: "Training job",
      state,
    });
  }

  const datasetId = stringId(r.dataset) ?? stringId(r.dataset_id);
  const cellId = stringId(r.cell) ?? stringId(r.cell_id);
  if (datasetId) {
    pushRef(out, seen, {
      cellId,
      detail: typeof r.rows === "number" ? `${r.rows} rows` : undefined,
      id: datasetId,
      kind: "dataset",
      label: stringId(r.dataset_name) ?? "Dataset",
      state,
    });
  } else if (cellId) {
    // Cell alone still routes via dataset when we have it later; skip orphan cells.
  }

  const evalIds: string[] = [];
  const runId = stringId(r.evaluation) ?? stringId(r.eval_run) ?? stringId(r.run_id);
  if (runId && (op.includes("eval") || op.includes("comparison") || op === "benchmark_checkpoint"))
    evalIds.push(runId);
  if (Array.isArray(r.runs)) {
    for (const item of r.runs) {
      const id = stringId(item) ?? stringId(asRecord(item)?.id);
      if (id) evalIds.push(id);
    }
  }
  for (const id of evalIds) {
    pushRef(out, seen, {
      evaluationFormat: op === "benchmark_checkpoint" ? "decision" : undefined,
      id,
      kind: "evalRun",
      label: op.includes("comparison") ? "Model comparison" : "Evaluation run",
      state,
    });
  }

  const modelId = stringId(r.deployed_model) ?? stringId(r.model_id);
  if (modelId && (op.includes("deploy") || op.includes("serving") || op.includes("inference"))) {
    pushRef(out, seen, {
      id: modelId,
      kind: "model",
      label: stringId(r.model) ?? "Model",
      state,
    });
  }

  const capabilityId = stringId(r.capability) ?? stringId(r.capability_id);
  if (capabilityId) {
    pushRef(out, seen, {
      id: capabilityId,
      kind: "capability",
      label: stringId(r.capability_name) ?? "Capability",
      state,
    });
  }

  const traceId = stringId(r.trace_id) ?? stringId(r.traceId);
  if (traceId) {
    pushRef(out, seen, {
      id: traceId,
      kind: "trace",
      label: "Trace",
      state,
    });
  }

  // Prefixed references: "dataset:uuid", "checkpoint:…", "pipeline_run:…"
  for (const value of Object.values(r)) {
    if (typeof value !== "string") continue;
    const match = value.match(
      /^(dataset|cell|capability|trace|native_evaluation|eval_run|finetuning_job|job|model):([0-9a-f-]{8,})$/i
    );
    if (!match) continue;
    const kind = match[1].toLowerCase();
    const id = match[2];
    if (kind === "dataset") pushRef(out, seen, { id, kind: "dataset", label: "Dataset", state });
    else if (kind === "capability")
      pushRef(out, seen, { id, kind: "capability", label: "Capability", state });
    else if (kind === "trace") pushRef(out, seen, { id, kind: "trace", label: "Trace", state });
    else if (kind === "native_evaluation" || kind === "eval_run")
      pushRef(out, seen, {
        evaluationFormat: kind === "native_evaluation" ? "decision" : undefined,
        id,
        kind: "evalRun",
        label: "Evaluation run",
        state,
      });
    else if (kind === "finetuning_job" || kind === "job")
      pushRef(out, seen, { id, kind: "job", label: "Training job", state });
    else if (kind === "model") pushRef(out, seen, { id, kind: "model", label: "Model", state });
  }

  // Sweep nested objects for uuid-shaped ids next to known keys.
  for (const [key, value] of Object.entries(r)) {
    if (typeof value !== "string" || !UUID.test(` ${value} `)) continue;
    const k = key.toLowerCase();
    if (k.includes("dataset") && !k.includes("name"))
      pushRef(out, seen, { id: value, kind: "dataset", label: "Dataset", state });
    else if (k.includes("job") && !k.includes("remote"))
      pushRef(out, seen, { id: value, kind: "job", label: "Training job", state });
    else if (k.includes("eval") && k.includes("run"))
      pushRef(out, seen, { id: value, kind: "evalRun", label: "Evaluation run", state });
    else if (k === "trace_id" || k === "traceid")
      pushRef(out, seen, { id: value, kind: "trace", label: "Trace", state });
  }
}

const LOOKUP = /^(query|read|search|inspect|describe|list)_/;
const PREFIXED = /^(dataset|cell):([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i;

export type EntityIndex = {
  datasetLabel: Map<string, string>;
  cell: Map<string, { datasetId?: string; label?: string }>;
};

function prefixed(value: unknown): { kind: "dataset" | "cell"; id: string } | undefined {
  if (typeof value !== "string") return;
  const match = PREFIXED.exec(value.trim());
  if (!match) return;
  return { id: match[2], kind: match[1].toLowerCase() as "dataset" | "cell" };
}

function noteDataset(index: EntityIndex, id: string, label?: string) {
  if (label) index.datasetLabel.set(id, label);
  else if (!index.datasetLabel.has(id)) index.datasetLabel.set(id, "");
}

function noteCell(index: EntityIndex, id: string, datasetId?: string, label?: string) {
  const prev = index.cell.get(id) ?? {};
  index.cell.set(id, {
    datasetId: datasetId ?? prev.datasetId,
    label: label || prev.label,
  });
}

/** Names and dataset owners recorded on this run, so a later cell read can link the dataset. */
export function indexEntities(actions: { result: unknown }[]): EntityIndex {
  const index: EntityIndex = { cell: new Map(), datasetLabel: new Map() };
  for (const action of actions) {
    const result = asRecord(action.result);
    if (!result) continue;
    const records = Array.isArray(result.records) ? result.records : [];
    for (const item of records) {
      const row = asRecord(item);
      if (!row) continue;
      const ref = prefixed(row.reference);
      const facts = asRecord(row.facts);
      const related = asRecord(row.related);
      if (ref?.kind === "dataset") noteDataset(index, ref.id, stringId(facts?.name));
      if (ref?.kind === "cell") {
        noteCell(
          index,
          ref.id,
          stringId(facts?.dataset_id) ?? prefixed(related?.dataset_id)?.id,
          stringId(facts?.title)
        );
      }
    }
    const nodes = Array.isArray(result.nodes) ? result.nodes : [];
    const nodeDatasets: string[] = [];
    const nodeCells: string[] = [];
    for (const item of nodes) {
      const node = asRecord(item);
      const ref = prefixed(node?.reference);
      if (!ref) continue;
      if (ref.kind === "dataset") {
        nodeDatasets.push(ref.id);
        noteDataset(index, ref.id, stringId(node?.label));
      } else {
        nodeCells.push(ref.id);
        noteCell(index, ref.id, undefined, stringId(node?.label));
      }
    }
    const onlyDataset = [...new Set(nodeDatasets)];
    if (onlyDataset.length === 1) {
      for (const cellId of nodeCells) noteCell(index, cellId, onlyDataset[0]);
    }
    const datasetId = stringId(result.dataset) ?? stringId(result.dataset_id);
    if (datasetId) noteDataset(index, datasetId, stringId(result.dataset_name));
    const cellId = stringId(result.cell) ?? stringId(result.cell_id);
    if (cellId) noteCell(index, cellId);
  }
  return index;
}

function refKey(ref: AgentRunRef): string {
  return `${ref.kind}:${ref.id}${ref.cellId ? `:${ref.cellId}` : ""}`;
}

/** Entities and launched jobs recorded on one action. Lookups are not references. */
export function actionRefs(operation: string, result: unknown, state: string): AgentRunRef[] {
  if (LOOKUP.test(operation)) return [];
  const out: AgentRunRef[] = [];
  const seen = new Set<string>();
  collectFromResult(out, seen, operation, result, state);
  return out.filter((ref) => ref.kind !== "trace" && ref.kind !== "agentRun");
}

/** Jobs from the action, plus the dataset or cell that action actually opened. */
export function interactionRefs(
  operation: string,
  result: unknown,
  state: string,
  index: EntityIndex
): AgentRunRef[] {
  const out = actionRefs(operation, result, state);
  const seen = new Set(out.map(refKey));
  const add = (ref: AgentRunRef) => {
    const key = refKey(ref);
    if (seen.has(key)) return;
    seen.add(key);
    out.push(ref);
  };
  const addDataset = (id: string, cellId?: string, label?: string) => {
    const cell = cellId ? index.cell.get(cellId) : undefined;
    const known = index.datasetLabel.get(id);
    add({
      cellId,
      id,
      kind: "dataset",
      label: label || cell?.label || known || "Dataset",
      state,
    });
  };
  const addCell = (cellId: string) => {
    const known = index.cell.get(cellId);
    if (!known?.datasetId) return;
    const named = index.datasetLabel.get(known.datasetId);
    addDataset(known.datasetId, cellId, named || known.label);
  };

  const record = asRecord(result);
  if (!record) return out.slice(0, 4);
  const rows = Array.isArray(record.records) ? record.records : [];
  for (const item of rows.slice(0, 4)) {
    const row = asRecord(item);
    const ref = prefixed(row?.reference);
    const facts = asRecord(row?.facts);
    if (ref?.kind === "dataset") addDataset(ref.id, undefined, stringId(facts?.name));
    if (ref?.kind === "cell") addCell(ref.id);
  }
  const selection = asRecord(record.selection);
  if (selection?.kind === "dataset") {
    const id = stringId(selection.id);
    if (id) addDataset(id);
  }
  if (selection?.kind === "cell") {
    const id = stringId(selection.id);
    if (id) addCell(id);
  }
  const cellId = stringId(record.cell) ?? stringId(record.cell_id);
  if (cellId) addCell(cellId);
  const datasetId = stringId(record.dataset) ?? stringId(record.dataset_id);
  if (datasetId) addDataset(datasetId, undefined, stringId(record.dataset_name));
  const members = Array.isArray(record.members) ? record.members : [];
  for (const item of members.slice(0, 4)) {
    const memberCell = stringId(asRecord(item)?.cell);
    if (memberCell) addCell(memberCell);
  }
  const source = stringId(asRecord(record.plan)?.source_cell);
  if (source) addCell(source);
  return out.slice(0, 4);
}

/** Deduped platform entities and jobs produced or inspected by a run. */
export function extractAgentRunRefs(
  root: AgentTaskDetail,
  tasks: AgentTaskDetail[] = []
): AgentRunRef[] {
  const out: AgentRunRef[] = [];
  const seen = new Set<string>();

  for (const action of root.actions) {
    collectFromResult(out, seen, action.operation, action.result, action.state);
  }
  collectFromResult(out, seen, "result", root.result, root.state);

  if (root.traceId) {
    pushRef(out, seen, {
      id: root.traceId,
      kind: "trace",
      label: "Run trace",
      state: root.state,
    });
  }

  for (const child of tasks) {
    if (child.parent !== root.id) continue;
    pushRef(out, seen, {
      detail: child.state,
      id: child.id,
      kind: "agentRun",
      label: child.name,
      state: child.state,
    });
    for (const action of child.actions) {
      collectFromResult(out, seen, action.operation, action.result, action.state);
    }
  }

  return out.slice(0, 12);
}
