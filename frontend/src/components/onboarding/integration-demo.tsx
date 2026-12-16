import { useEffect, useState } from "react";

import type { UIMessage } from "ai";

import { Markdown } from "@/components/ai-components/markdown";
import { MessageActions } from "@/components/ai-components/message-actions";
import { ThinkingEye, ThinkingState } from "@/components/ai-components/thinking-state";
import { AppSidebarPreview } from "@/components/app-sidebar";
import { CONNECTORS } from "@/components/connectors";
import { badgeVariants } from "@/components/ui/badge";
import { SidebarInset, SidebarProvider } from "@/components/ui/sidebar";
import { SessionTabs } from "@/components/workspace/session-tabs";
import { ChatThread } from "./chat-screen/chat-thread";
import { IntegrationResult } from "./integration-result";
import styles from "./primitives.module.css";

export const demoIntegrations = [
  {
    label: "Hugging Face",
    logoUrl: "https://huggingface.co/front/assets/huggingface_logo-noborder.svg",
    type: "huggingface",
  },
  ...CONNECTORS,
];

const resultTitles: Record<string, string> = {
  braintrust: "Evaluation comparison",
  galileo: "Grounding report",
  huggingface: "Dataset preview",
  langfuse: "Training",
  langsmith: "Regression replay",
};

type DemoTool = { name: string; input: string; finding: string };
type DemoExample = {
  prompt: string;
  activity: string;
  tools: DemoTool[];
  result: string;
};

const examples: Record<string, DemoExample> = {
  braintrust: {
    activity: "Comparing matching examples and reviewing changed scores.",
    prompt: "Compare the latest evaluation with the previous run.",
    result:
      "The revised prompt clarifies ambiguous questions, but loses details in long-context answers.",
    tools: [
      {
        finding: "Found baseline and revised-prompt experiments.",
        input: "project: support-agent · latest two runs",
        name: "list_experiments",
      },
      {
        finding: "Ambiguous questions improved; long-context answers regressed.",
        input: "match by example ID · include regressions",
        name: "compare_scores",
      },
    ],
  },
  galileo: {
    activity: "Checking flagged answers against their retrieved context.",
    prompt: "Find an answer with a grounding issue.",
    result: "The refund answer includes a claim its sources do not support.",
    tools: [
      {
        finding: "Found a support answer flagged for unsupported claims.",
        input: "signal: grounding · latest run",
        name: "list_flagged_traces",
      },
      {
        finding: "The answer cites a refund window absent from the documents.",
        input: "include response and retrieved documents",
        name: "get_trace_context",
      },
    ],
  },
  huggingface: {
    activity: "Searching the Hub and checking dataset structure.",
    prompt: "Find a dataset for support-ticket classification.",
    result: "Found a support-intent dataset. Here is a sample of the row structure.",
    tools: [
      {
        finding: "Found PolyAI/banking77 as a candidate.",
        input: "query: support intent classification",
        name: "search_datasets",
      },
      {
        finding: "English banking queries, 77 intents, train and test splits.",
        input: "dataset: PolyAI/banking77",
        name: "read_dataset_card",
      },
    ],
  },
  langfuse: {
    activity: "Preparing training examples from successful Langfuse traces.",
    prompt: "Train a model using my Langfuse trace data.",
    result:
      "Prepared a training dataset from successful traces and queued a fine-tuning job in Overmind.",
    tools: [
      {
        finding:
          "Prepared prompt-response pairs, removed duplicates and reserved a validation split.",
        input: "source: Langfuse · successful scored traces",
        name: "prepare_training_data",
      },
      {
        finding: "Fine-tuning job queued with the prepared dataset.",
        input: "dataset: curated trace examples · model: Qwen 3.5 4B · supervised fine-tuning",
        name: "start_training_job",
      },
    ],
  },
  langsmith: {
    activity: "Finding the failed run and preparing a regression replay.",
    prompt: "Replay the failed run with an empty-result guard.",
    result: "Prepared a regression replay to check how the agent handles missing documents.",
    tools: [
      {
        finding: "Search returned no documents; generation continued.",
        input: "project: support-agent · latest failed run",
        name: "get_run_tree",
      },
      {
        finding: "Replay queued with the empty-result guard enabled.",
        input: "source: failed run · guard: ask for clarification",
        name: "create_replay_job",
      },
    ],
  },
};

