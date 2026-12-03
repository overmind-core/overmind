package signals

import (
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/overmind/tracing/tracetypes"
)

type vecSource struct{ spans []tracetypes.SpanRecord }

func (v vecSource) RecentSpans(int64, int) ([]tracetypes.SpanRecord, error) {
	return v.spans, nil
}

func mkSpan(trace, id, name, service string, startMs, durMs int64, status int32, statusMsg string, attrs map[string]any, events any) tracetypes.SpanRecord {
	normalized := tracetypes.NormalizeAttributes(attrs)
	usage := tracetypes.SpanUsage{}.FromNormalized(normalized)
	if events == nil {
		events = []any{}
	}
	return tracetypes.SpanRecord{
		SpanID: id, TraceID: trace, Name: name, Kind: 1,
		StartTimeNs: startMs * 1_000_000, EndTimeNs: (startMs + durMs) * 1_000_000, DurationNs: durMs * 1_000_000,
		StatusCode: status, StatusMessage: statusMsg, ServiceName: service,
		ResourceAttrs: map[string]any{"service.name": service},
		ScopeName:     "agent", ScopeVersion: "1.0",
		Attributes: normalized, Events: events, Links: []any{},
		Usage: usage, ReceivedAtMs: time.Now().UnixMilli(),
	}
}

func sampleDef(slug string, spec SignalSpec) SignalDef {
	t := time.Now().UnixNano()
	return SignalDef{
		SignalType: slug, Title: "Custom Rule", Description: "Checks custom rule",
		Severity: SeverityMedium, Remedy: "Check span", Enabled: true, Spec: spec,
		CreatedAtNs: t, UpdatedAtNs: t,
	}
}

func TestSixteenRulesAndDedupe(t *testing.T) {
	now := time.Now().UnixMilli()
	spans := []tracetypes.SpanRecord{
		mkSpan("trace-1", "s1", "llm.chat", "support-bot", now-10_000, 6_500, 2, "upstream 500 internal error", map[string]any{
			"gen_ai.operation.name": "chat", "gen_ai.request.model": "openai/gpt-5-mini",
			"gen_ai.usage.input_tokens": 15_000, "gen_ai.usage.output_tokens": 5_000, "gen_ai.usage.total_tokens": 20_000,
			"gen_ai.response.finish_reasons": []any{"length"}, "overmind.cost": 0.12,
			"overmind.input": "help me", "overmind.output": "try key sk-live-secret12345678",
			"overmind.score.helpfulness": 0.4,
		}, nil),
		mkSpan("trace-2", "t1", "execute_tool", "support-bot", now-5_000, 100, 2, "504 search backend timeout", map[string]any{"gen_ai.tool.name": "search_kb"}, nil),
		mkSpan("trace-2", "t2", "execute_tool", "support-bot", now-4_500, 100, 1, "", map[string]any{"gen_ai.tool.name": "search_kb"}, nil),
		mkSpan("trace-2", "t3", "execute_tool", "support-bot", now-4_000, 100, 1, "", map[string]any{"gen_ai.tool.name": "search_kb"}, nil),
		mkSpan("trace-3", "e1", "llm.chat", "support-bot", now-3_000, 200, 1, "", map[string]any{
			"gen_ai.operation.name": "chat", "gen_ai.request.model": "openai/gpt-5-mini",
			"overmind.input": "summarize ticket",
			"overmind.expectations": []any{
				map[string]any{"name": "mentions_refund", "passed": true},
				map[string]any{"name": "valid_json", "passed": false, "reason": "missing closing brace"},
			},
			"overmind.feedback.rating": "thumbs_down", "overmind.feedback.comment": "unhelpful answer",
		}, []any{
			map[string]any{"name": "overmind.score", "time_unix_nano": (now - 2900) * 1_000_000, "attributes": map[string]any{"score": 0.5, "reason": "missing summary"}},
			map[string]any{"name": "overmind.feedback", "time_unix_nano": (now - 2800) * 1_000_000, "attributes": map[string]any{"score": 0.2, "reason": "wrong tone"}},
		}),
		mkSpan("trace-4", "sf1", "llm.chat", "support-bot", now-2_000, 150, 2, "403: Gemini blocked the request: SAFETY", map[string]any{
			"gen_ai.operation.name": "chat", "gen_ai.request.model": "google/gemini-2.5-flash",
			"gen_ai.response.finish_reasons": []any{"safety"},
		}, nil),
	}
	for i := 0; i < 8; i++ {
		spans = append(spans, mkSpan("trace-5", "llm-"+string(rune('0'+i)), "llm.chat", "support-bot", now-1_500+int64(i)*50, 40, 1, "", map[string]any{
			"gen_ai.operation.name": "chat", "gen_ai.request.model": "openai/gpt-5-mini",
			"overmind.input": "step", "overmind.output": "ok",
		}, nil))
	}
	store := InMemory()
	runner := NewRunner(vecSource{spans}, store)
	created, err := runner.RunOnce()
	if err != nil || created < 16 {
		t.Fatalf("created %d err %v", created, err)
	}
	again, err := runner.RunOnce()
	if err != nil || again != 0 {
		t.Fatalf("rerun %d %v", again, err)
	}
	page, err := store.ListEvents(&ListFilter{}, 0, 100)
	if err != nil {
		t.Fatal(err)
	}
	types := map[string]Event{}
	for _, ev := range page.Events {
		types[ev.SignalType] = ev
	}
	for _, expected := range []string{
		"errors", "tool_errors", "rate_limit_or_timeout", "tool_loop", "slow_trace", "excessive_llm_calls",
		"high_cost", "high_tokens", "context_bloat", "empty_output", "output_truncation", "low_score",
		"failed_expectations", "negative_feedback", "secret_leak", "safety_or_refusal",
	} {
		if _, ok := types[expected]; !ok {
			t.Fatalf("missing %s in %v", expected, keys(types))
		}
	}
	out := types["secret_leak"].Details.Evidence[0].Output
	if out == nil || strings.Contains(*out, "sk-live-secret12345678") || !strings.Contains(*out, "[REDACTED]") {
		t.Fatalf("secret evidence %v", out)
	}
}

