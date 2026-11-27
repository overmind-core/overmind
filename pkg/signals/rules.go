package signals

import (
	"encoding/json"
	"math"
	"sort"
	"strconv"
	"strings"

	"github.com/overmind/tracing/tracetypes"
)

type RuleContext struct {
	ServiceName string
	GroupKey    string
	Spans       []*tracetypes.SpanRecord
	Params      map[string]any
}

type RuleHit struct {
	Message string
	Details Details
}

type Rule interface {
	CatalogItem() CatalogItem
	Evaluate(ctx *RuleContext) *RuleHit
}

func BuiltinRules() []Rule {
	return []Rule{
		errorsRule{}, toolErrorsRule{}, rateLimitRule{}, toolLoopRule{},
		slowTraceRule{}, excessiveLLMRule{}, highCostRule{}, highTokensRule{}, contextBloatRule{},
		emptyOutputRule{}, truncationRule{}, lowScoreRule{}, failedExpectRule{}, negativeFeedbackRule{},
		secretLeakRule{}, safetyRule{},
	}
}

func Catalog() []CatalogItem {
	rules := BuiltinRules()
	out := make([]CatalogItem, len(rules))
	for i, r := range rules {
		out[i] = r.CatalogItem()
	}
	return out
}

func IsBuiltin(signalType string) bool {
	for _, item := range Catalog() {
		if item.SignalType == signalType {
			return true
		}
	}
	return false
}

func attr(span *tracetypes.SpanRecord, key string) (any, bool) {
	if span.Attributes == nil {
		return nil, false
	}
	v, ok := span.Attributes[key]
	return v, ok
}

func attrStr(span *tracetypes.SpanRecord, key string) string {
	v, ok := attr(span, key)
	if !ok {
		return ""
	}
	s, ok := tracetypes.NonEmptyString(v)
	if !ok {
		return ""
	}
	return s
}

func nonEmptyText(v any) (string, bool) {
	if v == nil {
		return "", false
	}
	switch t := v.(type) {
	case string:
		trimmed := strings.TrimSpace(t)
		if trimmed == "" || trimmed == "[]" || trimmed == "{}" {
			return "", false
		}
		return t, true
	case []any:
		if len(t) == 0 {
			return "", false
		}
		return tracetypes.JSONText(t), true
	case map[string]any:
		if len(t) == 0 {
			return "", false
		}
		return tracetypes.JSONText(t), true
	default:
		s := tracetypes.JSONText(t)
		if s == "" || s == "[]" || s == "{}" || s == "null" {
			return "", false
		}
		return s, true
	}
}

func spanInput(span *tracetypes.SpanRecord) (string, bool) {
	if v, ok := attr(span, tracetypes.OvermindInput); ok {
		if s, ok := nonEmptyText(v); ok {
			return s, true
		}
	}
	if v, ok := attr(span, tracetypes.GenAIInputMessages); ok {
		return nonEmptyText(v)
	}
	return "", false
}

func spanOutput(span *tracetypes.SpanRecord) (string, bool) {
	if v, ok := attr(span, tracetypes.OvermindOutput); ok {
		if s, ok := nonEmptyText(v); ok {
			return s, true
		}
	}
	if v, ok := attr(span, tracetypes.GenAIOutputMessages); ok {
		return nonEmptyText(v)
	}
	return "", false
}

func spanInputTokens(span *tracetypes.SpanRecord) (int64, bool) {
	if v, ok := attr(span, tracetypes.GenAIUsageInputTokens); ok {
		if n, ok := tracetypes.AsI64(v); ok {
			return n, true
		}
	}
	if span.Usage.Slice != nil {
		if n, ok := tracetypes.AsI64(span.Usage.Slice[tracetypes.GenAIUsageInputTokens]); ok {
			return n, true
		}
	}
	return 0, false
}

func spanOutputTokens(span *tracetypes.SpanRecord) (int64, bool) {
	if v, ok := attr(span, tracetypes.GenAIUsageOutputTokens); ok {
		if n, ok := tracetypes.AsI64(v); ok {
			return n, true
		}
	}
	if span.Usage.Slice != nil {
		if n, ok := tracetypes.AsI64(span.Usage.Slice[tracetypes.GenAIUsageOutputTokens]); ok {
			return n, true
		}
	}
	return 0, false
}

func spanModel(span *tracetypes.SpanRecord) string {
	if span.Usage.Model != nil && strings.TrimSpace(*span.Usage.Model) != "" {
		return strings.TrimSpace(*span.Usage.Model)
	}
	if s := attrStr(span, tracetypes.GenAIResponseModel); s != "" {
		return s
	}
	return attrStr(span, tracetypes.GenAIRequestModel)
}

func isErrorSpan(span *tracetypes.SpanRecord) bool {
	if span.StatusCode == 2 {
		return true
	}
	if v, ok := attr(span, tracetypes.ErrorType); ok {
		_, ok := nonEmptyText(v)
		return ok
	}
	return false
}

