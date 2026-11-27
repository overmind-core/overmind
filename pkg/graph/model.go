package graph

import "fmt"

type NodeKind string

const (
	NodeAgent     NodeKind = "agent"
	NodeLLM       NodeKind = "llm"
	NodeTool      NodeKind = "tool"
	NodeChain     NodeKind = "chain"
	NodeRetrieval NodeKind = "retrieval"
	NodeSpan      NodeKind = "span"
	NodeOutput    NodeKind = "output"
)

func ParseNodeKind(value string) (NodeKind, bool) {
	switch NodeKind(value) {
	case NodeAgent, NodeLLM, NodeTool, NodeChain, NodeRetrieval, NodeSpan, NodeOutput:
		return NodeKind(value), true
	default:
		return "", false
	}
}

type EdgeKind string

const (
	EdgeNext   EdgeKind = "next"
	EdgeChild  EdgeKind = "child"
	EdgeLoop   EdgeKind = "loop"
	EdgeOutput EdgeKind = "output"
)

type EvalKind string

const (
	EvalScore       EvalKind = "score"
	EvalExpectation EvalKind = "expectation"
	EvalFeedback    EvalKind = "feedback"
)

type NodeCodeContext struct {
	Filepaths    []string `json:"filepaths"`
	Functions    []string `json:"functions"`
	Namespaces   []string `json:"namespaces"`
	Capabilities []string `json:"capabilities"`
	Models       []string `json:"models"`
	Tools        []string `json:"tools"`
	SpanTypes    []string `json:"span_types"`
}

type GraphNode struct {
	NodeID        string          `json:"node_id"`
	Label         string          `json:"label"`
	Kind          NodeKind        `json:"kind"`
	Services      []string        `json:"services"`
	SpanCount     uint64          `json:"span_count"`
	TraceCount    uint64          `json:"trace_count"`
	ErrorCount    uint64          `json:"error_count"`
	AvgDurationMs float64         `json:"avg_duration_ms"`
	TotalTokens   uint64          `json:"total_tokens"`
	TotalCostUSD  float64         `json:"total_cost_usd"`
	IsEntry       bool            `json:"is_entry"`
	IsExit        bool            `json:"is_exit"`
	HasSelfLoop   bool            `json:"has_self_loop"`
	CodeContext   NodeCodeContext `json:"code_context"`
}

type GraphEdge struct {
	EdgeID          string   `json:"edge_id"`
	FromNodeID      string   `json:"from_node_id"`
	ToNodeID        string   `json:"to_node_id"`
	Kind            EdgeKind `json:"kind"`
	TransitionCount uint64   `json:"transition_count"`
	TraceCount      uint64   `json:"trace_count"`
	IsLoop          bool     `json:"is_loop"`
	AvgGapMs        float64  `json:"avg_gap_ms"`
}

type PathStep struct {
	StepIndex  uint32   `json:"step_index"`
	NodeID     string   `json:"node_id"`
	Label      string   `json:"label"`
	Kind       NodeKind `json:"kind"`
	Depth      uint32   `json:"depth"`
	IsLoopBack bool     `json:"is_loop_back"`
}

type GraphPath struct {
	PathID             string     `json:"path_id"`
	Signature          string     `json:"signature"`
	CollapsedSignature string     `json:"collapsed_signature"`
	Steps              []PathStep `json:"steps"`
	NodeIDs            []string   `json:"node_ids"`
	EdgeIDs            []string   `json:"edge_ids"`
	HasLoops           bool       `json:"has_loops"`
	LoopCount          uint32     `json:"loop_count"`
	MaxDepth           uint32     `json:"max_depth"`
	Services           []string   `json:"services"`
	TraceCount         uint64     `json:"trace_count"`
	ErrorCount         uint64     `json:"error_count"`
	AvgDurationMs      float64    `json:"avg_duration_ms"`
	P95DurationMs      float64    `json:"p95_duration_ms"`
	TotalTokens        uint64     `json:"total_tokens"`
	TotalCostUSD       float64    `json:"total_cost_usd"`
	LLMCallCount       uint64     `json:"llm_call_count"`
	ToolCallCount      uint64     `json:"tool_call_count"`
	EvalCount          uint64     `json:"eval_count"`
	AvgEvalScore       *float64   `json:"avg_eval_score"`
	FirstSeenNs        int64      `json:"first_seen_ns"`
	LastSeenNs         int64      `json:"last_seen_ns"`
}

