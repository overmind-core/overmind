package graph

import (
	"math"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/overmind/tracing/tracetypes"
)

func nowMs() int64 { return time.Now().UnixMilli() }

type spanSpec struct {
	traceID, spanID, name, service string
	parent                         *string
	startMs, durMs                 int64
	status                         int32
	attrs                          map[string]any
	events                         any
}

func mkSpan(spec spanSpec) tracetypes.SpanRecord {
	attrs := spec.attrs
	if attrs == nil {
		attrs = map[string]any{}
	}
	usage := tracetypes.SpanUsage{}.FromAttributes(attrs)
	norm := tracetypes.NormalizeAttributes(attrs)
	events := spec.events
	if events == nil {
		events = []any{}
	}
	return tracetypes.SpanRecord{
		SpanID: spec.spanID, TraceID: spec.traceID, ParentSpanID: spec.parent, Name: spec.name, Kind: 1,
		StartTimeNs: spec.startMs * 1_000_000, EndTimeNs: (spec.startMs + spec.durMs) * 1_000_000,
		DurationNs: spec.durMs * 1_000_000, StatusCode: spec.status, ServiceName: spec.service,
		ResourceAttrs: map[string]any{"service.name": spec.service}, ScopeName: "agent", ScopeVersion: "1.0",
		Attributes: norm, Events: events, Links: []any{}, Usage: usage, ReceivedAtMs: nowMs(),
	}
}

func flatSpan(traceID string, idx int, name string, base int64, output *string) tracetypes.SpanRecord {
	attrs := map[string]any{}
	if output != nil {
		attrs["overmind.output.label"] = *output
	}
	id := traceID + "-s" + itoa(idx)
	return mkSpan(spanSpec{traceID: traceID, spanID: id, name: name, service: "agent-svc", startMs: base + int64(idx)*100, durMs: 50, status: 1, attrs: attrs})
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	var b [8]byte
	i := len(b)
	for n > 0 {
		i--
		b[i] = byte('0' + n%10)
		n /= 10
	}
	return string(b[i:])
}

func strPtr(s string) *string { return &s }

func buildT1(base int64) []tracetypes.SpanRecord {
	return []tracetypes.SpanRecord{
		flatSpan("T1", 0, "span 1", base, nil),
		flatSpan("T1", 1, "span 2", base, nil),
		flatSpan("T1", 2, "span 4", base, nil),
		flatSpan("T1", 3, "span 8", base, strPtr("output1")),
	}
}

func buildT2(base int64) []tracetypes.SpanRecord {
	return []tracetypes.SpanRecord{
		flatSpan("T2", 0, "span 2", base, nil),
		flatSpan("T2", 1, "span 1", base, nil),
		flatSpan("T2", 2, "span 1", base, nil),
		flatSpan("T2", 3, "span 2", base, nil),
		flatSpan("T2", 4, "span 4", base, nil),
		flatSpan("T2", 5, "span 8", base, strPtr("output2")),
		flatSpan("T2", 6, "span 12", base, strPtr("output1")),
	}
}

func buildT3(base int64) []tracetypes.SpanRecord {
	return []tracetypes.SpanRecord{
		flatSpan("T3", 0, "span 2", base, nil),
		flatSpan("T3", 1, "span 1", base, nil),
		flatSpan("T3", 2, "span 2", base, nil),
		flatSpan("T3", 3, "span 2", base, nil),
		flatSpan("T3", 4, "span 8", base, strPtr("output2")),
		flatSpan("T3", 5, "span 14", base, strPtr("output1")),
		flatSpan("T3", 6, "span 18", base, strPtr("output3")),
		flatSpan("T3", 7, "span 2", base, strPtr("output2")),
	}
}