func isToolSpan(span *tracetypes.SpanRecord) bool {
	if strings.EqualFold(attrStr(span, tracetypes.OvermindSpanType), "tool") {
		return true
	}
	if strings.EqualFold(attrStr(span, tracetypes.GenAIOperationName), "execute_tool") {
		return true
	}
	return attrStr(span, tracetypes.GenAIToolName) != ""
}

func toolName(span *tracetypes.SpanRecord) string {
	if s := attrStr(span, tracetypes.GenAIToolName); s != "" {
		return s
	}
	if isToolSpan(span) {
		return span.Name
	}
	return ""
}

func isLLMSpan(span *tracetypes.SpanRecord) bool {
	if st := attrStr(span, tracetypes.OvermindSpanType); st != "" {
		return strings.EqualFold(st, "llm")
	}
	if op := attrStr(span, tracetypes.GenAIOperationName); op != "" {
		switch strings.ToLower(op) {
		case "chat", "generate_content", "embeddings", "llm", "generation", "completion", "text_completion":
			return true
		default:
			return false
		}
	}
	return attrStr(span, tracetypes.GenAIRequestModel) != "" || attrStr(span, tracetypes.GenAIResponseModel) != "" || span.Usage.TotalTokens != nil
}

func round2(v float64) float64 { return math.Round(v*100) / 100 }

func groupWallMs(spans []*tracetypes.SpanRecord) (float64, bool) {
	if len(spans) == 0 {
		return 0, false
	}
	minStart, maxEnd := spans[0].StartTimeNs, spans[0].EndTimeNs
	maxDur := spans[0].DurationNs
	for _, s := range spans[1:] {
		if s.StartTimeNs < minStart {
			minStart = s.StartTimeNs
		}
		if s.EndTimeNs > maxEnd {
			maxEnd = s.EndTimeNs
		}
		if s.DurationNs > maxDur {
			maxDur = s.DurationNs
		}
	}
	wall := maxEnd - minStart
	if maxDur > wall {
		wall = maxDur
	}
	if wall < 0 {
		wall = 0
	}
	return round2(float64(wall) / 1e6), true
}

func statusName(code int32) string {
	switch code {
	case 2:
		return "error"
	case 1:
		return "ok"
	default:
		return "unset"
	}
}

func evidenceFrom(span *tracetypes.SpanRecord, reason *string) Evidence {
	ev := Evidence{
		SpanID: span.SpanID, TraceID: span.TraceID, Name: span.Name,
		Status: statusName(span.StatusCode), DurationMs: round2(float64(span.DurationNs) / 1e6),
		Tokens: span.Usage.TotalTokens, Cost: span.Usage.Cost,
	}
	if st := attrStr(span, tracetypes.OvermindSpanType); st != "" {
		ev.SpanType = &st
	}
	if strings.TrimSpace(span.StatusMessage) != "" {
		s := ClipAndRedact(span.StatusMessage, MaxExcerptChars)
		ev.StatusMessage = &s
	}
	if m := spanModel(span); m != "" {
		ev.Model = &m
	}
	if t := attrStr(span, tracetypes.GenAIToolName); t != "" {
		ev.Tool = &t
	}
	if in, ok := spanInput(span); ok {
		s := ClipAndRedact(in, MaxExcerptChars)
		ev.Input = &s
	}
	if out, ok := spanOutput(span); ok {
		s := ClipAndRedact(out, MaxExcerptChars)
		ev.Output = &s
	}
	if reason != nil {
		s := ClipAndRedact(*reason, MaxExcerptChars)
		ev.Reason = &s
	}
	return ev
}

func unique(in []string) []string {
	seen := map[string]struct{}{}
	var out []string
	for _, s := range in {
		if _, ok := seen[s]; ok {
			continue
		}
		seen[s] = struct{}{}
		out = append(out, s)
	}
	if out == nil {
		out = []string{}
	}
	return out
}

func buildDetails(ctx *RuleContext, offending []offend, why string, params, measurements map[string]any, actions []Action) Details {
	var groupTraces, traces, spans []string
	for _, s := range ctx.Spans {
		groupTraces = append(groupTraces, s.TraceID)
	}
	for _, o := range offending {
		traces = append(traces, o.span.TraceID)
		spans = append(spans, o.span.SpanID)
	}
	n := len(offending)
	if n > MaxEvidenceItems {
		n = MaxEvidenceItems
	}
	ev := make([]Evidence, 0, n)
	for i := 0; i < n; i++ {
		ev = append(ev, evidenceFrom(offending[i].span, offending[i].reason))
	}
	if params == nil {
		params = map[string]any{}
	}
	if measurements == nil {
		measurements = map[string]any{}
	}
	if actions == nil {
		actions = []Action{}
	}
	return Details{
		Spans: len(ctx.Spans), Group: ctx.GroupKey, TraceIDs: unique(traces), GroupTraceIDs: unique(groupTraces), SpanIDs: unique(spans),
		Why: why, Parameters: params, Measurements: measurements, Evidence: ev, EvidenceTruncated: len(offending) > MaxEvidenceItems, RecommendedActions: actions,
	}
}

