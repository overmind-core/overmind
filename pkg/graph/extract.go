package graph

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"math"
	"sort"
	"strconv"
	"strings"

	"github.com/overmind/tracing/tracetypes"
)

type ExtractedNodeObs struct {
	NodeID          string          `json:"node_id"`
	Label           string          `json:"label"`
	Kind            NodeKind        `json:"kind"`
	Services        []string        `json:"services"`
	SpanCount       uint64          `json:"span_count"`
	ErrorCount      uint64          `json:"error_count"`
	TotalDurationMs float64         `json:"total_duration_ms"`
	TotalTokens     uint64          `json:"total_tokens"`
	TotalCostUSD    float64         `json:"total_cost_usd"`
	IsEntry         bool            `json:"is_entry"`
	IsExit          bool            `json:"is_exit"`
	HasSelfLoop     bool            `json:"has_self_loop"`
	CodeContext     NodeCodeContext `json:"code_context"`
}

type ExtractedEdgeObs struct {
	EdgeID          string   `json:"edge_id"`
	FromNodeID      string   `json:"from_node_id"`
	ToNodeID        string   `json:"to_node_id"`
	Kind            EdgeKind `json:"kind"`
	TransitionCount uint64   `json:"transition_count"`
	IsLoop          bool     `json:"is_loop"`
	TotalGapMs      float64  `json:"total_gap_ms"`
}

type ExtractedLLMCall struct {
	NodeID        string   `json:"node_id"`
	Label         string   `json:"label"`
	Model         *string  `json:"model"`
	Error         bool     `json:"error"`
	DurationMs    float64  `json:"duration_ms"`
	InputTokens   *uint64  `json:"input_tokens"`
	OutputTokens  *uint64  `json:"output_tokens"`
	CostUSD       float64  `json:"cost_usd"`
	FinishReasons []string `json:"finish_reasons"`
}

type ExtractedToolCall struct {
	NodeID     string  `json:"node_id"`
	ToolName   string  `json:"tool_name"`
	Error      bool    `json:"error"`
	DurationMs float64 `json:"duration_ms"`
}

type ExtractedEval struct {
	Name   string   `json:"name"`
	Kind   EvalKind `json:"kind"`
	Passed *bool    `json:"passed"`
	Score  *float64 `json:"score"`
}

type ExtractedTrace struct {
	TraceID            string              `json:"trace_id"`
	ServiceName        string              `json:"service_name"`
	Services           []string            `json:"services"`
	RootSpanName       string              `json:"root_span_name"`
	StartTimeNs        int64               `json:"start_time_ns"`
	EndTimeNs          int64               `json:"end_time_ns"`
	DurationMs         float64             `json:"duration_ms"`
	StatusCode         int32               `json:"status_code"`
	SpanCount          uint64              `json:"span_count"`
	PathID             string              `json:"path_id"`
	Signature          string              `json:"signature"`
	CollapsedSignature string              `json:"collapsed_signature"`
	Steps              []PathStep          `json:"steps"`
	NodeIDs            []string            `json:"node_ids"`
	EdgeIDs            []string            `json:"edge_ids"`
	HasLoops           bool                `json:"has_loops"`
	LoopCount          uint32              `json:"loop_count"`
	MaxDepth           uint32              `json:"max_depth"`
	TotalTokens        uint64              `json:"total_tokens"`
	TotalCostUSD       float64             `json:"total_cost_usd"`
	OutputLabel        *string             `json:"output_label"`
	Nodes              []ExtractedNodeObs  `json:"nodes"`
	Edges              []ExtractedEdgeObs  `json:"edges"`
	LLMCalls           []ExtractedLLMCall  `json:"llm_calls"`
	ToolCalls          []ExtractedToolCall `json:"tool_calls"`
	Evals              []ExtractedEval     `json:"evals"`
	Fingerprint        string              `json:"fingerprint"`
}

type walkedSpan struct {
	spanIdx       int
	depth         uint32
	parentSpanIdx *int
	hasChildren   bool
}

type stepEntry struct {
	step          PathStep
	spanIdx       *int
	parentSpanIdx *int
	startTimeNs   int64
	endTimeNs     int64
}

type nodeAccum struct {
	label           string
	kind            NodeKind
	kindSet         bool
	services        map[string]struct{}
	spanCount       uint64
	errorCount      uint64
	totalDurationMs float64
	totalTokens     uint64
	totalCostUSD    float64
	isEntry         bool
	isExit          bool
	hasSelfLoop     bool
	filepaths       map[string]struct{}
	functions       map[string]struct{}
	namespaces      map[string]struct{}
	capabilities    map[string]struct{}
	models          map[string]struct{}
	tools           map[string]struct{}
	spanTypes       map[string]struct{}
}

