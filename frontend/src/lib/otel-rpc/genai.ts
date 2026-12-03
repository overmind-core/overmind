import type { JsonObject, JsonValue } from "@bufbuild/protobuf";

const PROMPT_KEYS = ["gen_ai.input.messages", "gen_ai.prompt", "genai.prompt", "llm.prompt"];
export const INPUT_KEYS = [
  "overmind.input",
  "genai.input",
  "gen_ai.input",
  "span.input",
  "llm.input",
  "input",
  "inputs",
];
export const OUTPUT_KEYS = [
  "gen_ai.output.messages",
  "overmind.output",
  "gen_ai.completion",
  "genai.output",
  "gen_ai.output",
  "span.output",
  "llm.output",
  "output",
  "outputs",
];

export const GENAI_BODY_KEYS = new Set([...PROMPT_KEYS, ...INPUT_KEYS, ...OUTPUT_KEYS]);

export type GenAiMessage = { role: string; content: string };
export type GenAiSection = {
  label: "Prompt" | "Input" | "Output";
  messages: GenAiMessage[] | null;
  text: string | null;
  reasoning: string | null;
};

export type Expectation = {
  type: string;
  value: JsonValue;
  id?: string;
  scope?: string;
  gate?: boolean;
};

export function genAiSections(attributes: JsonObject | undefined): GenAiSection[] {
  const prompt = section("Prompt", read(attributes, PROMPT_KEYS));
  const input = section("Input", read(attributes, INPUT_KEYS));
  const output = section("Output", read(attributes, OUTPUT_KEYS));
  return [prompt, input, output].filter((item): item is GenAiSection => {
    if (!item) return false;
    if (item.label === "Input" && prompt && fingerprint(item) === fingerprint(prompt)) return false;
    return true;
  });
}

export function parseExpectations(attributes: JsonObject | undefined): Expectation[] {
  const raw = attributes?.["overmind.expectations"];
  if (raw === undefined || raw === null || raw === "") return [];
  const parsed = parseJson(raw);
  if (!Array.isArray(parsed)) return [];
  return parsed.flatMap((item): Expectation[] => {
    if (!item || typeof item !== "object" || Array.isArray(item)) return [];
    const record = item as Record<string, JsonValue>;
    if (typeof record.type !== "string" || record.value === undefined) return [];
    return [
      {
        gate: typeof record.gate === "boolean" ? record.gate : undefined,
        id: typeof record.id === "string" ? record.id : undefined,
        scope: typeof record.scope === "string" ? record.scope : undefined,
        type: record.type,
        value: record.value,
      },
    ];
  });
}

export function attributeNumber(
  attributes: JsonObject | undefined,
  keys: string[]
): number | undefined {
  const value = read(attributes, keys);
  const number =
    typeof value === "number" ? value : typeof value === "string" ? Number(value) : NaN;
  return Number.isFinite(number) ? number : undefined;
}

function section(label: GenAiSection["label"], value: JsonValue | undefined): GenAiSection | null {
  if (value === undefined || value === null || value === "") return null;
  const parsed = parseJson(value);
  const messages = messagesOf(parsed);
  if (messages) return { label, messages, reasoning: null, text: null };
  if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
    if (typeof parsed.prompt === "string") {
      return { label, messages: null, reasoning: null, text: prettyIfJson(parsed.prompt) };
    }
    const body = parsed.completion ?? parsed.output ?? parsed.text;
    if (typeof body === "string" || Array.isArray(body)) {
      const text = textOf(body);
      if (!text) return null;
      const reasoning =
        typeof parsed.reasoning === "string" && parsed.reasoning ? parsed.reasoning : null;
      return { label, messages: null, reasoning, text };
    }
  }
  const text = textOf(parsed);
  return text ? { label, messages: null, reasoning: null, text } : null;
}

function read(attributes: JsonObject | undefined, keys: string[]): JsonValue | undefined {
  if (!attributes) return undefined;
  for (const key of keys) {
    const value = attributes[key];
    if (value !== undefined && value !== null && value !== "") return value;
  }
  return undefined;
}

function parseJson(value: JsonValue): JsonValue | Record<string, JsonValue> {
  if (typeof value !== "string") return value;
  const trimmed = value.trim();
  if (!trimmed.startsWith("{") && !trimmed.startsWith("[")) return value;
  try {
    return JSON.parse(trimmed) as JsonValue;
  } catch {
    return value;
  }
}

function messagesOf(value: JsonValue | Record<string, JsonValue>): GenAiMessage[] | null {
  let raw: JsonValue | undefined;
  if (Array.isArray(value)) {
    raw = value;
  } else if (value && typeof value === "object") {
    raw = value.messages;
  }
  if (!Array.isArray(raw)) return null;
  const messages = raw.flatMap((item) => {
    if (!item || typeof item !== "object" || Array.isArray(item)) return [];
    const content = textOf(item.content ?? item.parts);
    if (!content) return [];
    if (typeof item.role !== "string" && item.content === undefined && item.parts === undefined)
      return [];
    return [{ content, role: typeof item.role === "string" ? item.role : "message" }];
  });
  return messages.length > 0 ? messages : null;
}

function textOf(value: unknown): string {
  if (value == null) return "";
  if (typeof value === "string") return prettyIfJson(value);
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value)) {
    return value
      .map((part) => {
        if (typeof part === "string") return part;
        if (part && typeof part === "object" && !Array.isArray(part)) {
          if (typeof part.text === "string") return part.text;
          if (typeof part.content === "string") return part.content;
        }
        return JSON.stringify(part, null, 2);
      })
      .filter(Boolean)
      .join("\n");
  }
  return JSON.stringify(value, null, 2);
}

function prettyIfJson(value: string): string {
  const trimmed = value.trim();
  const wrapped =
    (trimmed.startsWith("{") && trimmed.endsWith("}")) ||
    (trimmed.startsWith("[") && trimmed.endsWith("]"));
  if (!wrapped) return value;
  try {
    return JSON.stringify(JSON.parse(trimmed), null, 2);
  } catch {
    return value;
  }
}

function fingerprint(section: GenAiSection): string {
  return (
    section.messages?.map((message) => `${message.role}:${message.content}`).join("\n") ??
    section.text ??
    ""
  );
}
