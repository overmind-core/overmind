package graph

import (
	"math"
	"sort"
)

func AggregateTraces(traces []*ExtractedTrace, revision uint64, lastAmendedAtNs int64) ExecutionGraph {
	type nodeAgg struct {
		nodeAccum
		traceCount uint64
	}
	type edgeAgg struct {
		edgeAccum
		traceCount uint64
	}
	nodesM := map[string]*nodeAgg{}
	edgesM := map[string]*edgeAgg{}
	pathsM := map[string][]*ExtractedTrace{}
	services := map[string]struct{}{}
	var totalSpans uint64
	for _, trace := range traces {
		totalSpans += trace.SpanCount
		for _, svc := range trace.Services {
			services[svc] = struct{}{}
		}
		pathsM[trace.PathID] = append(pathsM[trace.PathID], trace)
		for i := range trace.Nodes {
			obs := &trace.Nodes[i]
			agg := nodesM[obs.NodeID]
			if agg == nil {
				agg = &nodeAgg{nodeAccum: *newNodeAccum()}
				nodesM[obs.NodeID] = agg
			}
			if agg.label == "" {
				agg.label = obs.Label
				agg.kind = obs.Kind
				agg.kindSet = true
			}
			for _, s := range obs.Services {
				agg.services[s] = struct{}{}
			}
			agg.spanCount += obs.SpanCount
			agg.traceCount++
			agg.errorCount += obs.ErrorCount
			agg.totalDurationMs += obs.TotalDurationMs
			agg.totalTokens += obs.TotalTokens
			agg.totalCostUSD += obs.TotalCostUSD
			agg.isEntry = agg.isEntry || obs.IsEntry
			agg.isExit = agg.isExit || obs.IsExit
			agg.hasSelfLoop = agg.hasSelfLoop || obs.HasSelfLoop
			addAll(agg.filepaths, obs.CodeContext.Filepaths)
			addAll(agg.functions, obs.CodeContext.Functions)
			addAll(agg.namespaces, obs.CodeContext.Namespaces)
			addAll(agg.capabilities, obs.CodeContext.Capabilities)
			addAll(agg.models, obs.CodeContext.Models)
			addAll(agg.tools, obs.CodeContext.Tools)
			addAll(agg.spanTypes, obs.CodeContext.SpanTypes)
		}
		for i := range trace.Edges {
			obs := &trace.Edges[i]
			agg := edgesM[obs.EdgeID]
			if agg == nil {
				agg = &edgeAgg{}
				edgesM[obs.EdgeID] = agg
			}
			if agg.from == "" {
				agg.from = obs.FromNodeID
				agg.to = obs.ToNodeID
				agg.kind = obs.Kind
				agg.kindSet = true
			}
			agg.transitionCount += obs.TransitionCount
			agg.traceCount++
			agg.isLoop = agg.isLoop || obs.IsLoop
			agg.totalGapMs += obs.TotalGapMs
		}
	}
	var nodes []GraphNode
	for id, agg := range nodesM {
		avg := 0.0
		if agg.spanCount > 0 {
			avg = agg.totalDurationMs / float64(agg.spanCount)
		}
		kind := NodeSpan
		if agg.kindSet {
			kind = agg.kind
		}
		nodes = append(nodes, GraphNode{
			NodeID: id, Label: agg.label, Kind: kind, Services: setSlice(agg.services),
			SpanCount: agg.spanCount, TraceCount: agg.traceCount, ErrorCount: agg.errorCount,
			AvgDurationMs: avg, TotalTokens: agg.totalTokens, TotalCostUSD: roundUSD(agg.totalCostUSD),
			IsEntry: agg.isEntry, IsExit: agg.isExit, HasSelfLoop: agg.hasSelfLoop,
			CodeContext: NodeCodeContext{
				Filepaths: setSlice(agg.filepaths), Functions: setSlice(agg.functions), Namespaces: setSlice(agg.namespaces),
				Capabilities: setSlice(agg.capabilities), Models: setSlice(agg.models), Tools: setSlice(agg.tools), SpanTypes: setSlice(agg.spanTypes),
			},
		})
	}
	sort.Slice(nodes, func(i, j int) bool {
		if nodes[i].TraceCount != nodes[j].TraceCount {
			return nodes[i].TraceCount > nodes[j].TraceCount
		}
		if nodes[i].SpanCount != nodes[j].SpanCount {
			return nodes[i].SpanCount > nodes[j].SpanCount
		}
		return nodes[i].NodeID < nodes[j].NodeID
	})
	var edges []GraphEdge
	for id, agg := range edgesM {
		avg := 0.0
		if agg.transitionCount > 0 {
			avg = agg.totalGapMs / float64(agg.transitionCount)
		}
		kind := EdgeNext
		if agg.kindSet {
			kind = agg.kind
		}
		edges = append(edges, GraphEdge{
			EdgeID: id, FromNodeID: agg.from, ToNodeID: agg.to, Kind: kind,
			TransitionCount: agg.transitionCount, TraceCount: agg.traceCount, IsLoop: agg.isLoop, AvgGapMs: avg,
		})
	}
	sort.Slice(edges, func(i, j int) bool {
		if edges[i].TransitionCount != edges[j].TransitionCount {
			return edges[i].TransitionCount > edges[j].TransitionCount
		}
		if edges[i].TraceCount != edges[j].TraceCount {
			return edges[i].TraceCount > edges[j].TraceCount
		}
		return edges[i].EdgeID < edges[j].EdgeID
	})
	var paths []GraphPath
	for _, group := range pathsM {
		paths = append(paths, aggregatePathRefs(group))
	}
	sort.Slice(paths, func(i, j int) bool {
		if paths[i].TraceCount != paths[j].TraceCount {
			return paths[i].TraceCount > paths[j].TraceCount
		}
		if paths[i].LastSeenNs != paths[j].LastSeenNs {
			return paths[i].LastSeenNs > paths[j].LastSeenNs
		}
		return paths[i].PathID < paths[j].PathID
	})
	kinds := map[string]NodeKind{}
	for i := range nodes {
		kinds[nodes[i].NodeID] = nodes[i].Kind
	}
	entry, exits, models, tools := map[string]struct{}{}, map[string]struct{}{}, map[string]struct{}{}, map[string]struct{}{}
	files, fns, caps, loops := map[string]struct{}{}, map[string]struct{}{}, map[string]struct{}{}, map[string]struct{}{}
	for i := range nodes {
		n := &nodes[i]
		for _, s := range n.Services {
			services[s] = struct{}{}
		}
		if n.IsEntry {
			entry[n.NodeID] = struct{}{}
		}
		if n.IsExit {
			exits[n.NodeID] = struct{}{}
		}
		if n.HasSelfLoop {
			loops[n.NodeID] = struct{}{}
		}
		if n.Kind == NodeTool {
			tools[n.Label] = struct{}{}
		}
		addAll(models, n.CodeContext.Models)
		addAll(tools, n.CodeContext.Tools)
		addAll(files, n.CodeContext.Filepaths)
		addAll(fns, n.CodeContext.Functions)
		addAll(caps, n.CodeContext.Capabilities)
	}
	for i := range edges {
		e := &edges[i]
		if !e.IsLoop {
			continue
		}
		if kinds[e.FromNodeID] != NodeOutput {
			loops[e.FromNodeID] = struct{}{}
		}
		if kinds[e.ToNodeID] != NodeOutput {
			loops[e.ToNodeID] = struct{}{}
		}
	}
	if nodes == nil {
		nodes = []GraphNode{}
	}
	if edges == nil {
		edges = []GraphEdge{}
	}
	if paths == nil {
		paths = []GraphPath{}
	}
	return ExecutionGraph{
		Nodes: nodes, Edges: edges, Paths: paths,
		Context: CodebaseContext{
			Services: setSlice(services), Entrypoints: setSlice(entry), Exits: setSlice(exits),
			Models: setSlice(models), Tools: setSlice(tools), CodeFiles: setSlice(files),
			CodeFunctions: setSlice(fns), Capabilities: setSlice(caps), LoopNodes: setSlice(loops),
			TotalTraces: uint64(len(traces)), TotalSpans: totalSpans, TotalPaths: uint64(len(paths)),
			Revision: revision, LastAmendedAtNs: lastAmendedAtNs,
		},
	}
}