func newNodeAccum() *nodeAccum {
	return &nodeAccum{
		services: map[string]struct{}{}, filepaths: map[string]struct{}{}, functions: map[string]struct{}{},
		namespaces: map[string]struct{}{}, capabilities: map[string]struct{}{}, models: map[string]struct{}{},
		tools: map[string]struct{}{}, spanTypes: map[string]struct{}{},
	}
}

type edgeAccum struct {
	from, to        string
	kind            EdgeKind
	kindSet         bool
	transitionCount uint64
	isLoop          bool
	totalGapMs      float64
}

func ExtractTrace(spans []tracetypes.SpanRecord) *ExtractedTrace {
	if len(spans) == 0 {
		return nil
	}
	traceID := spans[0].TraceID
	idToIdx := map[string]int{}
	for idx := range spans {
		span := &spans[idx]
		if existing, ok := idToIdx[span.SpanID]; ok {
			if span.StartTimeNs < spans[existing].StartTimeNs {
				idToIdx[span.SpanID] = idx
			}
		} else {
			idToIdx[span.SpanID] = idx
		}
	}
	children := map[int][]int{}
	parentOf := make([]*int, len(spans))
	var roots []int
	for idx := range spans {
		span := &spans[idx]
		var resolved *int
		if span.ParentSpanID != nil {
			pid := strings.TrimSpace(*span.ParentSpanID)
			if pid != "" && pid != span.SpanID {
				if pidx, ok := idToIdx[pid]; ok && pidx != idx {
					p := pidx
					resolved = &p
				}
			}
		}
		if resolved != nil {
			parentOf[idx] = resolved
			children[*resolved] = append(children[*resolved], idx)
		} else {
			roots = append(roots, idx)
		}
	}
	sortIdx := func(list []int) {
		sort.Slice(list, func(i, j int) bool {
			a, b := list[i], list[j]
			if spans[a].StartTimeNs != spans[b].StartTimeNs {
				return spans[a].StartTimeNs < spans[b].StartTimeNs
			}
			return spans[a].SpanID < spans[b].SpanID
		})
	}
	sortIdx(roots)
	for k, list := range children {
		sortIdx(list)
		children[k] = list
	}
	var walked []walkedSpan
	visited := map[int]struct{}{}
	var dfs func(idx int, depth uint32, parent *int)
	dfs = func(idx int, depth uint32, parent *int) {
		if _, ok := visited[idx]; ok {
			return
		}
		visited[idx] = struct{}{}
		childList := children[idx]
		walked = append(walked, walkedSpan{spanIdx: idx, depth: depth, parentSpanIdx: parent, hasChildren: len(childList) > 0})
		p := idx
		for _, child := range childList {
			dfs(child, depth+1, &p)
		}
	}
	for _, root := range roots {
		dfs(root, 0, nil)
	}
	if len(visited) < len(spans) {
		var remaining []int
		for idx := range spans {
			if _, ok := visited[idx]; !ok {
				remaining = append(remaining, idx)
			}
		}
		sortIdx(remaining)
		for _, idx := range remaining {
			if _, ok := visited[idx]; !ok {
				dfs(idx, 0, nil)
			}
		}
	}
	canonical := make([][3]string, len(walked))
	kinds := make([]NodeKind, len(walked))
	var lastLLM *int
	for i, w := range walked {
		id, label, kind := CanonicalizeSpan(&spans[w.spanIdx])
		canonical[i] = [3]string{id, label, string(kind)}
		kinds[i] = kind
		if kind == NodeLLM {
			pos := i
			lastLLM = &pos
		}
	}
	lastWalk := len(walked) - 1
	spanToNode := map[int]string{}
	for i, w := range walked {
		spanToNode[w.spanIdx] = canonical[i][0]
	}
	var steps []stepEntry
	visitedNodes := map[string]struct{}{}
	nodeAcc := map[string]*nodeAccum{}
	var llmCalls []ExtractedLLMCall
	var toolCalls []ExtractedToolCall
	var evals []ExtractedEval
	services := map[string]struct{}{}
	anyErrorRoot := false
	ensure := func(id string) *nodeAccum {
		if nodeAcc[id] == nil {
			nodeAcc[id] = newNodeAccum()
		}
		return nodeAcc[id]
	}
	for pos, w := range walked {
		span := &spans[w.spanIdx]
		nodeID, label := canonical[pos][0], canonical[pos][1]
		kind := kinds[pos]
		durationMs := spanDurationMs(span)
		tokens := spanTotalTokens(span)
		cost := spanCostUSD(span)
		isError := span.StatusCode == 2
		if w.depth == 0 && isError {
			anyErrorRoot = true
		}
		if strings.TrimSpace(span.ServiceName) != "" {
			services[strings.TrimSpace(span.ServiceName)] = struct{}{}
		}
		_, loopBack := visitedNodes[nodeID]
		visitedNodes[nodeID] = struct{}{}
		si := w.spanIdx
		steps = append(steps, stepEntry{
			step:    PathStep{StepIndex: uint32(len(steps)), NodeID: nodeID, Label: label, Kind: kind, Depth: w.depth, IsLoopBack: loopBack},
			spanIdx: &si, parentSpanIdx: w.parentSpanIdx, startTimeNs: span.StartTimeNs,
			endTimeNs: max64(span.EndTimeNs, span.StartTimeNs),
		})
		entry := ensure(nodeID)
		if entry.label == "" {
			entry.label = label
			entry.kind = kind
			entry.kindSet = true
		}
		if strings.TrimSpace(span.ServiceName) != "" {
			entry.services[strings.TrimSpace(span.ServiceName)] = struct{}{}
		}
		entry.spanCount++
		if isError {
			entry.errorCount++
		}
		entry.totalDurationMs += durationMs
		entry.totalTokens += tokens
		entry.totalCostUSD += cost
		collectCodeContext(span, entry)
		if kind == NodeLLM {
			model := spanModel(span)
			llmCalls = append(llmCalls, ExtractedLLMCall{
				NodeID: nodeID, Label: label, Model: model, Error: isError, DurationMs: durationMs,
				InputTokens:  spanAttrU64(span, tracetypes.GenAIUsageInputTokens),
				OutputTokens: spanAttrU64(span, tracetypes.GenAIUsageOutputTokens),
				CostUSD:      cost, FinishReasons: spanFinishReasons(span),
			})
		} else if kind == NodeTool {
			toolCalls = append(toolCalls, ExtractedToolCall{NodeID: nodeID, ToolName: label, Error: isError, DurationMs: durationMs})
		}
		evals = append(evals, extractSpanEvals(span)...)
		if labelOut, ok := resolveSpanOutputLabel(span, kind, w.hasChildren, pos == lastWalk, lastLLM != nil && pos == *lastLLM); ok {
			pushOutputStep(labelOut, w.depth, span, visitedNodes, &steps, ensure)
		}
	}
	if anyErrorRoot && (len(steps) == 0 || steps[len(steps)-1].step.Kind != NodeOutput) {
		lastSpan := &spans[walked[lastWalk].spanIdx]
		pushOutputStep("error", walked[lastWalk].depth, lastSpan, visitedNodes, &steps, ensure)
	}
	if len(steps) > 0 {
		ensure(steps[0].step.NodeID).isEntry = true
		ensure(steps[len(steps)-1].step.NodeID).isExit = true
	}
	edgeAcc := map[string]*edgeAccum{}
	var edgeOrder []string
	edgeSeen := map[string]struct{}{}
	record := func(from, to string, kind EdgeKind, isLoop bool, gap float64) {
		eid := MakeEdgeID(from, to, kind)
		if _, ok := edgeSeen[eid]; !ok {
			edgeSeen[eid] = struct{}{}
			edgeOrder = append(edgeOrder, eid)
		}
		acc := edgeAcc[eid]
		if acc == nil {
			acc = &edgeAccum{}
			edgeAcc[eid] = acc
		}
		if acc.from == "" {
			acc.from, acc.to, acc.kind, acc.kindSet = from, to, kind, true
		}
		acc.transitionCount++
		acc.isLoop = acc.isLoop || isLoop
		acc.totalGapMs += gap
		if from == to {
			ensure(from).hasSelfLoop = true
		}
	}
	for i := 1; i < len(steps); i++ {
		prev, curr := &steps[i-1], &steps[i]
		directChild := curr.spanIdx != nil && curr.parentSpanIdx != nil && prev.spanIdx != nil && *curr.parentSpanIdx == *prev.spanIdx
		var kind EdgeKind
		isLoop := false
		switch {
		case curr.step.Kind == NodeOutput:
			kind = EdgeOutput
			isLoop = curr.step.IsLoopBack
		case curr.step.IsLoopBack:
			kind = EdgeLoop
			isLoop = true
		case directChild:
			kind = EdgeChild
		default:
			kind = EdgeNext
		}
		var gap float64
		if kind == EdgeChild {
			gap = float64(max64(curr.startTimeNs-prev.startTimeNs, 0)) / 1e6
		} else {
			gap = float64(max64(curr.startTimeNs-prev.endTimeNs, 0)) / 1e6
		}
		record(prev.step.NodeID, curr.step.NodeID, kind, isLoop, gap)
		if curr.spanIdx != nil && curr.parentSpanIdx != nil && (prev.spanIdx == nil || *prev.spanIdx != *curr.parentSpanIdx) {
			if parentNode, ok := spanToNode[*curr.parentSpanIdx]; ok {
				parentSpan := &spans[*curr.parentSpanIdx]
				currSpan := &spans[*curr.spanIdx]
				childGap := float64(max64(currSpan.StartTimeNs-parentSpan.StartTimeNs, 0)) / 1e6
				record(parentNode, curr.step.NodeID, EdgeChild, parentNode == curr.step.NodeID, childGap)
			}
		}
	}
	pathSteps := make([]PathStep, len(steps))
	for i := range steps {
		pathSteps[i] = steps[i].step
	}
	var nodeIDs []string
	seenN := map[string]struct{}{}
	for _, s := range pathSteps {
		if _, ok := seenN[s.NodeID]; !ok {
			seenN[s.NodeID] = struct{}{}
			nodeIDs = append(nodeIDs, s.NodeID)
		}
	}
	var loopCount uint32
	var maxDepth uint32
	hasLoopEdge := false
	for _, s := range pathSteps {
		if s.IsLoopBack {
			loopCount++
		}
		if s.Depth > maxDepth {
			maxDepth = s.Depth
		}
	}
	for _, e := range edgeAcc {
		if e.isLoop {
			hasLoopEdge = true
		}
	}
	startNs := spans[0].StartTimeNs
	endNs := max64(spans[0].EndTimeNs, spans[0].StartTimeNs)
	var sumDur int64
	var tokens uint64
	var cost float64
	status := int32(0)
	sawOK := false
	for i := range spans {
		s := &spans[i]
		if s.StartTimeNs < startNs {
			startNs = s.StartTimeNs
		}
		en := max64(s.EndTimeNs, s.StartTimeNs)
		if en > endNs {
			endNs = en
		}
		if s.DurationNs > 0 {
			sumDur += s.DurationNs
		}
		tokens += spanTotalTokens(s)
		cost += spanCostUSD(s)
		if s.StatusCode == 2 {
			status = 2
		} else if s.StatusCode == 1 {
			sawOK = true
		}
	}
	if status != 2 && sawOK {
		status = 1
	}
	var durationMs float64
	if endNs > startNs {
		durationMs = float64(endNs-startNs) / 1e6
	} else {
		durationMs = float64(sumDur) / 1e6
	}
	root := &spans[walked[0].spanIdx]
	serviceName := strings.TrimSpace(root.ServiceName)
	if serviceName == "" {
		serviceName = firstSorted(services)
		if serviceName == "" {
			serviceName = "unknown"
		}
	}
	if len(services) == 0 {
		services[serviceName] = struct{}{}
	}
	var outputLabel *string
	for i := len(pathSteps) - 1; i >= 0; i-- {
		if pathSteps[i].Kind == NodeOutput {
			l := pathSteps[i].Label
			outputLabel = &l
			break
		}
	}
	nodeIDsSorted := sortedKeys(nodeAcc)
	nodes := make([]ExtractedNodeObs, 0, len(nodeIDsSorted))
	for _, id := range nodeIDsSorted {
		acc := nodeAcc[id]
		kind := NodeSpan
		if acc.kindSet {
			kind = acc.kind
		}
		nodes = append(nodes, ExtractedNodeObs{
			NodeID: id, Label: acc.label, Kind: kind, Services: setSlice(acc.services),
			SpanCount: acc.spanCount, ErrorCount: acc.errorCount, TotalDurationMs: acc.totalDurationMs,
			TotalTokens: acc.totalTokens, TotalCostUSD: roundUSD(acc.totalCostUSD),
			IsEntry: acc.isEntry, IsExit: acc.isExit, HasSelfLoop: acc.hasSelfLoop,
			CodeContext: NodeCodeContext{
				Filepaths: setSlice(acc.filepaths), Functions: setSlice(acc.functions), Namespaces: setSlice(acc.namespaces),
				Capabilities: setSlice(acc.capabilities), Models: setSlice(acc.models), Tools: setSlice(acc.tools), SpanTypes: setSlice(acc.spanTypes),
			},
		})
	}
	edgeIDs := sortedKeysEdge(edgeAcc)
	edges := make([]ExtractedEdgeObs, 0, len(edgeIDs))
	for _, id := range edgeIDs {
		acc := edgeAcc[id]
		kind := EdgeNext
		if acc.kindSet {
			kind = acc.kind
		}
		edges = append(edges, ExtractedEdgeObs{
			EdgeID: id, FromNodeID: acc.from, ToNodeID: acc.to, Kind: kind,
			TransitionCount: acc.transitionCount, IsLoop: acc.isLoop, TotalGapMs: acc.totalGapMs,
		})
	}
	extracted := &ExtractedTrace{
		TraceID: traceID, ServiceName: serviceName, Services: setSlice(services),
		RootSpanName: root.Name, StartTimeNs: startNs, EndTimeNs: endNs, DurationMs: durationMs,
		StatusCode: status, SpanCount: uint64(len(spans)), PathID: ComputePathID(pathSteps),
		Signature: BuildSignature(pathSteps), CollapsedSignature: BuildCollapsedSignature(pathSteps),
		Steps: pathSteps, NodeIDs: nodeIDs, EdgeIDs: edgeOrder,
		HasLoops: loopCount > 0 || hasLoopEdge, LoopCount: loopCount, MaxDepth: maxDepth,
		TotalTokens: tokens, TotalCostUSD: roundUSD(cost), OutputLabel: outputLabel,
		Nodes: nodes, Edges: edges, LLMCalls: llmCalls, ToolCalls: toolCalls, Evals: evals,
	}
	extracted.Fingerprint = fingerprint(extracted)
	return extracted
}

