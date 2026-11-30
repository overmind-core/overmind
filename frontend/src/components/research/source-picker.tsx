import { useState } from "react";

import { useQuery } from "@tanstack/react-query";

import apiClient from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { LoadingState } from "@/components/ui/spinner";
import { errorMessage } from "@/lib/notify";
import type { ExperimentSource } from "@/openapi";

export function SourcePicker({
  projectId,
  selected,
  onChange,
  disabled = false,
  iconOnly = false,
}: {
  projectId: string;
  selected: ExperimentSource[];
  onChange: (sources: ExperimentSource[]) => void;
  disabled?: boolean;
  iconOnly?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [choice, setChoice] = useState(selected);
  const [search, setSearch] = useState("");
  const sources = useQuery({
    enabled: open,
    queryFn: () =>
      apiClient.researchExperiments.researchExperimentsSourcesList({ project: projectId }),
    queryKey: ["experiment-sources", projectId],
  });
  const rows = (sources.data ?? []).filter((s) =>
    `${s.name} ${s.title} ${s.id} version ${s.version}`
      .toLowerCase()
      .includes(search.trim().toLowerCase())
  );
  return (
    <Dialog
      onOpenChange={(value) => {
        if (value) setChoice(selected);
        setSearch("");
        setOpen(value);
      }}
      open={open}
    >
      <DialogTrigger asChild>
        <Button
          aria-label={iconOnly ? "Attach datasets" : undefined}
          disabled={disabled}
          size={iconOnly ? "icon-sm" : "sm"}
          type="button"
          variant="outline"
        >
          <Icon.add />
          {!iconOnly && "Datasets"}
        </Button>
      </DialogTrigger>
      <DialogContent size="sm">
        <DialogHeader>
          <DialogTitle>Project datasets</DialogTitle>
        </DialogHeader>
        <Input
          aria-label="Search project datasets"
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search datasets…"
          size="sm"
          value={search}
        />
        <div className="max-h-96 overflow-auto scroll-fade-y">
          {sources.isLoading ? (
            <LoadingState label="Loading datasets" />
          ) : sources.error ? (
            <Alert variant="destructive">{errorMessage(sources.error)}</Alert>
          ) : !rows.length ? (
            <EmptyState title="No datasets found" />
          ) : (
            rows.map((s) => (
              <label
                className="flex cursor-pointer items-start gap-3 border-b border-border/60 px-1 py-3 text-sm has-[:disabled]:cursor-default has-[:disabled]:opacity-60"
                key={s.id}
              >
                <Checkbox
                  aria-label={`Use ${s.name}`}
                  checked={choice.some((v) => v.id === s.id)}
                  disabled={!s.available}
                  onCheckedChange={(checked) =>
                    setChoice(
                      checked
                        ? [...choice.filter((v) => v.id !== s.id), s]
                        : choice.filter((v) => v.id !== s.id)
                    )
                  }
                />
                <Icon.dataset className="mt-0.5 size-4 shrink-0 text-success" />
                <span className="min-w-0 flex-1">
                  <span className="block truncate">{s.name}</span>
                  <span className="block text-xs text-muted-foreground">
                    {s.available ? `Version ${s.version} · ${s.title}` : s.reason}
                  </span>
                </span>
              </label>
            ))
          )}
        </div>
        <Button
          className="justify-self-end"
          onClick={() => {
            onChange(choice);
            setOpen(false);
          }}
          size="sm"
        >
          Done
        </Button>
      </DialogContent>
    </Dialog>
  );
}