func TestMergesThreeTraces(t *testing.T) {
	base := nowMs() - 60_000
	store, err := OpenInMemory()
	if err != nil {
		t.Fatal(err)
	}
	r1, err := store.AmendTrace(buildT1(base))
	if err != nil {
		t.Fatal(err)
	}
	r2, _ := store.AmendTrace(buildT2(base + 1000))
	r3, _ := store.AmendTrace(buildT3(base + 2000))
	if r1.Status != AmendInserted || r2.Status != AmendInserted || r3.Status != AmendInserted || r3.Revision != 3 {
		t.Fatalf("%+v %+v %+v", r1, r2, r3)
	}
	g, _ := store.GetGraph(nil, 50)
	if len(g.Nodes) != 10 || len(g.Paths) != 3 || g.Context.TotalTraces != 3 || g.Context.TotalSpans != 19 || g.Context.TotalPaths != 3 || g.Context.Revision != 3 {
		t.Fatalf("graph %+v nodes %d paths %d", g.Context, len(g.Nodes), len(g.Paths))
	}
	if join(g.Context.Entrypoints) != "span:span 1,span:span 2" {
		t.Fatal(g.Context.Entrypoints)
	}
	if join(g.Context.Exits) != "output:output1,output:output2,output:output3" {
		t.Fatal(g.Context.Exits)
	}
	s1 := findNode(g.Nodes, "span:span 1")
	s2 := findNode(g.Nodes, "span:span 2")
	if !s1.HasSelfLoop || s1.TraceCount != 3 || s1.SpanCount != 4 {
		t.Fatalf("s1 %+v", s1)
	}
	if !s2.HasSelfLoop || s2.TraceCount != 3 || s2.SpanCount != 7 {
		t.Fatalf("s2 %+v", s2)
	}
	if !contains(g.Context.LoopNodes, "span:span 1") || !contains(g.Context.LoopNodes, "span:span 2") {
		t.Fatal(g.Context.LoopNodes)
	}
	has := func(from, to string, kind EdgeKind, loop bool) bool {
		eid := MakeEdgeID(from, to, kind)
		for _, e := range g.Edges {
			if e.EdgeID == eid && e.IsLoop == loop {
				return true
			}
		}
		return false
	}
	if !has("span:span 1", "span:span 2", EdgeNext, false) || !has("span:span 1", "span:span 2", EdgeLoop, true) || !has("span:span 1", "span:span 1", EdgeLoop, true) || !has("span:span 2", "span:span 2", EdgeLoop, true) || !has("output:output3", "span:span 2", EdgeLoop, true) || !has("span:span 2", "output:output2", EdgeOutput, true) {
		t.Fatalf("edges %#v", g.Edges)
	}
	d1, _ := store.GetPathDetail(r1.PathID, 10)
	if d1.Path.HasLoops || d1.Path.LoopCount != 0 || d1.Path.Signature != "span 1 -> span 2 -> span 4 -> span 8 -> output:output1" || d1.Path.TraceCount != 1 || d1.Traces[0].TraceID != "T1" || d1.Traces[0].OutputLabel == nil || *d1.Traces[0].OutputLabel != "output1" {
		t.Fatalf("d1 %+v", d1.Path)
	}
	if math.Abs(d1.ShareOfTraces-1.0/3.0) > 1e-9 {
		t.Fatal(d1.ShareOfTraces)
	}
	d2, _ := store.GetPathDetail(r2.PathID, 10)
	if !d2.Path.HasLoops || d2.Path.LoopCount != 2 || d2.Path.CollapsedSignature != "span 2 -> span 1+ -> span 2 -> span 4 -> span 8 -> output:output2 -> span 12 -> output:output1" || d2.Traces[0].TraceID != "T2" || !contains(d2.Path.EdgeIDs, MakeEdgeID("span:span 1", "span:span 1", EdgeLoop)) {
		t.Fatalf("d2 %s loops %d", d2.Path.CollapsedSignature, d2.Path.LoopCount)
	}
	d3, _ := store.GetPathDetail(r3.PathID, 10)
	if !d3.Path.HasLoops || d3.Path.LoopCount != 4 || d3.Path.CollapsedSignature != "span 2 -> span 1 -> span 2+ -> span 8 -> output:output2 -> span 14 -> output:output1 -> span 18 -> output:output3 -> span 2 -> output:output2" || d3.Traces[0].TraceID != "T3" || d3.Traces[0].OutputLabel == nil || *d3.Traces[0].OutputLabel != "output2" {
		t.Fatalf("d3 %s %d label %v", d3.Path.CollapsedSignature, d3.Path.LoopCount, d3.Traces[0].OutputLabel)
	}
	paths, _ := store.ListPaths(nil, strPtr("span:span 12"), 10)
	if len(paths) != 1 || paths[0].PathID != r2.PathID {
		t.Fatalf("%d", len(paths))
	}
}