func keys(m map[string]Event) []string {
	var out []string
	for k := range m {
		out = append(out, k)
	}
	return out
}

func TestCleanTrace(t *testing.T) {
	now := time.Now().UnixMilli()
	spans := []tracetypes.SpanRecord{mkSpan("trace-clean", "c1", "llm.chat", "support-bot", now-1_000, 400, 1, "", map[string]any{
		"gen_ai.operation.name": "chat", "gen_ai.request.model": "openai/gpt-5-mini",
		"gen_ai.usage.input_tokens": 500, "gen_ai.usage.output_tokens": 200, "gen_ai.usage.total_tokens": 700,
		"gen_ai.response.finish_reasons": []any{"stop"}, "overmind.cost": 0.001,
		"overmind.input":           "Explain HTTP 504 timeout and safety filters",
		"overmind.output":          "A 504 means gateway timeout and safety filters block harmful content.",
		"overmind.score.quality":   0.95,
		"overmind.expectations":    []any{map[string]any{"name": "helpful", "passed": true, "status": "passed"}},
		"overmind.feedback.rating": "thumbs_up", "overmind.feedback.score": 1.0, "overmind.feedback.user_id": "0",
	}, nil)}
	n, err := NewRunner(vecSource{spans}, InMemory()).RunOnce()
	if err != nil || n != 0 {
		t.Fatalf("%d %v", n, err)
	}
}