func pushOutputStep(raw string, depth uint32, span *tracetypes.SpanRecord, visited map[string]struct{}, steps *[]stepEntry, ensure func(string) *nodeAccum) {
	label := strings.TrimSpace(raw)
	if label == "" {
		return
	}
	nodeID := "output:" + label
	_, loopBack := visited[nodeID]
	visited[nodeID] = struct{}{}
	endNs := max64(span.EndTimeNs, span.StartTimeNs)
	*steps = append(*steps, stepEntry{
		step:        PathStep{StepIndex: uint32(len(*steps)), NodeID: nodeID, Label: label, Kind: NodeOutput, Depth: depth, IsLoopBack: loopBack},
		startTimeNs: endNs, endTimeNs: endNs,
	})
	entry := ensure(nodeID)
	if entry.label == "" {
		entry.label = label
		entry.kind = NodeOutput
		entry.kindSet = true
	}
	if strings.TrimSpace(span.ServiceName) != "" {
		entry.services[strings.TrimSpace(span.ServiceName)] = struct{}{}
	}
	entry.spanCount++
	entry.isExit = true
	if strings.EqualFold(label, "error") || span.StatusCode == 2 {
		entry.errorCount++
	}
}

func CanonicalizeSpan(span *tracetypes.SpanRecord) (string, string, NodeKind) {
	name := strings.TrimSpace(span.Name)
	if name == "" {
		name = "unnamed"
	}
	attrs := span.Attributes
	spanType := strings.ToLower(attrStr(attrs, tracetypes.OvermindSpanType))
	op := strings.ToLower(attrStr(attrs, tracetypes.GenAIOperationName))
	tool := attrStr(attrs, tracetypes.GenAIToolName)
	hasModel := spanModel(span) != nil
	if tool != "" || spanType == "tool" || op == "execute_tool" || op == "tool" || op == "tool_call" {
		label := tool
		if label == "" {
			label = name
		}
		return "tool:" + label, label, NodeTool
	}
	if spanType == "llm" || hasModel || oneOf(op, "chat", "generate_content", "embeddings", "llm", "generation", "completion", "text_completion", "decisions") {
		return "llm:" + name, name, NodeLLM
	}
	if spanType == "agent" || oneOf(op, "invoke_agent", "agent", "entry_point") {
		return "agent:" + name, name, NodeAgent
	}
	if spanType == "retrieval" || op == "retriever" || op == "retrieval" {
		return "retrieval:" + name, name, NodeRetrieval
	}
	if oneOf(spanType, "chain", "workflow", "graph", "task") || oneOf(op, "chain", "workflow", "graph", "task") {
		return "chain:" + name, name, NodeChain
	}
	return "span:" + name, name, NodeSpan
}

