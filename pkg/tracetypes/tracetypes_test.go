package tracetypes

import "testing"

func TestValidatesMemoryLimitStrings(t *testing.T) {
	for _, valid := range []string{"160MB", "48MB", "1GB", "512KB", "128MiB", "2GiB", "64KiB"} {
		if !IsValidMemoryLimit(valid) {
			t.Fatalf("should accept %s", valid)
		}
	}
	for _, invalid := range []string{"", "0MB", "MB", "160 MB", "-16MB", "160TB", "160MB; DROP TABLE spans;", "160MB'", "abcMB"} {
		if IsValidMemoryLimit(invalid) {
			t.Fatalf("should reject %q", invalid)
		}
	}
}

func TestUsage(t *testing.T) {
	u := SpanUsage{}.FromAttributes(map[string]any{"genai.total_tokens": int64(9), GenAIUsageInputTokens: int64(100)})
	if u.TotalTokens == nil || *u.TotalTokens != 9 {
		t.Fatalf("reported total wins, got %#v", u.TotalTokens)
	}
	u = SpanUsage{}.FromAttributes(map[string]any{GenAIUsageInputTokens: int64(10), GenAIUsageOutputTokens: "5"})
	if u.TotalTokens == nil || *u.TotalTokens != 15 {
		t.Fatalf("prompt plus completion, got %#v", u.TotalTokens)
	}
	u = SpanUsage{}.FromAttributes(map[string]any{"http.method": "GET"})
	if u.Slice != nil || u.TotalTokens != nil || u.Cost != nil || u.CacheReadTokens != nil || u.Model != nil {
		t.Fatalf("unreported usage %#v", u)
	}
	u = SpanUsage{}.FromAttributes(map[string]any{"genai.cache_read_tokens": int64(4), "genai.prompt_tokens": int64(6)})
	if u.TotalTokens == nil || *u.TotalTokens != 6 || u.CacheReadTokens == nil || *u.CacheReadTokens != 4 {
		t.Fatalf("cache fold %#v %#v", u.TotalTokens, u.CacheReadTokens)
	}
	u = SpanUsage{}.FromAttributes(map[string]any{
		GenAIRequestModel:  "openai/gpt-5-mini",
		GenAIResponseModel: "openai/gpt-5-mini-2026-01",
	})
	if u.Model == nil || *u.Model != "openai/gpt-5-mini-2026-01" {
		t.Fatalf("model %#v", u.Model)
	}
}

func TestGroupKey(t *testing.T) {
	with := sampleSpan(map[string]any{GenAIConversationID: "conv-42"})
	if GroupKey(&with) != "conversation:conv-42" {
		t.Fatal(GroupKey(&with))
	}
	blank := sampleSpan(map[string]any{GenAIConversationID: "   "})
	if GroupKey(&blank) != "trace:0af7651916cd43dd8448eb211c80319c" {
		t.Fatal(GroupKey(&blank))
	}
	none := sampleSpan(map[string]any{})
	if GroupKey(&none) != "trace:0af7651916cd43dd8448eb211c80319c" {
		t.Fatal(GroupKey(&none))
	}
}

func sampleSpan(attrs map[string]any) SpanRecord {
	return SpanRecord{
		SpanID: "1111111111111111", TraceID: "0af7651916cd43dd8448eb211c80319c",
		Name: "agent.run", Kind: 1, StartTimeNs: 1000, EndTimeNs: 2000, DurationNs: 1000,
		ServiceName: "svc", ResourceAttrs: map[string]any{}, Attributes: attrs,
		Events: []any{}, Links: []any{},
		ReceivedAtMs: 1000,
	}
}

func TestNormalize(t *testing.T) {
	out := NormalizeAttributes(map[string]any{
		"traceloop.input": "fallback",
		OvermindInput:     "winner",
		"openai.output":   "provider-out",
		"custom.tag":      "keep",
	})
	if out[OvermindInput] != "winner" || out[OvermindOutput] != "provider-out" || out["custom.tag"] != "keep" {
		t.Fatalf("%#v", out)
	}
	if _, ok := out["traceloop.input"]; ok {
		t.Fatal("alias kept")
	}
	if _, ok := out["openai.output"]; ok {
		t.Fatal("provider key kept")
	}

	langfuse := NormalizeAttributes(map[string]any{
		"langfuse.observation.model.name":           "openai/gpt-5-mini",
		"langfuse.observation.usage_details.input":  int64(12),
		"langfuse.observation.usage_details.output": int64(8),
		"langfuse.observation.cost_details.total":   0.004,
		"langfuse.observation.type":                 "generation",
		"langfuse.session.id":                       "sess-1",
	})
	if langfuse[GenAIRequestModel] != "openai/gpt-5-mini" {
		t.Fatal(langfuse[GenAIRequestModel])
	}
	if n, _ := AsI64(langfuse[GenAIUsageTotalTokens]); n != 20 {
		t.Fatal(langfuse[GenAIUsageTotalTokens])
	}
	if c, _ := AsF64(langfuse[OvermindCost]); c != 0.004 {
		t.Fatal(langfuse[OvermindCost])
	}
	if langfuse[OvermindSpanType] != "llm" || langfuse[GenAIConversationID] != "sess-1" {
		t.Fatalf("%#v", langfuse)
	}

	posthog := NormalizeAttributes(map[string]any{
		"$ai_provider": "openrouter", "$ai_model": "openai/gpt-5-mini",
		"$ai_input_tokens": "10", "$ai_output_tokens": "5",
		"$ai_total_cost_usd": "0.001", "$ai_session_id": "ph-sess",
	})
	if posthog[GenAIProviderName] != "openrouter" {
		t.Fatal(posthog[GenAIProviderName])
	}
	if n, _ := AsI64(posthog[GenAIUsageTotalTokens]); n != 15 {
		t.Fatal(posthog[GenAIUsageTotalTokens])
	}
	if c, _ := AsF64(posthog[OvermindCost]); c != 0.001 {
		t.Fatal(posthog[OvermindCost])
	}
	if posthog[GenAIConversationID] != "ph-sess" {
		t.Fatal(posthog[GenAIConversationID])
	}

	oi := NormalizeAttributes(map[string]any{
		"openinference.span.kind":              "RETRIEVER",
		"input.value":                          "query",
		"output.value":                         "docs",
		"llm.input_messages.0.message.role":    "user",
		"llm.input_messages.0.message.content": "hi",
	})
	if oi[OvermindSpanType] != "retrieval" || oi[OvermindInput] != "query" || oi[OvermindOutput] != "docs" {
		t.Fatalf("%#v", oi)
	}
	if oi[GenAIInputMessages] != `[{"content":"hi","role":"user"}]` {
		t.Fatalf("messages %v", oi[GenAIInputMessages])
	}

	unknown := NormalizeAttributes(map[string]any{
		GenAIRequestTemperature: "nan",
		"http.method":           "GET",
	})
	if _, ok := unknown[GenAIRequestTemperature]; ok {
		t.Fatal("nan kept")
	}
	if _, ok := unknown[GenAIUsageTotalTokens]; ok {
		t.Fatal("zero filled tokens")
	}
	if unknown["http.method"] != "GET" {
		t.Fatal(unknown["http.method"])
	}
}
