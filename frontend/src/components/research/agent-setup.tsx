import { useRef, useState } from "react";

import { useMutation, useQueryClient } from "@tanstack/react-query";

import api from "@/client";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Icon } from "@/components/ui/icons";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { useGuestGate } from "@/hooks/use-guest-gate";
import { errorMessage } from "@/lib/notify";
import { AgentIdentityIcon } from "./agent-icon";
import { AgentIconPicker } from "./agent-icon-picker";

import "./agent-setup.css";

const templates = [
  {
    description: "Create your own agent and give it a goal.",
    detail: "A blank agent",
    icon: "agent",
    id: "scratch",
    name: "Start from scratch",
    prompt: "",
    title: "Your custom agent",
  },
  {
    description: "Test agent responses against your datasets and quality criteria.",
    detail: "Measure response quality",
    icon: "eval",
    id: "evaluate",
    name: "Evaluate an agent",
    prompt:
      "Evaluate an agent's responses against a dataset and quality criteria. Report scores, recurring failures, and examples that explain the results.",
    title: "Your evaluation agent",
  },
  {
    description: "Prepare training data, fine-tune a model, and evaluate the result.",
    detail: "Train and evaluate",
    icon: "finetuning",
    id: "improve",
    name: "Improve a model",
    prompt:
      "Prepare training data, fine-tune a model, and evaluate the result against the original model on held-out data.",
    title: "Your training agent",
  },
  {
    description: "Run models on the same dataset and compare their scores.",
    detail: "Find what performs best",
    icon: "models",
    id: "compare",
    name: "Compare models",
    prompt:
      "Compare models on the same dataset using the same evaluation criteria. Show their scores and the cases where their outputs differ.",
    title: "Your comparison agent",
  },
  {
    description: "Turn traces or uploaded data into evaluation or training examples.",
    detail: "Turn data into examples",
    icon: "dataset",
    id: "prepare",
    name: "Prepare a dataset",
    prompt:
      "Prepare a dataset from traces or uploaded data. Clean and structure the examples, check data quality, and create the splits needed for evaluation or training.",
    title: "Your data agent",
  },
] as const;