func resolveSpanOutputLabel(span *tracetypes.SpanRecord, kind NodeKind, hasChildren, isLast, isLastLLM bool) (string, bool) {
	for _, key := range []string{"overmind.output.label", "overmind.outcome", "output.label"} {
		if v := attrStr(span.Attributes, key); v != "" {
			return v, true
		}
	}
	reasons := spanFinishReasons(span)
	var abnormal, terminal string
	for _, r := range reasons {
		if abnormal == "" && isAbnormalFinish(r) {
			abnormal = r
		}
		if terminal == "" && isTerminalFinish(r) {
			terminal = r
		}
	}
	if kind == NodeLLM && !hasChildren {
		if abnormal != "" {
			return abnormal, true
		}
		if (isLast || isLastLLM) && terminal != "" {
			return terminal, true
		}
	}
	if isLast {
		if span.StatusCode == 2 {
			return "error", true
		}
		if abnormal != "" {
			return abnormal, true
		}
		if terminal != "" {
			return terminal, true
		}
	}
	return "", false
}

func isAbnormalFinish(reason string) bool {
	switch reason {
	case "length", "max_tokens", "content_filter", "safety", "refusal", "error":
		return true
	default:
		return false
	}
}

func isTerminalFinish(reason string) bool {
	switch reason {
	case "stop", "end_turn", "stop_sequence", "completed":
		return true
	default:
		return false
	}
}