type CodebaseContext struct {
	Services        []string `json:"services"`
	Entrypoints     []string `json:"entrypoints"`
	Exits           []string `json:"exits"`
	Models          []string `json:"models"`
	Tools           []string `json:"tools"`
	CodeFiles       []string `json:"code_files"`
	CodeFunctions   []string `json:"code_functions"`
	Capabilities    []string `json:"capabilities"`
	LoopNodes       []string `json:"loop_nodes"`
	TotalTraces     uint64   `json:"total_traces"`
	TotalSpans      uint64   `json:"total_spans"`
	TotalPaths      uint64   `json:"total_paths"`
	Revision        uint64   `json:"revision"`
	LastAmendedAtNs int64    `json:"last_amended_at_ns"`
}

type ExecutionGraph struct {
	Nodes   []GraphNode     `json:"nodes"`
	Edges   []GraphEdge     `json:"edges"`
	Paths   []GraphPath     `json:"paths"`
	Context CodebaseContext `json:"context"`
}

type PathLLMCallSummary struct {
	NodeID          string   `json:"node_id"`
	Label           string   `json:"label"`
	Model           *string  `json:"model"`
	CallCount       uint64   `json:"call_count"`
	ErrorCount      uint64   `json:"error_count"`
	AvgDurationMs   float64  `json:"avg_duration_ms"`
	AvgInputTokens  *float64 `json:"avg_input_tokens"`
	AvgOutputTokens *float64 `json:"avg_output_tokens"`
	TotalCostUSD    float64  `json:"total_cost_usd"`
	FinishReasons   []string `json:"finish_reasons"`
}

type PathToolCallSummary struct {
	NodeID        string  `json:"node_id"`
	ToolName      string  `json:"tool_name"`
	CallCount     uint64  `json:"call_count"`
	ErrorCount    uint64  `json:"error_count"`
	AvgDurationMs float64 `json:"avg_duration_ms"`
}

type PathEvalSummary struct {
	Name        string   `json:"name"`
	Kind        EvalKind `json:"kind"`
	Count       uint64   `json:"count"`
	PassedCount uint64   `json:"passed_count"`
	FailedCount uint64   `json:"failed_count"`
	AvgScore    *float64 `json:"avg_score"`
}

type PathCodeContext struct {
	Services     []string `json:"services"`
	Files        []string `json:"files"`
	Functions    []string `json:"functions"`
	Capabilities []string `json:"capabilities"`
	Models       []string `json:"models"`
	Tools        []string `json:"tools"`
}

type PathTraceEvalSummary struct {
	Count       uint64   `json:"count"`
	PassedCount uint64   `json:"passed_count"`
	FailedCount uint64   `json:"failed_count"`
	AvgScore    *float64 `json:"avg_score"`
}

type PathTraceRef struct {
	TraceID      string                `json:"trace_id"`
	ServiceName  string                `json:"service_name"`
	RootSpanName string                `json:"root_span_name"`
	StartTimeNs  int64                 `json:"start_time_ns"`
	DurationMs   float64               `json:"duration_ms"`
	StatusCode   int32                 `json:"status_code"`
	SpanCount    uint64                `json:"span_count"`
	LLMCalls     uint64                `json:"llm_calls"`
	ToolCalls    uint64                `json:"tool_calls"`
	TotalTokens  uint64                `json:"total_tokens"`
	CostUSD      float64               `json:"cost_usd"`
	EvalSummary  *PathTraceEvalSummary `json:"eval_summary"`
	OutputLabel  *string               `json:"output_label"`
}

type PathDetail struct {
	Path          GraphPath             `json:"path"`
	ShareOfTraces float64               `json:"share_of_traces"`
	LLMCalls      []PathLLMCallSummary  `json:"llm_calls"`
	ToolCalls     []PathToolCallSummary `json:"tool_calls"`
	Evals         []PathEvalSummary     `json:"evals"`
	CodeContext   PathCodeContext       `json:"code_context"`
	Traces        []PathTraceRef        `json:"traces"`
}

type AmendStatus string

const (
	AmendInserted  AmendStatus = "inserted"
	AmendUpdated   AmendStatus = "updated"
	AmendUnchanged AmendStatus = "unchanged"
	AmendSkipped   AmendStatus = "skipped"
)

type TraceAmendOutcome struct {
	TraceID  string
	PathID   string
	Status   AmendStatus
	Revision uint64
}

type AmendReport struct {
	ScannedTraces int
	AmendedTraces int
	SkippedTraces int
	TotalNodes    int
	TotalEdges    int
	TotalPaths    int
	Revision      uint64
}

func MakeEdgeID(from, to string, kind EdgeKind) string {
	return fmt.Sprintf("%s->%s:%s", from, to, kind)
}