func TestNestedAndCycles(t *testing.T) {
	base := nowMs() - 10_000
	spans := []tracetypes.SpanRecord{
		mkSpan(spanSpec{traceID: "nested-1", spanID: "root", name: "agent.run", service: "copilot", startMs: base, durMs: 500, status: 1, attrs: map[string]any{"overmind.span.type": "agent"}}),
		mkSpan(spanSpec{traceID: "nested-1", spanID: "llm-1", parent: strPtr("root"), name: "llm.plan", service: "copilot", startMs: base + 10, durMs: 100, status: 1, attrs: map[string]any{"gen_ai.operation.name": "chat", "gen_ai.request.model": "openai/gpt-5-mini", "gen_ai.response.finish_reasons": []any{"tool_calls"}}}),
		mkSpan(spanSpec{traceID: "nested-1", spanID: "tool-1", parent: strPtr("root"), name: "execute_tool", service: "copilot", startMs: base + 120, durMs: 150, status: 1, attrs: map[string]any{"gen_ai.tool.name": "search_docs"}}),
		mkSpan(spanSpec{traceID: "nested-1", spanID: "db-1", parent: strPtr("tool-1"), name: "pg.query", service: "copilot", startMs: base + 140, durMs: 80, status: 1}),
		mkSpan(spanSpec{traceID: "nested-1", spanID: "llm-2", parent: strPtr("root"), name: "llm.answer", service: "copilot", startMs: base + 300, durMs: 150, status: 1, attrs: map[string]any{"gen_ai.operation.name": "chat", "gen_ai.request.model": "openai/gpt-5-mini", "gen_ai.response.finish_reasons": []any{"stop"}}}),
	}
	ex := ExtractTrace(spans)
	if ex.MaxDepth != 2 {
		t.Fatal(ex.MaxDepth)
	}
	var got []string
	for _, s := range ex.Steps {
		got = append(got, s.NodeID+"@"+itoa(int(s.Depth)))
	}
	want := "agent:agent.run@0 llm:llm.plan@1 tool:search_docs@1 span:pg.query@2 llm:llm.answer@1 output:stop@1"
	if joinSpace(got) != want {
		t.Fatalf("%s", joinSpace(got))
	}
	if ex.Signature != "agent.run -> llm.plan -> tool:search_docs -> pg.query -> llm.answer -> output:stop" {
		t.Fatal(ex.Signature)
	}
	ids := map[string]bool{}
	for _, e := range ex.Edges {
		ids[e.EdgeID] = true
	}
	for _, id := range []string{
		"agent:agent.run->llm:llm.plan:child",
		"agent:agent.run->tool:search_docs:child",
		"agent:agent.run->llm:llm.answer:child",
		"tool:search_docs->span:pg.query:child",
		"llm:llm.plan->tool:search_docs:next",
		"span:pg.query->llm:llm.answer:next",
		"llm:llm.answer->output:stop:output",
	} {
		if !ids[id] {
			t.Fatalf("missing %s in %v", id, ids)
		}
	}
	cyclic := []tracetypes.SpanRecord{
		mkSpan(spanSpec{traceID: "bad-parents", spanID: "a", parent: strPtr("b"), name: "step_a", service: "svc", startMs: base, durMs: 10, status: 1}),
		mkSpan(spanSpec{traceID: "bad-parents", spanID: "b", parent: strPtr("a"), name: "step_b", service: "svc", startMs: base + 10, durMs: 10, status: 1}),
		mkSpan(spanSpec{traceID: "bad-parents", spanID: "c", parent: strPtr("missing-parent"), name: "step_c", service: "svc", startMs: base + 20, durMs: 10, status: 1}),
	}
	if n := len(ExtractTrace(cyclic).Steps); n != 3 {
		t.Fatal(n)
	}
}