export function IntegrationDemo({ integration, replay }: { integration: string; replay: number }) {
  const [activityOpen, setActivityOpen] = useState(true);
  const [stage, setStage] = useState(0);
  const [typed, setTyped] = useState(0);
  const [words, setWords] = useState(0);
  const meta = demoIntegrations.find((item) => item.type === integration) ?? demoIntegrations[1];
  const example = examples[meta.type] ?? examples.langfuse;
  const mention = `@${meta.label}`;
  useEffect(() => {
    void replay;
    setActivityOpen(true);
    setStage(0);
    setTyped(0);
    setWords(0);
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduced) {
      setStage(6);
      setActivityOpen(false);
      setWords(example.result.split(" ").length);
      return;
    }
    let letters = 0;
    const typing = window.setInterval(() => {
      letters += 1;
      setTyped(letters);
      if (letters >= mention.length) window.clearInterval(typing);
    }, 65);
    const stream = example.result
      .split(" ")
      .map((_, index) => window.setTimeout(() => setWords(index + 1), 7800 + index * 40));
    const timers = [1100, 2100, 2900, 4500, 6100, 7800].map((delay, index) =>
      window.setTimeout(() => {
        setStage(index + 1);
        if (index === 5) setActivityOpen(false);
      }, delay)
    );
    return () => {
      window.clearInterval(typing);
      timers.forEach(window.clearTimeout);
      stream.forEach(window.clearTimeout);
    };
  }, [mention, example.result, replay]);
  const chip = (
    <span className={`${badgeVariants({ size: "chip", variant: "secondary" })} ${styles.mention}`}>
      <img alt="" src={meta.logoUrl} />
      {meta.label}
    </span>
  );
  const messages: UIMessage[] = [
    {
      id: "ask",
      parts: [{ text: `@${meta.label} ${example.prompt}`, type: "text" }],
      role: "user",
    },
    ...(stage < 3
      ? []
      : [
          {
            id: "reply",
            parts: [
              { text: example.activity, type: "text" as const },
              ...example.tools.slice(0, stage >= 4 ? 2 : 1).map((tool, index) => ({
                input: { query: tool.input },
                title: tool.name,
                toolCallId: `demo-tool-${index}`,
                toolName: tool.name,
                type: "dynamic-tool" as const,
                ...(stage < index + 4
                  ? { state: "input-available" as const }
                  : { output: tool.finding, state: "output-available" as const }),
              })),
              ...(stage < 6
                ? []
                : [
                    {
                      text: example.result.split(" ").slice(0, words).join(" "),
                      type: "text" as const,
                    },
                  ]),
            ],
            role: "assistant" as const,
          },
        ]),
  ];
  const activity = (
    <ThinkingState
      classNames={{
        header: "w-fit max-w-full",
        root: "bg-transparent p-0",
        steps: "pt-2",
      }}
      label={stage < 4 ? "Thinking" : stage < 6 ? "Running tools" : "Thought · Ran 2 tools"}
      onOpenChange={setActivityOpen}
      open={activityOpen}
      status={stage < 6 ? "working" : "done"}
      steps={[
        {
          icon: <ThinkingEye blinking={stage < 4} />,
          id: "inspect",
          label: example.activity,
          status: stage < 4 ? "active" : "done",
        },
        ...example.tools.slice(0, stage >= 4 ? 2 : 1).map((tool, index) => ({
          collapsible: true,
          content: (
            <div className="space-y-1 text-xs text-muted-foreground">
              <p>{tool.input}</p>
              {stage >= index + 4 && <p className="text-foreground">{tool.finding}</p>}
            </div>
          ),
          icon: <img alt={meta.label} className="size-4 object-contain" src={meta.logoUrl} />,
          id: tool.name,
          label: tool.name,
          status: stage < index + 4 ? ("active" as const) : ("done" as const),
        })),
      ]}
    />
  );

  return (
    <div aria-label={`${meta.label} example preview`} className={styles.demo} role="region">
      <div className={styles.demoViewport} inert>
        <div className={styles.demoCanvas} key={meta.type}>
          <SidebarProvider
            className="h-full min-h-0 bg-sidebar"
            keyboardShortcuts={false}
            open={false}
          >
            <div className="contents" inert>
              <AppSidebarPreview />
            </div>
            <SidebarInset className="min-w-0 bg-sidebar">
              <div
                className="grid h-full min-w-0 grid-cols-[minmax(0,1fr)] grid-rows-[auto_minmax(0,1fr)] p-2"
                data-workspace-shell
              >
                <div className="contents" inert>
                  <SessionTabs
                    activeId="home"
                    onClose={() => {}}
                    onReorder={() => {}}
                    onSelect={() => {}}
                    sessions={[
                      { id: "home", pinned: true, title: "Home" },
                      ...(stage >= 6
                        ? [
                            {
                              id: `${meta.type}-result`,
                              title: resultTitles[meta.type],
                              unseen: true,
                            },
                          ]
                        : []),
                    ]}
                  />
                </div>
                <div
                  className="flex min-h-0 flex-col overflow-hidden rounded-md border border-border bg-background"
                  id="onboarding-preview-panel"
                >
                  <ChatThread
                    classNames={{
                      content: styles.threadContent,
                      scroller: styles.threadScroller,
                      turn: "gap-5",
                    }}
                    empty={<span />}
                    id={`${meta.type}-${replay}`}
                    messages={messages}
                    renderMessage={(message) =>
                      message.role === "user" ? (
                        <div className="flex min-w-0 flex-col items-start gap-1.5">
                          <div className={`${styles.chatText} ${styles.prompt}`}>
                            {stage === 0 ? (
                              mention.slice(0, typed)
                            ) : (
                              <>
                                {chip}
                                <span>{example.prompt}</span>
                              </>
                            )}
                          </div>
                          {stage > 0 && (
                            <MessageActions
                              copyLabel="Copy message"
                              key={meta.type}
                              text={`${mention} ${example.prompt}`}
                            />
                          )}
                        </div>
                      ) : (
                        <div className="flex min-w-0 flex-col gap-4">
                          {activity}
                          {stage >= 6 && (
                            <div className="flex w-full min-w-0 flex-col items-start gap-1.5">
                              <Markdown
                                className={styles.chatText}
                                streaming={words < example.result.split(" ").length}
                                text={example.result.split(" ").slice(0, words).join(" ")}
                              />
                              {words >= example.result.split(" ").length && (
                                <>
                                  <div className="my-2 w-full animate-in fade-in-0 duration-300 motion-reduce:animate-none">
                                    <IntegrationResult
                                      integration={meta.type}
                                      key={`${meta.type}-${replay}`}
                                    />
                                  </div>
                                  <MessageActions key={meta.type} text={example.result} />
                                </>
                              )}
                            </div>
                          )}
                        </div>
                      )
                    }
                    status="ready"
                  />
                </div>
              </div>
            </SidebarInset>
          </SidebarProvider>
        </div>
      </div>
    </div>
  );
}