func collectCodeContext(span *tracetypes.SpanRecord, node *nodeAccum) {
	m := span.Attributes
	for _, key := range []string{"code.filepath", "code.file.path"} {
		if v := attrStr(m, key); v != "" {
			node.filepaths[v] = struct{}{}
		}
	}
	for _, key := range []string{"code.function", "code.function.name"} {
		if v := attrStr(m, key); v != "" {
			node.functions[v] = struct{}{}
		}
	}
	for _, key := range []string{"code.namespace", "overmind.agent.name"} {
		if v := attrStr(m, key); v != "" {
			node.namespaces[v] = struct{}{}
		}
	}
	if v := attrStr(m, "overmind.capability.id"); v != "" {
		node.capabilities[v] = struct{}{}
	}
	if v := attrStr(m, tracetypes.GenAIToolName); v != "" {
		node.tools[v] = struct{}{}
	}
	if v := attrStr(m, tracetypes.OvermindSpanType); v != "" {
		node.spanTypes[strings.ToLower(v)] = struct{}{}
	}
	for _, key := range []string{tracetypes.GenAIResponseModel, tracetypes.GenAIRequestModel} {
		if v := attrStr(m, key); v != "" {
			node.models[v] = struct{}{}
		}
	}
	r := span.ResourceAttrs
	if v := attrStr(r, "overmind.capability.id"); v != "" {
		node.capabilities[v] = struct{}{}
	}
	if v := attrStr(r, "overmind.agent.name"); v != "" {
		node.namespaces[v] = struct{}{}
	}
	if model := span.Usage.Model; model != nil && strings.TrimSpace(*model) != "" {
		node.models[strings.TrimSpace(*model)] = struct{}{}
	}
}