func aggregatePathRefs(traces []*ExtractedTrace) GraphPath {
	first := traces[0]
	var errorCount, tokens, llmN, toolN, evalN, scoreN uint64
	var cost, scoreSum float64
	durations := make([]float64, 0, len(traces))
	firstSeen, lastSeen := int64(math.MaxInt64), int64(math.MinInt64)
	services := map[string]struct{}{}
	var edgeIDs []string
	seen := map[string]struct{}{}
	maxDepth := first.MaxDepth
	hasLoops := first.HasLoops
	loopCount := first.LoopCount
	for _, trace := range traces {
		if trace.StatusCode == 2 {
			errorCount++
		}
		durations = append(durations, trace.DurationMs)
		tokens += trace.TotalTokens
		cost += trace.TotalCostUSD
		llmN += uint64(len(trace.LLMCalls))
		toolN += uint64(len(trace.ToolCalls))
		evalN += uint64(len(trace.Evals))
		for _, ev := range trace.Evals {
			if ev.Score != nil {
				scoreSum += *ev.Score
				scoreN++
			}
		}
		if trace.StartTimeNs < firstSeen {
			firstSeen = trace.StartTimeNs
		}
		if trace.StartTimeNs > lastSeen {
			lastSeen = trace.StartTimeNs
		}
		for _, s := range trace.Services {
			services[s] = struct{}{}
		}
		if trace.MaxDepth > maxDepth {
			maxDepth = trace.MaxDepth
		}
		hasLoops = hasLoops || trace.HasLoops
		if trace.LoopCount > loopCount {
			loopCount = trace.LoopCount
		}
		for _, eid := range trace.EdgeIDs {
			if _, ok := seen[eid]; !ok {
				seen[eid] = struct{}{}
				edgeIDs = append(edgeIDs, eid)
			}
		}
	}
	avg := 0.0
	if len(durations) > 0 {
		sum := 0.0
		for _, d := range durations {
			sum += d
		}
		avg = sum / float64(len(durations))
	}
	var avgScore *float64
	if scoreN > 0 {
		v := scoreSum / float64(scoreN)
		avgScore = &v
	}
	if firstSeen == math.MaxInt64 {
		firstSeen = 0
	}
	if lastSeen == math.MinInt64 {
		lastSeen = 0
	}
	if edgeIDs == nil {
		edgeIDs = []string{}
	}
	return GraphPath{
		PathID: first.PathID, Signature: first.Signature, CollapsedSignature: first.CollapsedSignature,
		Steps: append([]PathStep(nil), first.Steps...), NodeIDs: append([]string(nil), first.NodeIDs...),
		EdgeIDs: edgeIDs, HasLoops: hasLoops, LoopCount: loopCount, MaxDepth: maxDepth,
		Services: setSlice(services), TraceCount: uint64(len(traces)), ErrorCount: errorCount,
		AvgDurationMs: avg, P95DurationMs: percentile95(durations), TotalTokens: tokens, TotalCostUSD: roundUSD(cost),
		LLMCallCount: llmN, ToolCallCount: toolN, EvalCount: evalN, AvgEvalScore: avgScore,
		FirstSeenNs: firstSeen, LastSeenNs: lastSeen,
	}
}