type offend struct {
	span   *tracetypes.SpanRecord
	reason *string
}

func rs(s string) *string { return &s }

func paramF64(p map[string]any, key string, def float64) float64 {
	if p == nil {
		return def
	}
	if n, ok := tracetypes.AsF64(p[key]); ok {
		return n
	}
	return def
}

func paramI64(p map[string]any, key string, def int64) int64 {
	if p == nil {
		return def
	}
	if n, ok := tracetypes.AsI64(p[key]); ok {
		return n
	}
	return def
}

func item(signalType, title, description, category string, sev Severity, params map[string]any, remedy string) CatalogItem {
	if params == nil {
		params = map[string]any{}
	}
	return CatalogItem{SignalType: signalType, Title: title, Description: description, Category: category, Severity: sev, DefaultEnabled: true, DefaultParams: params, Remedy: remedy}
}

func finishReasons(span *tracetypes.SpanRecord) []string {
	var out []string
	for _, key := range []string{tracetypes.GenAIResponseFinishReasons, "gen_ai.response.finish_reason", "finish_reason", "finish_reasons"} {
		v, ok := attr(span, key)
		if !ok {
			continue
		}
		collectReasons(v, &out)
	}
	return out
}

func collectReasons(v any, out *[]string) {
	switch t := v.(type) {
	case []any:
		for _, item := range t {
			collectReasons(item, out)
		}
	case string:
		trimmed := strings.TrimSpace(t)
		if trimmed == "" {
			return
		}
		if strings.HasPrefix(trimmed, "[") {
			var parsed any
			if json.Unmarshal([]byte(trimmed), &parsed) == nil {
				collectReasons(parsed, out)
				return
			}
		}
		for _, part := range strings.Split(trimmed, ",") {
			cleaned := strings.Trim(strings.TrimSpace(part), `"`)
			if cleaned != "" && !containsStr(*out, cleaned) {
				*out = append(*out, cleaned)
			}
		}
	}
}

func errorTexts(span *tracetypes.SpanRecord) []string {
	var texts []string
	if strings.TrimSpace(span.StatusMessage) != "" {
		texts = append(texts, strings.TrimSpace(span.StatusMessage))
	}
	if v, ok := attr(span, tracetypes.ErrorType); ok {
		if s, ok := nonEmptyText(v); ok {
			texts = append(texts, s)
		}
	}
	if span.Attributes != nil {
		for _, key := range tracetypes.SortedKeys(span.Attributes) {
			if key == tracetypes.ErrorType {
				continue
			}
			lower := strings.ToLower(key)
			if strings.Contains(lower, "error") || strings.Contains(lower, "exception") {
				if s, ok := nonEmptyText(span.Attributes[key]); ok {
					texts = append(texts, s)
				}
			}
		}
	}
	for _, event := range tracetypes.AsArray(span.Events) {
		obj := tracetypes.AsObject(event)
		if obj == nil {
			continue
		}
		name, _ := obj["name"].(string)
		if !strings.EqualFold(name, "exception") && !strings.Contains(strings.ToLower(name), "error") {
			continue
		}
		attrs := tracetypes.AsObject(obj["attributes"])
		if attrs == nil {
			continue
		}
		for _, key := range []string{"exception.type", "exception.message", "error.type", "message"} {
			if s, ok := nonEmptyText(attrs[key]); ok {
				texts = append(texts, s)
			}
		}
	}
	return texts
}

func containsHTTP(text, code string) bool {
	b := []byte(text)
	needle := []byte(code)
	if len(b) < len(needle) {
		return false
	}
	pos := 0
	for {
		idx := strings.Index(text[pos:], code)
		if idx < 0 {
			return false
		}
		start := pos + idx
		end := start + len(needle)
		before := start == 0 || b[start-1] < '0' || b[start-1] > '9'
		after := end == len(b) || b[end] < '0' || b[end] > '9'
		if before && after {
			return true
		}
		pos = start + 1
	}
}

func feedbackMeta(key string) bool {
	lower := strings.ToLower(key)
	leaf := lower
	if i := strings.LastIndex(lower, "."); i >= 0 {
		leaf = lower[i+1:]
	}
	switch leaf {
	case "id", "user_id", "userid", "user", "comment", "reason", "note", "notes", "source", "timestamp", "created_at", "updated_at", "label", "category":
		return true
	}
	return strings.HasSuffix(leaf, "_id")
}

type errorsRule struct{}