func TestIdempotentAmend(t *testing.T) {
	base := nowMs() - 30_000
	store, _ := OpenInMemory()
	t1 := buildT1(base)
	o1, _ := store.AmendTrace(t1)
	if o1.Status != AmendInserted || o1.Revision != 1 {
		t.Fatal(o1)
	}
	dup, _ := store.AmendTrace(t1)
	if dup.Status != AmendUnchanged || dup.Revision != 1 {
		t.Fatal(dup)
	}
	g1, _ := store.GetGraph(nil, 50)
	if g1.Context.TotalTraces != 1 || g1.Paths[0].TraceCount != 1 {
		t.Fatal(g1.Context)
	}
	o2, _ := store.AmendTrace(buildT2(base + 1000))
	if o2.Status != AmendInserted || o2.Revision != 2 {
		t.Fatal(o2)
	}
	ext := append(append([]tracetypes.SpanRecord{}, t1...), flatSpan("T1", 4, "span 99", base, strPtr("output_late")))
	upd, _ := store.AmendTrace(ext)
	if upd.Status != AmendUpdated || upd.Revision != 3 || upd.PathID == o1.PathID {
		t.Fatal(upd)
	}
	g3, _ := store.GetGraph(nil, 50)
	if g3.Context.TotalTraces != 2 || len(g3.Paths) != 2 {
		t.Fatalf("traces %d paths %d", g3.Context.TotalTraces, len(g3.Paths))
	}
	old, _ := store.GetPathDetail(o1.PathID, 10)
	if old != nil {
		t.Fatal("stale path")
	}
	nd, _ := store.GetPathDetail(upd.PathID, 10)
	if nd.Path.TraceCount != 1 || !contains(nd.Path.NodeIDs, "span:span 99") {
		t.Fatal(nd.Path.NodeIDs)
	}
}