func percentile95(values []float64) float64 {
	if len(values) == 0 {
		return 0
	}
	sort.Float64s(values)
	idx := int(math.Ceil(float64(len(values))*0.95)) - 1
	if idx < 0 {
		idx = 0
	}
	if idx >= len(values) {
		idx = len(values) - 1
	}
	return values[idx]
}

func AggregatePathLLMCalls(traces []*ExtractedTrace) []PathLLMCallSummary {
	type key struct {
		node, model string
		has         bool
	}
	type agg struct {
		label                                   string
		calls, errors, inSum, inN, outSum, outN uint64
		dur, cost                               float64
		reasons                                 map[string]struct{}
	}
	m := map[key]*agg{}
	var order []key
	for _, trace := range traces {
		for _, call := range trace.LLMCalls {
			model := ""
			has := call.Model != nil
			if has {
				model = *call.Model
			}
			k := key{call.NodeID, model, has}
			a := m[k]
			if a == nil {
				a = &agg{reasons: map[string]struct{}{}}
				m[k] = a
				order = append(order, k)
			}
			if a.label == "" {
				a.label = call.Label
			}
			a.calls++
			if call.Error {
				a.errors++
			}
			a.dur += call.DurationMs
			if call.InputTokens != nil {
				a.inSum += *call.InputTokens
				a.inN++
			}
			if call.OutputTokens != nil {
				a.outSum += *call.OutputTokens
				a.outN++
			}
			a.cost += call.CostUSD
			for _, r := range call.FinishReasons {
				a.reasons[r] = struct{}{}
			}
		}
	}
	var list []PathLLMCallSummary
	for _, k := range order {
		a := m[k]
		var model *string
		if k.has {
			s := k.model
			model = &s
		}
		avg := 0.0
		if a.calls > 0 {
			avg = a.dur / float64(a.calls)
		}
		var inAvg, outAvg *float64
		if a.inN > 0 {
			v := float64(a.inSum) / float64(a.inN)
			inAvg = &v
		}
		if a.outN > 0 {
			v := float64(a.outSum) / float64(a.outN)
			outAvg = &v
		}
		list = append(list, PathLLMCallSummary{
			NodeID: k.node, Label: a.label, Model: model, CallCount: a.calls, ErrorCount: a.errors,
			AvgDurationMs: avg, AvgInputTokens: inAvg, AvgOutputTokens: outAvg, TotalCostUSD: roundUSD(a.cost),
			FinishReasons: setSlice(a.reasons),
		})
	}
	sort.Slice(list, func(i, j int) bool {
		if list[i].CallCount != list[j].CallCount {
			return list[i].CallCount > list[j].CallCount
		}
		if list[i].NodeID != list[j].NodeID {
			return list[i].NodeID < list[j].NodeID
		}
		mi, mj := "", ""
		if list[i].Model != nil {
			mi = *list[i].Model
		}
		if list[j].Model != nil {
			mj = *list[j].Model
		}
		return mi < mj
	})
	if list == nil {
		list = []PathLLMCallSummary{}
	}
	return list
}