func (errorsRule) CatalogItem() CatalogItem {
	return item("errors", "Span errors", "Fires when any span finishes with ERROR status or sets error.type.", "reliability", SeverityHigh, nil, "Inspect failing spans, exception messages, and upstream tool or model errors.")
}
func (errorsRule) Evaluate(ctx *RuleContext) *RuleHit {
	var off []offend
	for _, span := range ctx.Spans {
		if !isErrorSpan(span) {
			continue
		}
		errType, has := "", false
		if v, ok := attr(span, tracetypes.ErrorType); ok {
			errType, has = nonEmptyText(v)
		}
		msg := strings.TrimSpace(span.StatusMessage)
		var reason string
		switch {
		case has && msg != "":
			reason = errType + ": " + msg
		case has:
			reason = errType
		case msg != "":
			reason = msg
		default:
			reason = "status_code=ERROR"
		}
		off = append(off, offend{span, rs(reason)})
	}
	if len(off) == 0 {
		return nil
	}
	msg := off[0].span.Name + " failed: " + ClipAndRedact(*off[0].reason, 120)
	if len(off) > 1 {
		msg = strconv.Itoa(len(off)) + " errored spans (first: " + off[0].span.Name + ")"
	}
	return &RuleHit{msg, buildDetails(ctx, off, strconv.Itoa(len(off))+" of "+strconv.Itoa(len(ctx.Spans))+" spans recorded an error status or error.type.", nil, map[string]any{"error_span_count": len(off), "total_span_count": len(ctx.Spans)}, []Action{{"inspect_trace", "Open trace and inspect failing span"}})}
}

type toolErrorsRule struct{}

func (toolErrorsRule) CatalogItem() CatalogItem {
	return item("tool_errors", "Tool execution errors", "Fires when a tool span finishes with ERROR status or sets error.type.", "reliability", SeverityHigh, nil, "Validate tool schemas, handle downstream failures gracefully, and return structured error feedback to the model.")
}
func (toolErrorsRule) Evaluate(ctx *RuleContext) *RuleHit {
	var off []offend
	for _, span := range ctx.Spans {
		if isToolSpan(span) && isErrorSpan(span) {
			tool := toolName(span)
			if tool == "" {
				tool = span.Name
			}
			off = append(off, offend{span, rs("tool `" + tool + "` failed")})
		}
	}
	if len(off) == 0 {
		return nil
	}
	return &RuleHit{"tool errors", buildDetails(ctx, off, "tool spans failed", nil, map[string]any{"tool_error_count": len(off)}, []Action{{"check_tool", "Inspect failing tool arguments and error response"}})}
}

type rateLimitRule struct{}

func (rateLimitRule) CatalogItem() CatalogItem {
	return item("rate_limit_or_timeout", "Rate limit or timeout", "Fires on provider rate limits (429), upstream overload (503/504), or timeout failures.", "reliability", SeverityHigh, nil, "Add exponential backoff with jitter, configure fallback models/providers, or raise upstream timeout budgets.")
}
func (rateLimitRule) Evaluate(ctx *RuleContext) *RuleHit {
	subs := []string{"rate_limit", "rate limit", "ratelimit", "too many requests", "overloaded", "gateway timeout", "timed out", "timeout", "service unavailable", "deadline exceeded"}
	var off []offend
	for _, span := range ctx.Spans {
		matched := false
		for _, key := range []string{"http.response.status_code", "http.status_code"} {
			if v, ok := attr(span, key); ok {
				if n, ok := tracetypes.AsI64(v); ok && (n == 429 || n == 503 || n == 504) {
					matched = true
				}
			}
		}
		if !matched {
			for _, text := range errorTexts(span) {
				lower := strings.ToLower(text)
				for _, code := range []string{"429", "503", "504"} {
					if containsHTTP(text, code) {
						matched = true
					}
				}
				for _, needle := range subs {
					if strings.Contains(lower, needle) {
						matched = true
					}
				}
				if matched {
					break
				}
			}
		}
		if matched {
			off = append(off, offend{span, rs("rate limit or timeout")})
		}
	}
	if len(off) == 0 {
		return nil
	}
	return &RuleHit{"rate limit", buildDetails(ctx, off, "rate-limit, overload, or timeout", nil, map[string]any{"matched_span_count": len(off)}, []Action{{"add_retry", "Configure retry backoff or fallback provider"}})}
}

type toolLoopRule struct{}

func (toolLoopRule) CatalogItem() CatalogItem {
	return item("tool_loop", "Repeated tool calls", "Fires when the same tool is invoked at least max_repeats times in one run.", "reliability", SeverityHigh, map[string]any{"max_repeats": 3}, "Add retry bounds, return actionable tool errors, or clarify tool instructions.")
}
func (toolLoopRule) Evaluate(ctx *RuleContext) *RuleHit {
	maxRepeats := int(paramI64(ctx.Params, "max_repeats", 3))
	if maxRepeats < 2 {
		maxRepeats = 2
	}
	by := map[string][]*tracetypes.SpanRecord{}
	for _, span := range ctx.Spans {
		if name := toolName(span); name != "" {
			by[name] = append(by[name], span)
		}
	}
	var off []offend
	for _, spans := range by {
		if len(spans) >= maxRepeats {
			for _, span := range spans {
				off = append(off, offend{span, rs("repeated tool")})
			}
		}
	}
	if len(off) == 0 {
		return nil
	}
	return &RuleHit{"tool loop", buildDetails(ctx, off, "tool repeated", map[string]any{"max_repeats": maxRepeats}, map[string]any{}, []Action{{"check_tool", "Inspect repeated tool arguments and results"}})}
}

