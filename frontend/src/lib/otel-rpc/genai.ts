const PROMPT_KEYS = ["gen_ai.input.messages", "gen_ai.prompt", "genai.prompt", "llm.prompt"];
const INPUT_KEYS = [
  "overmind.input",
  "genai.input",
  "gen_ai.input",
  "span.input",
  "llm.input",
  "input",
  "inputs",
];
const OUTPUT_KEYS = [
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