func AggregatePathToolCalls(traces []*ExtractedTrace) []PathToolCallSummary {
	type agg struct {
		name          string
		calls, errors uint64
		dur           float64
	}
	m := map[string]*agg{}
	for _, trace := range traces {
		for _, call := range trace.ToolCalls {
			a := m[call.NodeID]
			if a == nil {
				a = &agg{}
				m[call.NodeID] = a
			}
			if a.name == "" {
				a.name = call.ToolName
			}
			a.calls++
			if call.Error {
				a.errors++
			}
			a.dur += call.DurationMs
		}
	}
	var list []PathToolCallSummary
	for id, a := range m {
		avg := 0.0
		if a.calls > 0 {
			avg = a.dur / float64(a.calls)
		}
		list = append(list, PathToolCallSummary{NodeID: id, ToolName: a.name, CallCount: a.calls, ErrorCount: a.errors, AvgDurationMs: avg})
	}
	sort.Slice(list, func(i, j int) bool {
		if list[i].CallCount != list[j].CallCount {
			return list[i].CallCount > list[j].CallCount
		}
		return list[i].NodeID < list[j].NodeID
	})
	if list == nil {
		list = []PathToolCallSummary{}
	}
	return list
}

func AggregatePathEvals(traces []*ExtractedTrace) []PathEvalSummary {
	type key struct {
		kind EvalKind
		name string
	}
	type agg struct {
		count, passed, failed, scoreN uint64
		scoreSum                      float64
	}
	m := map[key]*agg{}
	for _, trace := range traces {
		for _, ev := range trace.Evals {
			k := key{ev.Kind, ev.Name}
			a := m[k]
			if a == nil {
				a = &agg{}
				m[k] = a
			}
			a.count++
			if ev.Passed != nil {
				if *ev.Passed {
					a.passed++
				} else {
					a.failed++
				}
			}
			if ev.Score != nil {
				a.scoreSum += *ev.Score
				a.scoreN++
			}
		}
	}
	var list []PathEvalSummary
	for k, a := range m {
		var avg *float64
		if a.scoreN > 0 {
			v := a.scoreSum / float64(a.scoreN)
			avg = &v
		}
		list = append(list, PathEvalSummary{Name: k.name, Kind: k.kind, Count: a.count, PassedCount: a.passed, FailedCount: a.failed, AvgScore: avg})
	}
	sort.Slice(list, func(i, j int) bool {
		if list[i].Count != list[j].Count {
			return list[i].Count > list[j].Count
		}
		return list[i].Name < list[j].Name
	})
	if list == nil {
		list = []PathEvalSummary{}
	}
	return list
}

func AggregatePathCodeContext(traces []*ExtractedTrace) PathCodeContext {
	services, files, fns, caps, models, tools := map[string]struct{}{}, map[string]struct{}{}, map[string]struct{}{}, map[string]struct{}{}, map[string]struct{}{}, map[string]struct{}{}
	for _, trace := range traces {
		addAll(services, trace.Services)
		for _, node := range trace.Nodes {
			addAll(services, node.Services)
			addAll(files, node.CodeContext.Filepaths)
			addAll(fns, node.CodeContext.Functions)
			addAll(caps, node.CodeContext.Capabilities)
			addAll(models, node.CodeContext.Models)
			addAll(tools, node.CodeContext.Tools)
			if node.Kind == NodeTool {
				tools[node.Label] = struct{}{}
			}
		}
	}
	return PathCodeContext{
		Services: setSlice(services), Files: setSlice(files), Functions: setSlice(fns),
		Capabilities: setSlice(caps), Models: setSlice(models), Tools: setSlice(tools),
	}
}

func BuildTraceEvalSummary(trace *ExtractedTrace) *PathTraceEvalSummary {
	if len(trace.Evals) == 0 {
		return nil
	}
	var passed, failed, scoreN uint64
	var sum float64
	for _, ev := range trace.Evals {
		if ev.Passed != nil {
			if *ev.Passed {
				passed++
			} else {
				failed++
			}
		}
		if ev.Score != nil {
			sum += *ev.Score
			scoreN++
		}
	}
	var avg *float64
	if scoreN > 0 {
		v := sum / float64(scoreN)
		avg = &v
	}
	return &PathTraceEvalSummary{Count: uint64(len(trace.Evals)), PassedCount: passed, FailedCount: failed, AvgScore: avg}
}

func addAll(dst map[string]struct{}, src []string) {
	for _, s := range src {
		dst[s] = struct{}{}
	}
}