type slowTraceRule struct{}

func (slowTraceRule) CatalogItem() CatalogItem {
	return item("slow_trace", "Slow execution", "Fires when group wall-clock duration exceeds threshold_ms.", "performance", SeverityMedium, map[string]any{"threshold_ms": 5000}, "Profile the slowest LLM and tool spans; parallelize independent calls or lower latency models.")
}
func (slowTraceRule) Evaluate(ctx *RuleContext) *RuleHit {
	threshold := paramF64(ctx.Params, "threshold_ms", 5000)
	dur, ok := groupWallMs(ctx.Spans)
	if !ok || dur < threshold {
		return nil
	}
	ranked := append([]*tracetypes.SpanRecord(nil), ctx.Spans...)
	sort.Slice(ranked, func(i, j int) bool { return ranked[i].DurationNs > ranked[j].DurationNs })
	var off []offend
	for _, s := range ranked {
		off = append(off, offend{s, rs("slow")})
	}
	return &RuleHit{"slow", buildDetails(ctx, off, "wall clock exceeded", map[string]any{"threshold_ms": threshold}, map[string]any{"duration_ms": dur}, []Action{{"inspect_trace", "Inspect waterfall for latency bottleneck"}})}
}

type excessiveLLMRule struct{}

func (excessiveLLMRule) CatalogItem() CatalogItem {
	return item("excessive_llm_calls", "Excessive LLM calls", "Fires when a trace or conversation makes at least max_calls LLM invocations.", "performance", SeverityMedium, map[string]any{"max_calls": 8}, "Cap agent reasoning turns, batch tool calls, or consolidate multi-step prompts into fewer LLM rounds.")
}
func (excessiveLLMRule) Evaluate(ctx *RuleContext) *RuleHit {
	maxCalls := int(paramI64(ctx.Params, "max_calls", 8))
	if maxCalls < 1 {
		maxCalls = 1
	}
	var llm []*tracetypes.SpanRecord
	for _, s := range ctx.Spans {
		if isLLMSpan(s) {
			llm = append(llm, s)
		}
	}
	if len(llm) < maxCalls {
		return nil
	}
	var off []offend
	for _, s := range llm {
		off = append(off, offend{s, rs("llm call")})
	}
	return &RuleHit{"excessive llm", buildDetails(ctx, off, "too many llm calls", map[string]any{"max_calls": maxCalls}, map[string]any{"llm_call_count": len(llm)}, []Action{{"bound_turns", "Inspect turn loop and cap max reasoning steps"}})}
}

type highCostRule struct{}

func (highCostRule) CatalogItem() CatalogItem {
	return item("high_cost", "High cost", "Fires when total cost across a trace or conversation reaches threshold_usd.", "cost", SeverityMedium, map[string]any{"threshold_usd": 0.05}, "Check prompt size, repeated LLM steps, or route routine calls to a smaller model.")
}
func (highCostRule) Evaluate(ctx *RuleContext) *RuleHit {
	threshold := paramF64(ctx.Params, "threshold_usd", 0.05)
	totals := (tracetypes.UsageTotals{}).Sum(ctx.Spans)
	if totals.TotalCost == nil || *totals.TotalCost < threshold {
		return nil
	}
	var off []offend
	for _, s := range ctx.Spans {
		if s.Usage.Cost != nil {
			off = append(off, offend{s, rs("cost")})
		}
	}
	return &RuleHit{"high cost", buildDetails(ctx, off, "cost exceeded", map[string]any{"threshold_usd": threshold}, map[string]any{"total_cost_usd": *totals.TotalCost}, []Action{{"optimize_prompt", "Review highest-cost LLM calls"}})}
}

type highTokensRule struct{}

func (highTokensRule) CatalogItem() CatalogItem {
	return item("high_tokens", "High token usage", "Fires when total tokens across a trace or conversation reach threshold_tokens.", "cost", SeverityMedium, map[string]any{"threshold_tokens": 16000}, "Trim retrieved context, summarize conversation history, or cap max output tokens.")
}
func (highTokensRule) Evaluate(ctx *RuleContext) *RuleHit {
	threshold := paramI64(ctx.Params, "threshold_tokens", 16000)
	totals := (tracetypes.UsageTotals{}).Sum(ctx.Spans)
	if totals.TotalTokens == nil || *totals.TotalTokens < threshold {
		return nil
	}
	var off []offend
	for _, s := range ctx.Spans {
		if s.Usage.TotalTokens != nil {
			off = append(off, offend{s, rs("tokens")})
		}
	}
	return &RuleHit{"high tokens", buildDetails(ctx, off, "tokens exceeded", map[string]any{"threshold_tokens": threshold}, map[string]any{"total_tokens": *totals.TotalTokens}, []Action{{"optimize_prompt", "Inspect token-heavy prompts and completions"}})}
}