func TestSubscriptions(t *testing.T) {
	now := time.Now().UnixMilli()
	spans := []tracetypes.SpanRecord{mkSpan("trace-slow", "s1", "agent.run", "svc-a", now-1_000, 2_500, 1, "", map[string]any{}, nil)}
	store := InMemory()
	_, err := store.UpsertSubscription(&Subscription{ServiceName: "", SignalType: "slow_trace", Enabled: true, Config: map[string]any{"threshold_ms": 2000}, UpdatedAtMs: now})
	if err != nil {
		t.Fatal(err)
	}
	n, err := NewRunner(vecSource{spans}, store).RunOnce()
	if err != nil || n != 1 {
		t.Fatalf("%d %v", n, err)
	}
	spansB := []tracetypes.SpanRecord{mkSpan("trace-slow-b", "s2", "agent.run", "svc-b", now-1_000, 9_000, 1, "", map[string]any{}, nil)}
	_, err = store.UpsertSubscription(&Subscription{ServiceName: "svc-b", SignalType: "slow_trace", Enabled: false, Config: map[string]any{}, UpdatedAtMs: now})
	if err != nil {
		t.Fatal(err)
	}
	n, err = NewRunner(vecSource{spansB}, store).RunOnce()
	if err != nil || n != 0 {
		t.Fatalf("svc-b %d %v", n, err)
	}
}

func TestInsightsAndMarkSeen(t *testing.T) {
	now := time.Now().UnixMilli()
	spans := []tracetypes.SpanRecord{
		mkSpan("trace-recent", "s1", "agent.run", "svc-a", now-60_000, 100, 2, "database failure", map[string]any{"error.type": "DbError"}, nil),
		mkSpan("trace-old", "s2", "agent.run", "svc-a", now-10*msPerDay, 100, 2, "database failure", map[string]any{"error.type": "DbError"}, nil),
	}
	store := InMemory()
	n, err := NewRunner(vecSource{spans}, store).RunOnce()
	if err != nil || n != 2 {
		t.Fatalf("%d %v", n, err)
	}
	summary, err := store.Insights(14, nil)
	if err != nil {
		t.Fatal(err)
	}
	if summary.TotalEvents != 2 || summary.TotalUnseen != 2 || len(summary.Insights) != 1 {
		t.Fatalf("%+v", summary)
	}
	ins := summary.Insights[0]
	if ins.SignalType != "errors" || ins.Severity != SeverityHigh || ins.Status != "ongoing" || ins.RecentCount != 1 || ins.PreviousCount != 1 || ins.AffectedTraces != 2 || len(ins.DailyCounts) != 14 {
		t.Fatalf("%+v", ins)
	}
	svc, sig := "svc-a", "errors"
	updated, err := store.MarkSeen(nil, true, &svc, &sig, now)
	if err != nil || updated != 2 {
		t.Fatalf("%d %v", updated, err)
	}
	after, err := store.Insights(14, nil)
	if err != nil || after.TotalUnseen != 0 {
		t.Fatalf("%+v %v", after, err)
	}
}

func TestCustomValidation(t *testing.T) {
	valid := SignalSpec{Scope: ScopeSpan, MatchMode: MatchAll, Conditions: []Condition{{"duration_ms", OpGte, "1000"}}}
	cases := []SignalDef{
		sampleDef("Bad Slug!", valid),
		sampleDef("tool_errors", valid),
		sampleDef("my_rule", SignalSpec{Scope: ScopeSpan, MatchMode: MatchAll}),
		sampleDef("my_rule", SignalSpec{Scope: ScopeSpan, MatchMode: MatchAll, Conditions: []Condition{{"trace_cost_usd", OpGt, "0.01"}}}),
		sampleDef("my_rule", SignalSpec{Scope: ScopeSpan, MatchMode: MatchAll, Conditions: []Condition{{"duration_ms", OpGt, "fast"}}}),
		sampleDef("my_rule", SignalSpec{Scope: ScopeSpan, MatchMode: MatchAll, Conditions: []Condition{{"output", OpRegex, "[unclosed"}}}),
		sampleDef("my_rule", SignalSpec{Scope: ScopeSpan, MatchMode: MatchAll, Conditions: []Condition{{"model", OpGt, "5"}}}),
	}
	for _, def := range cases {
		err := ValidateSignal(&def)
		var se *SignalError
		if !errors.As(err, &se) || se.Kind != "validation" {
			t.Fatalf("%s: %v", def.SignalType, err)
		}
	}
}

