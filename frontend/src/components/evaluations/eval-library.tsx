import { type ReactNode, useId, useState } from "react";

import { useMutation, useQueryClient } from "@tanstack/react-query";

import api from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { ListToolbar } from "@/components/ui/list-toolbar";
import { SearchInput } from "@/components/ui/search-input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { LoadingState } from "@/components/ui/spinner";
import { useAllEvalRunsQuery, useEvalMatrixQuery, useEvalSetsQuery } from "@/hooks/use-evaluations";
import { errorMessage } from "@/lib/notify";
import type { EvalCriterion, EvalSet } from "@/openapi";
import { BenchmarkCard } from "./benchmark-card";
import { CriteriaCard } from "./criteria-card";
import styles from "./eval-components.module.css";

function saveBlocker(name: string, criteria: EvalCriterion[]) {
  if (!name.trim()) return "Enter a benchmark name.";
  if (!criteria.length) return "Add at least one criterion.";
  const names = new Set<string>();
  for (const [index, criterion] of criteria.entries()) {
    const title = criterion.name.trim();
    if (!title) return `Enter a name for criterion ${index + 1}.`;
    if (names.has(title)) return `Use a unique name for criterion ${index + 1}.`;
    names.add(title);
    if (!criterion.source.trim()) {
      return criterion.type === "deterministic"
        ? `Enter Python code for “${title}”.`
        : `Enter a judge question for “${title}”.`;
    }
    if (criterion.type === "deterministic") continue;
    if (!criterion.output) return `Choose an answer type for “${title}”.`;
    const options = criterion.options ?? [];
    if (options.length < 2 || options.length > 20) {
      return `Add 2 to 20 answers for “${title}”.`;
    }
    const labels = options.map(({ label }) => label.trim());
    if (labels.some((label) => !label)) return `Name every answer for “${title}”.`;
    if (new Set(labels).size !== labels.length) {
      return `Use distinct answer names for “${title}”.`;
    }
    if (
      criterion.output === "yes_no" &&
      (labels.length !== 2 || labels[0] !== "Yes" || labels[1] !== "No")
    ) {
      return `Use Yes and No as the answers for “${title}”.`;
    }
    if (options.some(({ score }) => !Number.isFinite(score) || score < 0 || score > 1)) {
      return `Enter a score from 0 to 1 for each answer to “${title}”.`;
    }
  }
  return null;
}