type contextBloatRule struct{}

func (contextBloatRule) CatalogItem() CatalogItem {
	return item("context_bloat", "Context bloat", "Fires when a single LLM span has input_tokens at or above threshold_input_tokens.", "cost", SeverityMedium, map[string]any{"threshold_input_tokens": 12000}, "Prune conversation history, limit retrieved document chunks, or compact tool outputs before passing them back to the model.")
}
func (contextBloatRule) Evaluate(ctx *RuleContext) *RuleHit {
	threshold := paramI64(ctx.Params, "threshold_input_tokens", 12000)
	if threshold < 1 {
		threshold = 1
	}
	var off []offend
	for _, s := range ctx.Spans {
		st := attrStr(s, tracetypes.OvermindSpanType)
		if st != "" && !strings.EqualFold(st, "llm") {
			continue
		}
		if in, ok := spanInputTokens(s); ok && in >= threshold {
			off = append(off, offend{s, rs("input tokens")})
		}
	}
	if len(off) == 0 {
		return nil
	}
	return &RuleHit{"context bloat", buildDetails(ctx, off, "input tokens exceeded", map[string]any{"threshold_input_tokens": threshold}, map[string]any{"bloated_span_count": len(off)}, []Action{{"trim_context", "Trim prompt history and retrieved chunks"}})}
}

type emptyOutputRule struct{}

func (emptyOutputRule) CatalogItem() CatalogItem {
	return item("empty_output", "Empty output", "Fires when a non-errored LLM or agent span has input recorded but no output.", "quality", SeverityMedium, nil, "Check model finish reasons, token limits, or output instrumentation on the affected span.")
}
func (emptyOutputRule) Evaluate(ctx *RuleContext) *RuleHit {
	var off []offend
	for _, span := range ctx.Spans {
		if isErrorSpan(span) {
			continue
		}
		st := attrStr(span, tracetypes.OvermindSpanType)
		llmOrAgent := st == "llm" || st == "agent" || attrStr(span, tracetypes.GenAIRequestModel) != "" || attrStr(span, tracetypes.GenAIResponseModel) != "" || func() bool { _, ok := attr(span, tracetypes.GenAIInputMessages); return ok }()
		if !llmOrAgent {
			continue
		}
		if _, in := spanInput(span); in {
			if _, out := spanOutput(span); !out {
				off = append(off, offend{span, rs("empty output")})
			}
		}
	}
	if len(off) == 0 {
		return nil
	}
	return &RuleHit{"empty output", buildDetails(ctx, off, "empty output", nil, map[string]any{"empty_output_spans": len(off)}, []Action{{"inspect_trace", "Check finish_reasons and span output attributes"}})}
}

type truncationRule struct{}

func (truncationRule) CatalogItem() CatalogItem {
	return item("output_truncation", "Truncated output", "Fires when an LLM span hits its output token limit (finish reason length or max_tokens).", "quality", SeverityMedium, nil, "Raise max_tokens, ask for more concise responses, or handle continuation when finish_reason=length.")
}
func (truncationRule) Evaluate(ctx *RuleContext) *RuleHit {
	var off []offend
	for _, span := range ctx.Spans {
		for _, r := range finishReasons(span) {
			lower := strings.ToLower(r)
			if lower == "length" || lower == "max_tokens" || lower == "max_output_tokens" || strings.Contains(lower, "max_tokens") {
				off = append(off, offend{span, rs("truncated")})
				break
			}
		}
	}
	if len(off) == 0 {
		return nil
	}
	return &RuleHit{"truncated", buildDetails(ctx, off, "truncated", nil, map[string]any{"truncated_span_count": len(off)}, []Action{{"increase_max_tokens", "Increase max_tokens or tighten response format"}})}
}

type lowScoreRule struct{}