func extractSpanEvals(span *tracetypes.SpanRecord) []ExtractedEval {
	var out []ExtractedEval
	if attrs := span.Attributes; attrs != nil {
		for _, key := range tracetypes.SortedKeys(attrs) {
			value := attrs[key]
			if key == tracetypes.OvermindExpectations {
				out = append(out, extractExpectations(value)...)
				continue
			}
			if rest, ok := strings.CutPrefix(key, tracetypes.OvermindScorePrefix); ok {
				name := strings.TrimSpace(rest)
				if name == "" {
					name = "score"
				}
				if score, ok := tracetypes.AsF64(value); ok {
					s := score
					out = append(out, ExtractedEval{Name: name, Kind: EvalScore, Score: &s})
				} else if b, ok := tracetypes.AsBool(value); ok {
					pb := b
					out = append(out, ExtractedEval{Name: name, Kind: EvalScore, Passed: &pb})
				}
				continue
			}
			if rest, ok := strings.CutPrefix(key, tracetypes.OvermindFeedbackPrefix); ok {
				field := strings.ToLower(strings.TrimSpace(rest))
				if isFeedbackMeta(field) {
					continue
				}
				name := strings.TrimSpace(rest)
				if name == "" {
					name = "feedback"
				}
				if passed, score, ok := parseFeedbackValue(value); ok {
					out = append(out, ExtractedEval{Name: name, Kind: EvalFeedback, Passed: passed, Score: score})
				}
				continue
			}
			lower := strings.ToLower(key)
			numeric := lower == "exgentic.reward" || lower == "reward" || lower == "score" || (tracetypes.IsScoreKey(lower) && !strings.Contains(lower, "feedback"))
			if numeric {
				if score, ok := tracetypes.AsF64(value); ok {
					name := strings.TrimPrefix(key, "eval.")
					s := score
					out = append(out, ExtractedEval{Name: name, Kind: EvalScore, Score: &s})
				}
			}
		}
	}
	for _, ev := range tracetypes.AsArray(span.Events) {
		obj := tracetypes.AsObject(ev)
		if obj == nil {
			continue
		}
		evName := ""
		if s, ok := obj["name"].(string); ok {
			evName = strings.TrimSpace(s)
		}
		evLower := strings.ToLower(evName)
		evAttrs := tracetypes.AsObject(obj["attributes"])
		if evLower == "overmind.score" || strings.HasPrefix(evLower, "overmind.score.") || evLower == "eval" || evLower == "score" {
			if evAttrs == nil {
				continue
			}
			var score *float64
			if v, ok := evAttrs["score"]; ok {
				if n, ok := tracetypes.AsF64(v); ok {
					score = &n
				}
			}
			if score == nil {
				if v, ok := evAttrs["value"]; ok {
					if n, ok := tracetypes.AsF64(v); ok {
						score = &n
					}
				}
			}
			var passed *bool
			if b, ok := tracetypes.AsBool(evAttrs["passed"]); ok {
				passed = &b
			}
			if score != nil || passed != nil {
				name := attrStr(evAttrs, "name")
				if name == "" {
					name = strings.TrimPrefix(evName, "overmind.score.")
				}
				if name == "" {
					name = "score"
				}
				out = append(out, ExtractedEval{Name: name, Kind: EvalScore, Passed: passed, Score: score})
			}
		} else if evLower == "overmind.feedback" || strings.HasPrefix(evLower, "overmind.feedback.") {
			if evAttrs == nil {
				continue
			}
			var score *float64
			if v, ok := evAttrs["score"]; ok {
				if n, ok := tracetypes.AsF64(v); ok {
					score = &n
				}
			}
			if score == nil {
				if v, ok := evAttrs["value"]; ok {
					if n, ok := tracetypes.AsF64(v); ok {
						score = &n
					}
				}
			}
			var passed *bool
			if b, ok := tracetypes.AsBool(evAttrs["passed"]); ok {
				passed = &b
			} else if b, ok := parseFeedbackSentiment(evAttrs["rating"]); ok {
				passed = &b
			} else if b, ok := parseFeedbackSentiment(evAttrs["thumbs"]); ok {
				passed = &b
			}
			if score != nil || passed != nil {
				name := attrStr(evAttrs, "name")
				if name == "" {
					name = strings.TrimPrefix(evName, "overmind.feedback.")
				}
				if name == "" {
					name = "feedback"
				}
				out = append(out, ExtractedEval{Name: name, Kind: EvalFeedback, Passed: passed, Score: score})
			}
		} else if evLower == tracetypes.OvermindExpectations && evAttrs != nil {
			val, ok := evAttrs["expectations"]
			if !ok {
				val = evAttrs["items"]
			}
			if val != nil {
				out = append(out, extractExpectations(val)...)
			}
		}
	}
	return out
}