function SetEditor({
  set,
  projectId,
  onClose,
  initialCriteria,
}: {
  initialCriteria: EvalCriterion[];
  set?: EvalSet;
  projectId: string;
  onClose: () => void;
}) {
  const [name, setName] = useState(set?.name ?? "");
  const [criteria, setCriteria] = useState<EvalCriterion[]>(initialCriteria);
  const blocker = saveBlocker(name, criteria);
  const feedbackId = useId();
  const qc = useQueryClient();
  const save = useMutation({
    mutationFn: () =>
      set
        ? api.evalSets.evalSetsPartialUpdate({
            id: set.id,
            patchedEvalSetRequest: { criteria, name },
          })
        : api.evalSets.evalSetsCreate({ evalSetRequest: { criteria, name, project: projectId } }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["eval-sets"] });
      onClose();
    },
  });
  return (
    <Dialog
      onOpenChange={(open) => {
        if (!open && !save.isPending) onClose();
      }}
      open
    >
      <DialogContent
        className={styles.popup}
        showCloseButton={false}
        size={criteria.some((item) => item.type === "deterministic") ? "md" : "sm"}
      >
        <DialogTitle className="sr-only">{set ? "Edit benchmark" : "Create benchmark"}</DialogTitle>
        <div
          aria-busy={save.isPending}
          className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden"
          inert={save.isPending}
        >
          <CriteriaCard
            className="flex-1 border-0"
            criteria={criteria}
            footer={
              <>
                <p
                  aria-live="polite"
                  className="min-w-0 basis-full wrap-anywhere text-xs text-destructive empty:hidden"
                  id={feedbackId}
                >
                  {blocker ??
                    (save.isError ? errorMessage(save.error, "Could not save benchmark.") : null)}
                </p>
                <Button
                  className={styles.pill}
                  disabled={save.isPending}
                  onClick={onClose}
                  size="xs"
                  variant="secondary"
                >
                  Cancel
                </Button>
                <Button
                  aria-describedby={blocker || save.isError ? feedbackId : undefined}
                  className={styles.pill}
                  disabled={!!blocker || save.isPending}
                  onClick={() => save.mutate()}
                  size="xs"
                >
                  {save.isPending ? "Saving…" : "Save benchmark"}
                </Button>
              </>
            }
            name={name}
            onChange={(next) => {
              setCriteria(next);
              if (save.isError) save.reset();
            }}
            onNameChange={(next) => {
              setName(next);
              if (save.isError) save.reset();
            }}
          />
        </div>
      </DialogContent>
    </Dialog>
  );
}
export function EvalLibrary({
  projectId,
  online = false,
  capabilityId,
  toolbarEnd,
}: {
  projectId: string;
  online?: boolean;
  capabilityId?: string;
  toolbarEnd?: ReactNode;
}) {
  const [search, setSearch] = useState("");
  const [type, setType] = useState("all");
  const [status, setStatus] = useState("all");
  const sets = useEvalSetsQuery(projectId);
  const rows = useEvalMatrixQuery(projectId, capabilityId);
  const runs = useAllEvalRunsQuery(online ? undefined : projectId);
  const [editing, setEditing] = useState<EvalSet | "new" | null>(null);
  const query = search.trim().toLocaleLowerCase();
  const matches = (name: string, criteria: EvalCriterion[], active: boolean, extra = "") =>
    (status === "all" || (status === "active") === active) &&
    (type === "all" || criteria.some((item) => item.type === type)) &&
    (!query ||
      [name, extra, ...criteria.flatMap((item) => [item.name, item.source])]
        .join(" ")
        .toLocaleLowerCase()
        .includes(query));
  const criteriaFor = (set: EvalSet): EvalCriterion[] =>
    set.criteria ??
    (rows.data ?? [])
      .filter((row) => set.rows?.includes(row.id))
      .map((row) => ({ name: row.name, source: row.source, type: row.type }));
  const visibleSets = (sets.data?.results ?? []).filter(
    (set) => set.project === projectId && matches(set.name, criteriaFor(set), set.isActive)
  );
  const visibleRows = (rows.data ?? []).filter((row) =>
    matches(
      row.name,
      [row],
      row.enabled !== false,
      [row.definitionSource, row.spanType, row.spanName].join(" ")
    )
  );
  const pending = rows.isPending || (!online && sets.isPending);
  const failed = rows.isError || (!online && sets.isError);
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <ListToolbar
        actions={toolbarEnd}
        className="shrink-0 overflow-x-auto [&>div]:flex-nowrap"
        filters={
          <>
            <Select onValueChange={setType} value={type}>
              <SelectTrigger aria-label="Filter by type" className="w-[150px] shrink-0">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="all">All types</SelectItem>
                <SelectItem value="llm">Judge</SelectItem>
                <SelectItem value="deterministic">Deterministic</SelectItem>
              </SelectContent>
            </Select>
            <Select onValueChange={setStatus} value={status}>
              <SelectTrigger aria-label="Filter by status" className="w-[140px] shrink-0">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="all">All statuses</SelectItem>
                <SelectItem value="active">Active</SelectItem>
                <SelectItem value="inactive">Inactive</SelectItem>
              </SelectContent>
            </Select>
          </>
        }
        hasActiveFilters={!!query || type !== "all" || status !== "all"}
        onClearFilters={() => {
          setSearch("");
          setType("all");
          setStatus("all");
        }}
        primary={!online && <Button onClick={() => setEditing("new")}>Create benchmark</Button>}
        search={
          <SearchInput
            className="min-w-32 flex-1"
            label={online ? "Search online evaluations" : "Search benchmarks"}
            onChange={(event) => setSearch(event.target.value)}
            onClear={() => setSearch("")}
            placeholder={online ? "Search evaluations…" : "Search benchmarks…"}
            value={search}
          />
        }
      />
      {editing && (
        <SetEditor
          initialCriteria={
            editing === "new"
              ? []
              : (editing.criteria ??
                (rows.data ?? [])
                  .filter((row) => editing.rows?.includes(row.id))
                  .map((row) => ({
                    name: row.name,
                    source: row.source,
                    type: row.type,
                    ...(row.type === "llm"
                      ? {
                          options: [
                            { label: "yes", score: 1 },
                            { label: "partial", score: 0.5 },
                            { label: "no", score: 0 },
                          ],
                          output: "multiple_choice" as const,
                        }
                      : {}),
                  })))
          }
          key={editing === "new" ? "new" : editing.id}
          onClose={() => setEditing(null)}
          projectId={projectId}
          set={editing === "new" ? undefined : editing}
        />
      )}
      <div className="min-h-0 flex-1 overflow-y-auto scroll-fade-y">
        {pending ? (
          <LoadingState label="Loading evaluations" />
        ) : failed ? (
          <Alert variant="destructive">Evaluations could not be loaded.</Alert>
        ) : (
          <>
            {(online ? visibleRows : visibleSets).length === 0 && (
              <EmptyState
                size="section"
                title={online ? "No matching evaluations" : "No matching benchmarks"}
              />
            )}
            {online ? (
              <div className="grid items-start gap-4 lg:grid-cols-2 2xl:grid-cols-3">
                {visibleRows.map((row) => (
                  <CriteriaCard
                    className="h-80 max-h-80"
                    criteria={[{ name: row.name, source: row.source, type: row.type }]}
                    description={[
                      row.definitionSource,
                      row.spanType,
                      row.spanName || "All matching spans",
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                    key={row.id}
                    name={row.name}
                    online
                  />
                ))}
              </div>
            ) : (
              <div className="grid items-start gap-4 lg:grid-cols-2 2xl:grid-cols-3">
                {visibleSets.map((set) => (
                  <BenchmarkCard
                    criteria={
                      set.criteria ??
                      (rows.data ?? [])
                        .filter((row) => set.rows?.includes(row.id))
                        .map((row) => ({ name: row.name, source: row.source, type: row.type }))
                    }
                    error={runs.isError}
                    key={set.id}
                    loading={runs.isPending}
                    onEdit={() => setEditing(set)}
                    runs={runs.data?.results ?? []}
                    set={set}
                  />
                ))}
              </div>
            )}
          </>
        )}
      </div>
    </div>
  );
}