export function AgentSetup({
  projectId,
  onCreated,
}: {
  projectId: string;
  onCreated: (id: string) => void;
}) {
  const guard = useGuestGate();
  const [step, setStep] = useState<"template" | "identity" | "goal">("template");
  const [template, setTemplate] = useState<(typeof templates)[number]>(templates[0]);
  const [search, setSearch] = useState("");
  const [name, setName] = useState("");
  const [icon, setIcon] = useState("agent");
  const [uploadBusy, setUploadBusy] = useState(false);
  const [goal, setGoal] = useState("");
  const choose = (next: (typeof templates)[number]) => {
    if (next.id !== template.id) {
      setTemplate(next);
      setName(next.id === "scratch" ? "" : next.name);
      setGoal(next.prompt);
      setIcon(next.icon);
    }
  };
  const visible = templates.filter((item) =>
    `${item.name} ${item.detail}`.toLowerCase().includes(search.toLowerCase().trim())
  );
  const request = useRef<{ identity: string; key: string } | null>(null);
  const cache = useQueryClient();
  const createAgent = useMutation({
    mutationFn: () => {
      const data = { goal: goal.trim(), icon, name: name.trim(), project: projectId };
      const identity = JSON.stringify(data);
      if (request.current?.identity !== identity)
        request.current = { identity, key: crypto.randomUUID() };
      return api.managedAgents.managedAgentsCreate({
        managedAgentCreateRequest: { ...data, requestKey: request.current.key },
      });
    },
    onSuccess: (agent) => {
      void cache.invalidateQueries({ queryKey: ["managed-agents", projectId] });
      void cache.invalidateQueries({ queryKey: ["agent-cards", projectId] });
      onCreated(agent.id);
    },
  });
  const submit = guard(() => {
    if (name.trim() && goal.trim() && !uploadBusy && !createAgent.isPending) createAgent.mutate();
  });
  return (
    <Card aria-label="Create an agent" className="agent-setup">
      <div className="agent-setup-preview">
        <span className="agent-setup-rivet" />
        <span className="agent-setup-rivet" />
        <span className="agent-setup-rivet" />
        <span className="agent-setup-rivet" />
        {step !== "template" ? (
          <div aria-hidden="true" className="agent-selected-icon">
            <AgentIdentityIcon className="size-32 object-contain" name={icon} />
          </div>
        ) : (
          <img
            alt=""
            className="thinking-eye mb-7 h-40 w-60 object-contain"
            height={160}
            src="/thinking-eye.gif?brand=2026-01"
            width={240}
          />
        )}
        <h2 className="text-xl font-medium tracking-tight">
          {step === "template" ? template.title : name.trim() || "Your custom agent"}
        </h2>
        <p className="mt-2 max-w-64 text-sm text-muted-foreground">{template.description}</p>
      </div>
      <div className="agent-setup-content">
        {step === "template" ? (
          <>
            <div>
              <h2 className="text-base font-medium">What's your goal?</h2>
              <p className="mt-1.5 text-sm text-muted-foreground">
                Choose a template or start from scratch.
              </p>
            </div>
            <div className="agent-template-picker">
              <div className="relative border-b border-border/70 p-2">
                <Icon.search
                  aria-hidden="true"
                  className="pointer-events-none absolute left-4 top-4 size-4 text-muted-foreground"
                />
                <Input
                  aria-label="Search templates"
                  className="border-0 pl-8 focus-visible:ring-inset"
                  onChange={(event) => setSearch(event.target.value)}
                  placeholder="Search templates"
                  value={search}
                />
              </div>
              <fieldset className="agent-template-options">
                <legend className="sr-only">Agent templates</legend>
                {visible.map((item) => (
                  <label
                    className="agent-template-option"
                    data-selected={template.id === item.id}
                    key={item.id}
                  >
                    <input
                      checked={template.id === item.id}
                      className="sr-only"
                      name="agent-template"
                      onChange={() => choose(item)}
                      type="radio"
                      value={item.id}
                    />
                    {item.id === "scratch" ? (
                      <Icon.add className="size-4 shrink-0 text-muted-foreground" />
                    ) : (
                      <AgentIdentityIcon
                        className="size-4 shrink-0 text-primary"
                        name={item.icon}
                      />
                    )}
                    <span className="shrink-0 text-sm">{item.name}</span>
                    <span className="min-w-0 text-xs text-muted-foreground">{item.detail}</span>
                  </label>
                ))}
                {!visible.length && (
                  <p className="p-4 text-sm text-muted-foreground">No matching templates.</p>
                )}
              </fieldset>
            </div>
            <div className="mt-auto flex justify-end pt-7">
              <Button
                className="agent-setup-continue"
                onClick={() => setStep("identity")}
                variant="send"
              >
                Continue
              </Button>
            </div>
          </>
        ) : (
          <form
            className="flex min-h-0 flex-1 flex-col"
            onSubmit={(event) => {
              event.preventDefault();
              if (step === "identity") {
                if (name.trim()) setStep("goal");
              } else submit();
            }}
          >
            <div className="mb-6 flex items-center justify-between gap-3">
              <h2 className="text-base font-medium">Set up your agent</h2>
              <span className="text-xs text-muted-foreground">
                {step === "identity" ? "1" : "2"} of 2
              </span>
            </div>
            {createAgent.error && (
              <Alert variant="destructive">{errorMessage(createAgent.error)}</Alert>
            )}
            <fieldset disabled={uploadBusy || createAgent.isPending}>
              <legend className="sr-only">Agent identity and goal</legend>
              {step === "identity" ? (
                <div className="space-y-5">
                  <div className="space-y-2">
                    <Label htmlFor="agent-name">Name</Label>
                    <Input
                      autoFocus
                      id="agent-name"
                      maxLength={255}
                      onChange={(event) => setName(event.target.value)}
                      placeholder="Name your agent"
                      required
                      value={name}
                    />
                  </div>
                  <AgentIconPicker onBusyChange={setUploadBusy} onChange={setIcon} value={icon} />
                </div>
              ) : (
                <>
                  <div className="mb-5 flex items-center gap-3 border-b border-border/70 pb-4">
                    <AgentIdentityIcon className="size-5 text-primary" name={icon} />
                    <span className="min-w-0 flex-1 truncate text-sm">{name}</span>
                    <Button
                      onClick={() => setStep("identity")}
                      size="xs"
                      type="button"
                      variant="secondary"
                    >
                      Change
                    </Button>
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor="agent-goal">What should this agent do?</Label>
                    <Textarea
                      autoFocus
                      className="min-h-36 resize-y"
                      id="agent-goal"
                      maxLength={15000}
                      onChange={(event) => setGoal(event.target.value)}
                      placeholder="Describe the task, the data it should use, and the result you want."
                      required
                      value={goal}
                    />
                  </div>
                </>
              )}
            </fieldset>
            <div className="mt-auto flex items-center justify-between gap-3 pt-7">
              <Button
                disabled={uploadBusy}
                onClick={() => setStep(step === "goal" ? "identity" : "template")}
                type="button"
                variant="secondary"
              >
                Back
              </Button>
              <Button
                className="agent-setup-continue"
                disabled={
                  uploadBusy ||
                  createAgent.isPending ||
                  !name.trim() ||
                  (step === "goal" && !goal.trim())
                }
                type="submit"
                variant="send"
              >
                {step === "identity"
                  ? "Continue"
                  : createAgent.isPending
                    ? "Creating agent…"
                    : "Create agent"}
              </Button>
            </div>
          </form>
        )}
      </div>
    </Card>
  );
}