func extractExpectations(value any) []ExtractedEval {
	var items []any
	switch v := value.(type) {
	case []any:
		items = v
	case string:
		var parsed any
		if json.Unmarshal([]byte(v), &parsed) != nil {
			return nil
		}
		arr, ok := parsed.([]any)
		if !ok {
			return nil
		}
		items = arr
	default:
		return nil
	}
	var out []ExtractedEval
	for _, item := range items {
		obj := tracetypes.AsObject(item)
		if obj == nil {
			continue
		}
		name := attrStr(obj, "name")
		if name == "" {
			name = attrStr(obj, "id")
		}
		if name == "" {
			name = "expectation"
		}
		var passed *bool
		if b, ok := tracetypes.AsBool(obj["passed"]); ok {
			passed = &b
		} else if s := attrStr(obj, "status"); s != "" {
			switch strings.ToLower(s) {
			case "passed", "pass", "ok", "true", "success":
				t := true
				passed = &t
			case "failed", "fail", "error", "false":
				f := false
				passed = &f
			}
		}
		var score *float64
		if n, ok := tracetypes.AsF64(obj["score"]); ok {
			score = &n
		}
		if passed != nil || score != nil {
			out = append(out, ExtractedEval{Name: name, Kind: EvalExpectation, Passed: passed, Score: score})
		}
	}
	return out
}

func isFeedbackMeta(field string) bool {
	switch field {
	case "comment", "reason", "user_id", "user", "timestamp", "id", "note", "text", "source":
		return true
	default:
		return false
	}
}

func parseFeedbackValue(value any) (*bool, *float64, bool) {
	if b, ok := tracetypes.AsBool(value); ok {
		return &b, nil, true
	}
	if _, isNum := value.(float64); isNum || isInt(value) {
		if n, ok := tracetypes.AsF64(value); ok {
			return nil, &n, true
		}
	}
	if s, ok := value.(string); ok {
		if b, ok := parseFeedbackSentiment(value); ok {
			return &b, nil, true
		}
		if n, err := parseFloat(strings.TrimSpace(s)); err == nil {
			return nil, &n, true
		}
	}
	return nil, nil, false
}

func parseFeedbackSentiment(value any) (bool, bool) {
	if b, ok := tracetypes.AsBool(value); ok {
		return b, true
	}
	s, ok := value.(string)
	if !ok {
		return false, false
	}
	switch strings.ToLower(strings.TrimSpace(s)) {
	case "thumbs_up", "thumbsup", "up", "positive", "good", "like", "pass", "passed", "yes", "true":
		return true, true
	case "thumbs_down", "thumbsdown", "down", "negative", "bad", "dislike", "fail", "failed", "no", "false":
		return false, true
	default:
		return false, false
	}
}

func spanDurationMs(span *tracetypes.SpanRecord) float64 {
	ns := span.DurationNs
	if ns <= 0 {
		ns = max64(span.EndTimeNs-span.StartTimeNs, 0)
	}
	return float64(ns) / 1e6
}

func spanTotalTokens(span *tracetypes.SpanRecord) uint64 {
	if span.Usage.TotalTokens != nil && *span.Usage.TotalTokens > 0 {
		return uint64(*span.Usage.TotalTokens)
	}
	if span.Usage.TotalTokens != nil && *span.Usage.TotalTokens == 0 {
		return 0
	}
	if n := spanAttrU64(span, tracetypes.GenAIUsageTotalTokens); n != nil {
		return *n
	}
	in, out := uint64(0), uint64(0)
	if n := spanAttrU64(span, tracetypes.GenAIUsageInputTokens); n != nil {
		in = *n
	}
	if n := spanAttrU64(span, tracetypes.GenAIUsageOutputTokens); n != nil {
		out = *n
	}
	return in + out
}

