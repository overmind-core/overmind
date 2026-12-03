package tracetypes

import "strings"

var UsageAttrKeys = []string{
	GenAIUsageTotalTokens,
	GenAIUsageInputTokens,
	GenAIUsageOutputTokens,
	GenAIUsageCacheReadTokens,
	OvermindCost,
	GenAIResponseModel,
	GenAIRequestModel,
}

// SpanUsage is derived at ingest. Nil means the span did not report the value.
type SpanUsage struct {
	Slice           map[string]any `json:"slice,omitempty"`
	TotalTokens     *int64         `json:"total_tokens,omitempty"`
	Cost            *float64       `json:"cost,omitempty"`
	CacheReadTokens *int64         `json:"cache_read_tokens,omitempty"`
	Model           *string        `json:"model,omitempty"`
}

func (SpanUsage) FromNormalized(attrs map[string]any) SpanUsage {
	slice := map[string]any{}
	for _, key := range UsageAttrKeys {
		v, ok := attrs[key]
		if !ok || v == nil {
			continue
		}
		slice[key] = v
	}
	if len(slice) == 0 {
		return SpanUsage{}
	}
	var model *string
	for _, key := range []string{GenAIResponseModel, GenAIRequestModel} {
		if s, ok := slice[key].(string); ok && strings.TrimSpace(s) != "" {
			t := strings.TrimSpace(s)
			model = &t
			break
		}
	}
	var total *int64
	if v, ok := slice[GenAIUsageTotalTokens]; ok {
		if n, ok := AsI64(v); ok {
			total = &n
		}
	}
	var cost *float64
	if v, ok := slice[OvermindCost]; ok {
		if n, ok := AsF64(v); ok {
			cost = &n
		}
	}
	var cache *int64
	if v, ok := slice[GenAIUsageCacheReadTokens]; ok {
		if n, ok := AsI64(v); ok {
			cache = &n
		}
	}
	return SpanUsage{
		Slice:           slice,
		TotalTokens:     total,
		Cost:            cost,
		CacheReadTokens: cache,
		Model:           model,
	}
}

func (SpanUsage) FromAttributes(attrs map[string]any) SpanUsage {
	return SpanUsage{}.FromNormalized(NormalizeAttributes(attrs))
}