func TestEvalsAndContext(t *testing.T) {
	base := nowMs() - 20_000
	store, _ := OpenInMemory()
	traceA := []tracetypes.SpanRecord{
		mkSpan(spanSpec{traceID: "trace-a", spanID: "a-root", name: "support.handle", service: "support-agent", startMs: base, durMs: 800, status: 1, attrs: map[string]any{
			"overmind.span.type": "agent", "code.filepath": "src/agents/support.py", "code.function": "handle_ticket",
			"code.namespace": "support.agent", "code.lineno": 42, "overmind.capability.id": "cap.support.triage",
			"overmind.agent.name": "support_copilot", "overmind.score.helpfulness": 0.9, "exgentic.reward": 0.7,
			"overmind.expectations": []any{
				map[string]any{"name": "mentions_policy", "passed": true},
				map[string]any{"name": "valid_json", "status": "failed"},
			},
			"overmind.feedback.rating": "thumbs_up", "overmind.feedback.comment": "great help",
		}, events: []any{
			map[string]any{"name": "overmind.score", "attributes": map[string]any{"name": "accuracy", "score": 0.8}},
			map[string]any{"name": "overmind.feedback", "attributes": map[string]any{"name": "user_review", "rating": "thumbs_down", "score": 0.2}},
		}}),
		mkSpan(spanSpec{traceID: "trace-a", spanID: "a-llm", parent: strPtr("a-root"), name: "llm.chat", service: "support-agent", startMs: base + 50, durMs: 300, status: 1, attrs: map[string]any{
			"gen_ai.operation.name": "chat", "gen_ai.request.model": "openai/gpt-5-mini", "gen_ai.response.model": "openai/gpt-5-mini-2026-01",
			"gen_ai.usage.input_tokens": 400, "gen_ai.usage.output_tokens": 100, "gen_ai.usage.total_tokens": 500,
			"gen_ai.response.finish_reasons": []any{"stop"}, "overmind.cost": 0.0042,
			"code.filepath": "src/llm/client.py", "code.function": "complete",
		}}),
		mkSpan(spanSpec{traceID: "trace-a", spanID: "a-tool", parent: strPtr("a-root"), name: "execute_tool", service: "support-agent", startMs: base + 400, durMs: 120, status: 2, attrs: map[string]any{
			"gen_ai.tool.name": "lookup_order", "code.filepath": "src/tools/orders.py", "code.function": "lookup_order",
		}}),
	}
	traceB := []tracetypes.SpanRecord{mkSpan(spanSpec{traceID: "trace-b", spanID: "b-root", name: "billing.invoice", service: "billing-agent", startMs: base + 2000, durMs: 150, status: 1, attrs: map[string]any{
		"overmind.span.type": "chain", "code.filepath": "src/billing.py", "code.function": "generate_invoice",
		"overmind.expectations": []any{map[string]any{"name": "has_amount", "passed": true}},
	}})}
	oa, _ := store.AmendTrace(traceA)
	ob, _ := store.AmendTrace(traceB)
	g, _ := store.GetGraph(nil, 50)
	if join(g.Context.Services) != "billing-agent,support-agent" {
		t.Fatal(g.Context.Services)
	}
	if !contains(g.Context.CodeFiles, "src/agents/support.py") || !contains(g.Context.CodeFunctions, "handle_ticket") || !contains(g.Context.Capabilities, "cap.support.triage") || !contains(g.Context.Models, "openai/gpt-5-mini-2026-01") || !contains(g.Context.Tools, "lookup_order") {
		t.Fatalf("%+v", g.Context)
	}
	sg, _ := store.GetGraph(strPtr("support-agent"), 50)
	if sg.Context.TotalTraces != 1 || join(sg.Context.Services) != "support-agent" || contains(sg.Context.CodeFiles, "src/billing.py") {
		t.Fatalf("%+v", sg.Context)
	}
	da, _ := store.GetPathDetail(oa.PathID, 10)
	if len(da.LLMCalls) != 1 || da.LLMCalls[0].Model == nil || *da.LLMCalls[0].Model != "openai/gpt-5-mini-2026-01" || da.LLMCalls[0].AvgInputTokens == nil || *da.LLMCalls[0].AvgInputTokens != 400 || da.LLMCalls[0].AvgOutputTokens == nil || *da.LLMCalls[0].AvgOutputTokens != 100 || da.LLMCalls[0].TotalCostUSD != 0.0042 || join(da.LLMCalls[0].FinishReasons) != "stop" {
		t.Fatalf("%+v", da.LLMCalls)
	}
	if len(da.ToolCalls) != 1 || da.ToolCalls[0].ToolName != "lookup_order" || da.ToolCalls[0].ErrorCount != 1 {
		t.Fatalf("%+v", da.ToolCalls)
	}
	if da.Path.EvalCount != 7 || da.Path.AvgEvalScore == nil || math.Abs(*da.Path.AvgEvalScore-(0.9+0.7+0.8+0.2)/4) > 1e-9 {
		t.Fatalf("evals %d score %v", da.Path.EvalCount, da.Path.AvgEvalScore)
	}
	if !hasEval(da.Evals, EvalScore, "helpfulness", 0, 0) || !hasEval(da.Evals, EvalExpectation, "valid_json", 0, 1) || !hasEval(da.Evals, EvalFeedback, "rating", 1, 0) || !contains(da.CodeContext.Capabilities, "cap.support.triage") {
		t.Fatalf("%+v", da.Evals)
	}
	db, _ := store.GetPathDetail(ob.PathID, 10)
	if db.Path.EvalCount != 1 || db.Path.AvgEvalScore != nil || db.Traces[0].EvalSummary == nil || db.Traces[0].EvalSummary.AvgScore != nil {
		t.Fatalf("b %+v", db.Path)
	}
}