func spanCostUSD(span *tracetypes.SpanRecord) float64 {
	if span.Usage.Cost != nil && !math.IsNaN(*span.Usage.Cost) && !math.IsInf(*span.Usage.Cost, 0) && *span.Usage.Cost >= 0 {
		return *span.Usage.Cost
	}
	if n, ok := tracetypes.AsF64(span.Attributes[tracetypes.OvermindCost]); ok && n >= 0 {
		return n
	}
	return 0
}

func spanModel(span *tracetypes.SpanRecord) *string {
	if span.Usage.Model != nil && strings.TrimSpace(*span.Usage.Model) != "" {
		s := strings.TrimSpace(*span.Usage.Model)
		return &s
	}
	for _, key := range []string{tracetypes.GenAIResponseModel, tracetypes.GenAIRequestModel} {
		if v := attrStr(span.Attributes, key); v != "" {
			return &v
		}
	}
	return nil
}

func spanAttrU64(span *tracetypes.SpanRecord, key string) *uint64 {
	if span.Usage.Slice != nil {
		if n, ok := tracetypes.AsF64(span.Usage.Slice[key]); ok && n >= 0 {
			v := uint64(math.Round(n))
			return &v
		}
	}
	if n, ok := tracetypes.AsF64(span.Attributes[key]); ok && n >= 0 {
		v := uint64(math.Round(n))
		return &v
	}
	return nil
}

func spanFinishReasons(span *tracetypes.SpanRecord) []string {
	val, ok := span.Attributes[tracetypes.GenAIResponseFinishReasons]
	if !ok {
		return nil
	}
	set := map[string]struct{}{}
	switch v := val.(type) {
	case string:
		s := strings.TrimSpace(v)
		if s != "" {
			set[strings.ToLower(s)] = struct{}{}
		}
	case []any:
		for _, item := range v {
			if s, ok := item.(string); ok && strings.TrimSpace(s) != "" {
				set[strings.ToLower(strings.TrimSpace(s))] = struct{}{}
			}
		}
	}
	return setSlice(set)
}

func attrStr(m map[string]any, key string) string {
	if m == nil {
		return ""
	}
	s, ok := tracetypes.NonEmptyString(m[key])
	if !ok {
		return ""
	}
	return s
}

func BuildSignature(steps []PathStep) string {
	parts := make([]string, len(steps))
	for i := range steps {
		parts[i] = stepDisplay(&steps[i])
	}
	return strings.Join(parts, " -> ")
}

func BuildCollapsedSignature(steps []PathStep) string {
	var parts []string
	for i := 0; i < len(steps); {
		count := 1
		for i+count < len(steps) && steps[i+count].NodeID == steps[i].NodeID {
			count++
		}
		token := stepDisplay(&steps[i])
		if count > 1 {
			token += "+"
		}
		parts = append(parts, token)
		i += count
	}
	return strings.Join(parts, " -> ")
}

func ComputePathID(steps []PathStep) string {
	var b strings.Builder
	for i, step := range steps {
		if i > 0 {
			b.WriteByte('\x1f')
		}
		b.WriteString(step.NodeID)
	}
	return sha256Hex(b.String())
}

func stepDisplay(step *PathStep) string {
	switch step.Kind {
	case NodeTool:
		if strings.HasPrefix(step.Label, "tool:") {
			return step.Label
		}
		return "tool:" + step.Label
	case NodeOutput:
		if strings.HasPrefix(step.Label, "output:") {
			return step.Label
		}
		return "output:" + step.Label
	default:
		return step.Label
	}
}

func fingerprint(trace *ExtractedTrace) string {
	cp := *trace
	cp.Fingerprint = ""
	b, _ := json.Marshal(&cp)
	return sha256Hex(string(b))
}

func sha256Hex(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

func roundUSD(v float64) float64 { return tracetypes.Round1e6(v) }

func setSlice(m map[string]struct{}) []string {
	if len(m) == 0 {
		return []string{}
	}
	return sortedKeySet(m)
}

func sortedKeySet(m map[string]struct{}) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func sortedKeys(m map[string]*nodeAccum) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func sortedKeysEdge(m map[string]*edgeAccum) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func firstSorted(m map[string]struct{}) string {
	s := sortedKeySet(m)
	if len(s) == 0 {
		return ""
	}
	return s[0]
}

func oneOf(v string, opts ...string) bool {
	for _, o := range opts {
		if v == o {
			return true
		}
	}
	return false
}

func max64(a, b int64) int64 {
	if a > b {
		return a
	}
	return b
}

func isInt(v any) bool {
	switch v.(type) {
	case int, int64, int32:
		return true
	default:
		return false
	}
}

func parseFloat(s string) (float64, error) {
	return strconv.ParseFloat(s, 64)
}
