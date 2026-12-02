import type { Criterion } from "@/components/evaluations/criteria-card";

export interface ToolCall {
  id: string;
  name: string;
  raw: string;
}

/** An answer to one Question or Choices: the tool call that showed it and its id there. */
export interface Interaction {
  call: string;
  id: string;
  values: Record<string, unknown>;
}

export type Row = Record<string, string | number | boolean | null>;

export interface Presentation {
  root: ResultNode;
  data: Record<string, Row[]>;
  /** Image key to the content name the thread serves it under. */
  images: Record<string, string>;
  cells: Record<string, { dataset: string; title: string; rows: number; name: string }>;
}

interface Envelope<K extends string, P> {
  sequence: number;
  kind: K;
  payload: P;
}

export type AssistantEvent =
  | Envelope<
      "user",
      {
        input: string;
        /** The member who sent it: members share one conversation about a record. */
        user: number;
        text: string;
        cells: string[];
        interaction: Interaction | null;
        /** `run` and `trigger` are the platform's notices to an experiment's agent. */
        origin?: "user" | "run" | "trigger";
        /** The dataset each named version belongs to, by version id. */
        datasets?: Record<string, { dataset: string; name: string }>;
      }
    >
  | Envelope<"assistant", { text: string; calls: ToolCall[] }>
  | (Envelope<
      "tool_result",
      {
        call: string;
        name: string;
        ok: boolean;
        content: { output?: string; error?: string; note?: string };
      }
    > & {
      presentation: Presentation | null;
    })
  | Envelope<"status", { state: "stopped" | "failed" | "interrupted" | "resumed"; detail: string }>
  | Envelope<"summary", { text: string; through: number }>;

/** The API refuses a longer message. */
export const MESSAGE_CHARS = 20000;

export interface Draft {
  text: string;
  /** The summary of each call the reply writes: empty until the model wrote it. */
  steps: string[];
}

interface Option {
  label: string;
  value: string;
}

interface FormField {
  name: string;
  label: string;
  type: "text" | "textarea" | "number" | "select" | "multiselect" | "boolean";
  options: Option[];
  placeholder: string;
  required: boolean;
  min: number | null;
  max: number | null;
}

export type QuestionNode = {
  type: "Question";
  id: string;
  prompt: string;
  fields: FormField[];
  submit_label: string;
};
export type ChoicesNode = { type: "Choices"; id: string; prompt: string; options: Option[] };
export type ChartNode = {
  type: "Chart";
  title: string;
  kind: "bar" | "horizontal-bar" | "line" | "area" | "pie" | "scatter";
  data: string;
  x: string;
  y: string[];
  stacked: boolean;
  x_label: string;
  y_label: string;
};
export type TableNode = { type: "Table"; title: string; data: string; columns: string[] };
/** Built by the `draft_eval_set` tool; saving it is the person's own request. */
export type EvalSetDraftNode = {
  type: "EvalSetDraft";
  id: string;
  project: string;
  name: string;
  description: string;
  criteria: Criterion[];
  capability: string | null;
  /** The set this draft changes; saving makes a new set beside it. */
  amends: { id: string; name: string; criteria: Criterion[] } | null;
};

/** The components the backend validates in `services/assistant/presentation.py`. */
export type ResultNode =
  | { type: "Callout"; tone: "neutral" | "info" | "success" | "warning" | "error"; text: string }
  | { type: "Cell"; cell: string; label: string }
  | ChartNode
  | ChoicesNode
  | { type: "Code"; code: string; language: string }
  | EvalSetDraftNode
  | { type: "Details"; title: string; children: ResultNode[] }
  | { type: "Heading"; text: string }
  | { type: "Image"; title: string; image: string }
  | {
      type: "Metric";
      label: string;
      data: string;
      key: string;
      format: "number" | "percent" | "text";
    }
  | QuestionNode
  | { type: "Stack"; direction: "column" | "row"; children: ResultNode[] }
  | {
      type: "Steps";
      items: { status: "pending" | "running" | "completed" | "failed"; text: string }[];
    }
  | TableNode
  | { type: "Tabs"; tabs: { title: string; children: ResultNode[] }[] }
  | { type: "Text"; text: string };
