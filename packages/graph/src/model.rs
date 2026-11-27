use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NodeKind {
    Agent,
    Llm,
    Tool,
    Chain,
    Retrieval,
    Span,
    Output,
}

impl NodeKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Agent => "agent",
            Self::Llm => "llm",
            Self::Tool => "tool",
            Self::Chain => "chain",
            Self::Retrieval => "retrieval",
            Self::Span => "span",
            Self::Output => "output",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "agent" => Some(Self::Agent),
            "llm" => Some(Self::Llm),
            "tool" => Some(Self::Tool),
            "chain" => Some(Self::Chain),
            "retrieval" => Some(Self::Retrieval),
            "span" => Some(Self::Span),
            "output" => Some(Self::Output),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EdgeKind {
    Next,
    Child,
    Loop,
    Output,
}

impl EdgeKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Next => "next",
            Self::Child => "child",
            Self::Loop => "loop",
            Self::Output => "output",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "next" => Some(Self::Next),
            "child" => Some(Self::Child),
            "loop" => Some(Self::Loop),
            "output" => Some(Self::Output),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum EvalKind {
    Score,
    Expectation,
    Feedback,
}

impl EvalKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Score => "score",
            Self::Expectation => "expectation",
            Self::Feedback => "feedback",
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct NodeCodeContext {
    pub filepaths: Vec<String>,
    pub functions: Vec<String>,
    pub namespaces: Vec<String>,
    pub capabilities: Vec<String>,
    pub models: Vec<String>,
    pub tools: Vec<String>,
    pub span_types: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct GraphNode {
    pub node_id: String,
    pub label: String,
    pub kind: NodeKind,
    pub services: Vec<String>,
    pub span_count: u64,
    pub trace_count: u64,
    pub error_count: u64,
    pub avg_duration_ms: f64,
    pub total_tokens: u64,
    pub total_cost_usd: f64,
    pub is_entry: bool,
    pub is_exit: bool,
    pub has_self_loop: bool,
    pub code_context: NodeCodeContext,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct GraphEdge {
    pub edge_id: String,
    pub from_node_id: String,
    pub to_node_id: String,
    pub kind: EdgeKind,
    pub transition_count: u64,
    pub trace_count: u64,
    pub is_loop: bool,
    pub avg_gap_ms: f64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PathStep {
    pub step_index: u32,
    pub node_id: String,
    pub label: String,
    pub kind: NodeKind,
    pub depth: u32,
    pub is_loop_back: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct GraphPath {
    pub path_id: String,
    pub signature: String,
    pub collapsed_signature: String,
    pub steps: Vec<PathStep>,
    pub node_ids: Vec<String>,
    pub edge_ids: Vec<String>,
    pub has_loops: bool,
    pub loop_count: u32,
    pub max_depth: u32,
    pub services: Vec<String>,
    pub trace_count: u64,
    pub error_count: u64,
    pub avg_duration_ms: f64,
    pub p95_duration_ms: f64,
    pub total_tokens: u64,
    pub total_cost_usd: f64,
    pub llm_call_count: u64,
    pub tool_call_count: u64,
    pub eval_count: u64,
    pub avg_eval_score: Option<f64>,
    pub first_seen_ns: i64,
    pub last_seen_ns: i64,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct CodebaseContext {
    pub services: Vec<String>,
    pub entrypoints: Vec<String>,
    pub exits: Vec<String>,
    pub models: Vec<String>,
    pub tools: Vec<String>,
    pub code_files: Vec<String>,
    pub code_functions: Vec<String>,
    pub capabilities: Vec<String>,
    pub loop_nodes: Vec<String>,
    pub total_traces: u64,
    pub total_spans: u64,
    pub total_paths: u64,
    pub revision: u64,
    pub last_amended_at_ns: i64,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct ExecutionGraph {
    pub nodes: Vec<GraphNode>,
    pub edges: Vec<GraphEdge>,
    pub paths: Vec<GraphPath>,
    pub context: CodebaseContext,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PathLlmCallSummary {
    pub node_id: String,
    pub label: String,
    pub model: Option<String>,
    pub call_count: u64,
    pub error_count: u64,
    pub avg_duration_ms: f64,
    pub avg_input_tokens: Option<f64>,
    pub avg_output_tokens: Option<f64>,
    pub total_cost_usd: f64,
    pub finish_reasons: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PathToolCallSummary {
    pub node_id: String,
    pub tool_name: String,
    pub call_count: u64,
    pub error_count: u64,
    pub avg_duration_ms: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PathEvalSummary {
    pub name: String,
    pub kind: EvalKind,
    pub count: u64,
    pub passed_count: u64,
    pub failed_count: u64,
    pub avg_score: Option<f64>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct PathCodeContext {
    pub services: Vec<String>,
    pub files: Vec<String>,
    pub functions: Vec<String>,
    pub capabilities: Vec<String>,
    pub models: Vec<String>,
    pub tools: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PathTraceEvalSummary {
    pub count: u64,
    pub passed_count: u64,
    pub failed_count: u64,
    pub avg_score: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PathTraceRef {
    pub trace_id: String,
    pub service_name: String,
    pub root_span_name: String,
    pub start_time_ns: i64,
    pub duration_ms: f64,
    pub status_code: i32,
    pub span_count: u64,
    pub llm_calls: u64,
    pub tool_calls: u64,
    pub total_tokens: u64,
    pub cost_usd: f64,
    pub eval_summary: Option<PathTraceEvalSummary>,
    pub output_label: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PathDetail {
    pub path: GraphPath,
    pub share_of_traces: f64,
    pub llm_calls: Vec<PathLlmCallSummary>,
    pub tool_calls: Vec<PathToolCallSummary>,
    pub evals: Vec<PathEvalSummary>,
    pub code_context: PathCodeContext,
    pub traces: Vec<PathTraceRef>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AmendStatus {
    Inserted,
    Updated,
    Unchanged,
    Skipped,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TraceAmendOutcome {
    pub trace_id: String,
    pub path_id: String,
    pub status: AmendStatus,
    pub revision: u64,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct AmendReport {
    pub scanned_traces: usize,
    pub amended_traces: usize,
    pub skipped_traces: usize,
    pub total_nodes: usize,
    pub total_edges: usize,
    pub total_paths: usize,
    pub revision: u64,
}

pub fn make_edge_id(from_node_id: &str, to_node_id: &str, kind: EdgeKind) -> String {
    format!("{from_node_id}->{to_node_id}:{}", kind.as_str())
}