func (lowScoreRule) CatalogItem() CatalogItem {
	return item("low_score", "Low evaluation score", "Fires when a score attribute or overmind.score event falls below min_score.", "quality", SeverityHigh, map[string]any{"min_score": 0.7}, "Inspect low-scoring outputs and rubric feedback to refine prompts or retrieval.")
}
func (lowScoreRule) Evaluate(ctx *RuleContext) *RuleHit {
	minScore := paramF64(ctx.Params, "min_score", 0.7)
	var off []offend
	found := false
	for _, span := range ctx.Spans {
		hit := false
		if span.Attributes != nil {
			for _, key := range tracetypes.SortedKeys(span.Attributes) {
				if key != "score" && !strings.HasPrefix(key, tracetypes.OvermindScorePrefix) {
					continue
				}
				if n, ok := tracetypes.AsF64(span.Attributes[key]); ok && n < minScore {
					hit = true
					found = true
				}
			}
		}
		for _, event := range tracetypes.AsArray(span.Events) {
			obj := tracetypes.AsObject(event)
			if obj == nil || obj["name"] != "overmind.score" {
				continue
			}
			attrs := tracetypes.AsObject(obj["attributes"])
			if attrs == nil {
				continue
			}
			for _, key := range tracetypes.SortedKeys(attrs) {
				if key != "score" && !strings.HasPrefix(key, tracetypes.OvermindScorePrefix) {
					continue
				}
				if n, ok := tracetypes.AsF64(attrs[key]); ok && n < minScore {
					hit = true
					found = true
				}
			}
		}
		if hit {
			off = append(off, offend{span, rs("low score")})
		}
	}
	if !found {
		return nil
	}
	return &RuleHit{"low score", buildDetails(ctx, off, "score below threshold", map[string]any{"min_score": minScore}, map[string]any{"low_score_span_count": len(off)}, []Action{{"review_eval", "Review score reason and span output"}})}
}

type failedExpectRule struct{}

func (failedExpectRule) CatalogItem() CatalogItem {
	return item("failed_expectations", "Failed expectations", "Fires when overmind.expectations contains any check with passed=false or status=failed.", "quality", SeverityHigh, nil, "Inspect failing expectation checks against the span output and adjust prompts, guardrails, or tool behavior.")
}
func (failedExpectRule) Evaluate(ctx *RuleContext) *RuleHit {
	var off []offend
	for _, span := range ctx.Spans {
		raw, ok := attr(span, tracetypes.OvermindExpectations)
		if !ok {
			continue
		}
		value := raw
		if s, ok := raw.(string); ok {
			var parsed any
			if json.Unmarshal([]byte(strings.TrimSpace(s)), &parsed) != nil {
				continue
			}
			value = parsed
		}
		var items []any
		switch t := value.(type) {
		case []any:
			items = t
		case map[string]any:
			if arr, ok := t["items"].([]any); ok {
				items = arr
			} else if arr, ok := t["expectations"].([]any); ok {
				items = arr
			} else if arr, ok := t["results"].([]any); ok {
				items = arr
			} else {
				items = []any{t}
			}
		default:
			continue
		}
		failed := false
		for _, item := range items {
			obj := tracetypes.AsObject(item)
			if obj == nil {
				continue
			}
			if b, ok := obj["passed"].(bool); ok && !b {
				failed = true
			}
			if s, ok := obj["passed"].(string); ok && strings.EqualFold(strings.TrimSpace(s), "false") {
				failed = true
			}
			if s, ok := obj["status"].(string); ok {
				switch strings.ToLower(strings.TrimSpace(s)) {
				case "failed", "fail", "error":
					failed = true
				}
			}
		}
		if failed {
			off = append(off, offend{span, rs("expectation failed")})
		}
	}
	if len(off) == 0 {
		return nil
	}
	return &RuleHit{"failed expectations", buildDetails(ctx, off, "expectations failed", nil, map[string]any{"failed_span_count": len(off)}, []Action{{"review_expectations", "Review failed expectations and span output"}})}
}

type negativeFeedbackRule struct{}

func (negativeFeedbackRule) CatalogItem() CatalogItem {
	return item("negative_feedback", "Negative user feedback", "Fires when overmind.feedback.* attributes or overmind.feedback events record negative sentiment or score < 0.5.", "quality", SeverityHigh, nil, "Review user feedback comments and full trace context to identify root causes and add regression evals.")
}
func negativeFeedbackValue(v any) bool {
	if b, ok := v.(bool); ok {
		return !b
	}
	if n, ok := tracetypes.AsF64(v); ok {
		if _, isStr := v.(string); isStr {
			s := strings.ToLower(strings.TrimSpace(v.(string)))
			switch s {
			case "down", "thumbs_down", "thumbs-down", "thumb_down", "negative", "neg", "bad", "dislike", "false", "no":
				return true
			}
		}
		if _, isNum := v.(float64); isNum || isWhole(v) {
			return n < 0.5
		}
		if s, ok := v.(string); ok {
			if f, err := strconv.ParseFloat(strings.TrimSpace(s), 64); err == nil && !math.IsNaN(f) && f < 0.5 {
				return true
			}
		}
	}
	if s, ok := v.(string); ok {
		switch strings.ToLower(strings.TrimSpace(s)) {
		case "down", "thumbs_down", "thumbs-down", "thumb_down", "negative", "neg", "bad", "dislike", "false", "no":
			return true
		}
	}
	return false
}