func TestCustomEvaluateAndCRUD(t *testing.T) {
	now := time.Now().UnixMilli()
	spans := []tracetypes.SpanRecord{
		mkSpan("trace-a", "sa1", "llm.chat", "billing-bot", now-3_000, 1_800, 1, "", map[string]any{
			"gen_ai.operation.name": "chat", "gen_ai.request.model": "openai/gpt-5-mini",
			"gen_ai.usage.input_tokens": 800, "gen_ai.usage.output_tokens": 200, "overmind.cost": 0.03,
			"overmind.input": "refund please", "overmind.output": "I cannot assist with refunds right now.",
			"custom.tier": "enterprise", "custom.retry_count": 4,
		}, nil),
		mkSpan("trace-b", "sb1", "llm.chat", "docs-bot", now-2_000, 300, 1, "", map[string]any{
			"gen_ai.operation.name": "chat", "gen_ai.request.model": "anthropic/claude-sonnet",
			"overmind.input": "hello", "overmind.output": "hi there",
		}, nil),
	}
	store := InMemory()
	runner := NewRunner(vecSource{spans}, store)
	spanRule := sampleDef("enterprise_refusal", SignalSpec{
		Scope:     ScopeSpan,
		Filters:   Filters{ServiceName: "billing-bot", SpanType: "llm", SpanNameContains: "chat", ModelContains: "gpt-5"},
		MatchMode: MatchAll,
		Conditions: []Condition{
			{"output", OpRegex, "(?i)cannot assist"},
			{"attr:custom.tier", OpEq, "enterprise"},
			{"attr:custom.retry_count", OpGte, "3"},
		},
	})
	preview, err := runner.TestCustom(&spanRule, 30)
	if err != nil {
		t.Fatal(err)
	}
	if preview.ScannedGroups != 2 || preview.MatchedGroups != 1 || len(preview.Samples) != 1 || preview.Samples[0].TraceID != "trace-a" {
		t.Fatalf("%+v", preview)
	}
	page, err := store.ListEvents(&ListFilter{}, 0, 10)
	if err != nil || page.TotalCount != 0 {
		t.Fatal(page, err)
	}
	if _, err := store.CreateCustom(&spanRule); err != nil {
		t.Fatal(err)
	}
	traceRule := sampleDef("trace_cost_or_slow", SignalSpec{
		Scope: ScopeTrace, MatchMode: MatchAny,
		Conditions: []Condition{{"trace_cost_usd", OpGte, "0.02"}, {"llm_call_count", OpGte, "5"}},
	})
	if _, err := store.CreateCustom(&traceRule); err != nil {
		t.Fatal(err)
	}
	created, err := runner.RunOnce()
	if err != nil || created != 2 {
		t.Fatalf("created %d %v", created, err)
	}
	summary, err := store.Insights(14, nil)
	if err != nil {
		t.Fatal(err)
	}
	var found bool
	for _, ins := range summary.Insights {
		if ins.SignalType == "enterprise_refusal" {
			found = ins.IsCustom && ins.Category == "custom"
		}
	}
	if !found {
		t.Fatalf("%+v", summary.Insights)
	}
	stricter := spanRule
	stricter.Spec.Conditions = append([]Condition(nil), spanRule.Spec.Conditions...)
	stricter.Spec.Conditions[2].Value = "99"
	_, changed, err := store.UpdateCustom(&stricter)
	if err != nil || !changed {
		t.Fatal(changed, err)
	}
	after, err := store.ListEvents(&ListFilter{SignalType: "enterprise_refusal"}, 0, 10)
	if err != nil || after.TotalCount != 0 {
		t.Fatal(after, err)
	}
	n, err := runner.RunOnce()
	if err != nil || n != 0 {
		t.Fatalf("rerun %d %v", n, err)
	}
	ok, err := store.DeleteCustom("trace_cost_or_slow")
	if err != nil || !ok {
		t.Fatal(ok, err)
	}
	gone, err := store.ListEvents(&ListFilter{SignalType: "trace_cost_or_slow"}, 0, 10)
	if err != nil || gone.TotalCount != 0 {
		t.Fatal(gone, err)
	}
	got, err := store.GetCustom("trace_cost_or_slow")
	if err != nil || got != nil {
		t.Fatal(got, err)
	}
}