type memSource struct {
	mu    sync.Mutex
	spans []tracetypes.SpanRecord
}

func (m *memSource) RecentSpans(since int64, limit int) ([]tracetypes.SpanRecord, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	var out []tracetypes.SpanRecord
	for _, s := range m.spans {
		if s.ReceivedAtMs >= since {
			out = append(out, s)
			if len(out) >= limit {
				break
			}
		}
	}
	return out, nil
}

func TestBuilderWorker(t *testing.T) {
	base := nowMs() - 5000
	src := &memSource{spans: buildT1(base)}
	store, _ := OpenInMemory()
	b := NewGraphBuilder(src, store, 7)
	rep, err := b.AmendOnce()
	if err != nil || rep.ScannedTraces != 1 || rep.AmendedTraces != 1 || rep.SkippedTraces != 0 || rep.Revision != 1 {
		t.Fatalf("%+v %v", rep, err)
	}
	rep, _ = b.AmendOnce()
	if rep.AmendedTraces != 0 || rep.SkippedTraces != 1 || rep.Revision != 1 {
		t.Fatalf("%+v", rep)
	}
	src.mu.Lock()
	src.spans = append(src.spans, buildT2(base+1000)...)
	src.mu.Unlock()
	w := SpawnWorker(b, 60*time.Second)
	ok := false
	for i := 0; i < 50; i++ {
		rev, _ := store.Revision()
		if rev >= 2 {
			ok = true
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	w.Abort()
	if !ok {
		t.Fatal("worker did not amend")
	}
	g, _ := store.GetGraph(nil, 20)
	if g.Context.TotalTraces != 2 || len(g.Paths) != 2 {
		t.Fatalf("%d %d", g.Context.TotalTraces, len(g.Paths))
	}
}

func TestPersistsAcrossReopen(t *testing.T) {
	base := nowMs() - 5000
	dir := t.TempDir()
	path := filepath.Join(dir, "graph.duckdb")
	store, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	store.AmendTrace(buildT1(base))
	store.AmendTrace(buildT2(base + 1000))
	re, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	g, _ := re.GetGraph(nil, 50)
	if g.Context.TotalTraces != 2 || g.Context.Revision != 2 || len(g.Paths) != 2 {
		t.Fatalf("%+v paths %d", g.Context, len(g.Paths))
	}
	out, _ := re.AmendTrace(buildT1(base))
	if out.Status != AmendUnchanged || out.Revision != 2 {
		t.Fatal(out)
	}
	os.RemoveAll(dir)
}

func findNode(nodes []GraphNode, id string) GraphNode {
	for _, n := range nodes {
		if n.NodeID == id {
			return n
		}
	}
	return GraphNode{}
}

func contains(ss []string, s string) bool {
	for _, x := range ss {
		if x == s {
			return true
		}
	}
	return false
}

func join(ss []string) string {
	out := ""
	for i, s := range ss {
		if i > 0 {
			out += ","
		}
		out += s
	}
	return out
}

func joinSpace(ss []string) string {
	out := ""
	for i, s := range ss {
		if i > 0 {
			out += " "
		}
		out += s
	}
	return out
}

func hasEval(evals []PathEvalSummary, kind EvalKind, name string, passed, failed uint64) bool {
	for _, e := range evals {
		if e.Kind == kind && e.Name == name && (passed == 0 || e.PassedCount == passed) && (failed == 0 || e.FailedCount == failed) {
			if passed == 0 && failed == 0 {
				return true
			}
			if (passed == 0 || e.PassedCount == passed) && (failed == 0 || e.FailedCount == failed) {
				return true
			}
		}
	}
	return false
}
