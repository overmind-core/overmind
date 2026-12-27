import type { EvalMatrix } from "@/openapi";

const STOCK_NAME: Record<string, string> = {
  contains: "Required text",
  cost_budget: "Model cost limit",
  exact_match: "Exact answer",
  goal_state_match: "Required goal markers",
  json_required_keys: "Required JSON fields",
  latency_budget: "Response time limit",
  llm_call_budget: "Model call limit",
  output_is_valid_json: "Valid JSON",
  regex: "Text pattern",
  schema_field_conformance: "Field types and values",
  tool_args_match: "Tool arguments",
  tool_selection: "Tool selection",
};
export function evaluationName(row: EvalMatrix) {
  return row.definitionSource === "stock" ? (STOCK_NAME[row.name] ?? row.name) : row.name;
}