func isWhole(v any) bool {
	switch v.(type) {
	case int, int64, int32:
		return true
	default:
		return false
	}
}

func (negativeFeedbackRule) Evaluate(ctx *RuleContext) *RuleHit {
	var off []offend
	for _, span := range ctx.Spans {
		hit := false
		if span.Attributes != nil {
			for _, key := range tracetypes.SortedKeys(span.Attributes) {
				isFB := key == "overmind.feedback" || strings.HasPrefix(key, tracetypes.OvermindFeedbackPrefix)
				if !isFB || feedbackMeta(key) {
					continue
				}
				val := span.Attributes[key]
				if obj := tracetypes.AsObject(val); obj != nil {
					for _, sk := range tracetypes.SortedKeys(obj) {
						if feedbackMeta(sk) {
							continue
						}
						if negativeFeedbackValue(obj[sk]) {
							hit = true
						}
					}
				} else if negativeFeedbackValue(val) {
					hit = true
				}
			}
		}
		for _, event := range tracetypes.AsArray(span.Events) {
			obj := tracetypes.AsObject(event)
			if obj == nil {
				continue
			}
			name, _ := obj["name"].(string)
			if name != "overmind.feedback" && !strings.HasPrefix(name, tracetypes.OvermindFeedbackPrefix) {
				continue
			}
			attrs := tracetypes.AsObject(obj["attributes"])
			if attrs == nil {
				continue
			}
			for _, key := range tracetypes.SortedKeys(attrs) {
				if feedbackMeta(key) {
					continue
				}
				if negativeFeedbackValue(attrs[key]) {
					hit = true
				}
			}
		}
		if hit {
			off = append(off, offend{span, rs("negative feedback")})
		}
	}
	if len(off) == 0 {
		return nil
	}
	return &RuleHit{"negative feedback", buildDetails(ctx, off, "negative feedback", nil, map[string]any{"affected_span_count": len(off)}, []Action{{"review_feedback", "Inspect user feedback and conversation trace"}})}
}

type secretLeakRule struct{}

func (secretLeakRule) CatalogItem() CatalogItem {
	return item("secret_leak", "Potential secret leak", "Fires when API keys, GitHub tokens, AWS keys, or Bearer tokens appear in span output or messages.", "safety", SeverityHigh, nil, "Rotate exposed credentials immediately and scrub secrets before returning or logging model output.")
}
func (secretLeakRule) Evaluate(ctx *RuleContext) *RuleHit {
	fields := []string{tracetypes.GenAIOutputMessages, tracetypes.OvermindOutput, tracetypes.GenAIInputMessages, tracetypes.OvermindInput, tracetypes.GenAIToolCallResult, tracetypes.GenAIToolCallArguments}
	var off []offend
	for _, span := range ctx.Spans {
		for _, field := range fields {
			v, ok := attr(span, field)
			if !ok {
				continue
			}
			text, ok := nonEmptyText(v)
			if !ok {
				continue
			}
			if len(FindSecretMatches(text)) > 0 {
				off = append(off, offend{span, rs("secret in " + field)})
				break
			}
		}
	}
	if len(off) == 0 {
		return nil
	}
	return &RuleHit{"secret leak", buildDetails(ctx, off, "credential pattern detected", nil, map[string]any{"matched_span_count": len(off)}, []Action{{"rotate_secret", "Rotate exposed credential and add output redaction"}})}
}

type safetyRule struct{}

func (safetyRule) CatalogItem() CatalogItem {
	return item("safety_or_refusal", "Safety block or refusal", "Fires when a provider blocks a request for safety/content_filter reasons or returns a safety finish reason.", "safety", SeverityHigh, nil, "Review blocked prompts and provider safety thresholds; add user-facing handling for safety refusals.")
}
func (safetyRule) Evaluate(ctx *RuleContext) *RuleHit {
	finishKW := []string{"content_filter", "safety", "refusal", "prohibited_content", "recitation", "blocklist", "spii"}
	errKW := []string{"safety", "content_filter", "content filter", "blocked", "refusal", "moderation", "prohibited_content"}
	var off []offend
	for _, span := range ctx.Spans {
		hit := false
		for _, reason := range finishReasons(span) {
			lower := strings.ToLower(reason)
			for _, kw := range finishKW {
				if strings.Contains(lower, kw) {
					hit = true
				}
			}
		}
		if !hit {
			for _, text := range errorTexts(span) {
				lower := strings.ToLower(text)
				for _, kw := range errKW {
					if strings.Contains(lower, kw) {
						hit = true
					}
				}
				if hit {
					break
				}
			}
		}
		if hit {
			off = append(off, offend{span, rs("safety")})
		}
	}
	if len(off) == 0 {
		return nil
	}
	return &RuleHit{"safety", buildDetails(ctx, off, "safety block", nil, map[string]any{"matched_span_count": len(off)}, []Action{{"review_safety", "Inspect blocked prompt and provider safety policy"}})}
}
