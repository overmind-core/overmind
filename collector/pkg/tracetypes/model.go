package tracetypes

import "math"

// SpanRecord is one stored span. Unknown usage stays nil.
type SpanRecord struct {
	SpanID        string         `json:"span_id"`
	TraceID       string         `json:"trace_id"`
	ParentSpanID  *string        `json:"parent_span_id"`
	Name          string         `json:"name"`
	Kind          int32          `json:"kind"`
	StartTimeNs   int64          `json:"start_time_ns"`
	EndTimeNs     int64          `json:"end_time_ns"`
	DurationNs    int64          `json:"duration_ns"`
	StatusCode    int32          `json:"status_code"`
	StatusMessage string         `json:"status_message"`
	ServiceName   string         `json:"service_name"`
	ResourceAttrs map[string]any `json:"resource_attrs"`
	ScopeName     string         `json:"scope_name"`
	ScopeVersion  string         `json:"scope_version"`
	Attributes    map[string]any `json:"attributes"`
	Events        any            `json:"events"`
	Links         any            `json:"links"`
	Usage         SpanUsage      `json:"usage"`
	ReceivedAtMs  int64          `json:"received_at_ms"`
}

type SpanEventRecord struct {
	TraceID      string         `json:"trace_id"`
	SpanID       string         `json:"span_id"`
	SpanName     string         `json:"span_name"`
	ServiceName  string         `json:"service_name"`
	Name         string         `json:"name"`
	TimeNs       int64          `json:"time_ns"`
	Attributes   map[string]any `json:"attributes"`
	ReceivedAtMs int64          `json:"received_at_ms"`
}

type MetricPoint struct {
	MetricName    string         `json:"metric_name"`
	Description   string         `json:"description"`
	Unit          string         `json:"unit"`
	MetricType    string         `json:"metric_type"`
	Temporality   *string        `json:"temporality"`
	IsMonotonic   *bool          `json:"is_monotonic"`
	ServiceName   string         `json:"service_name"`
	ResourceAttrs map[string]any `json:"resource_attrs"`
	ScopeName     string         `json:"scope_name"`
	ScopeVersion  string         `json:"scope_version"`
	Attributes    map[string]any `json:"attributes"`
	StartTimeNs   *int64         `json:"start_time_ns"`
	TimeNs        int64          `json:"time_ns"`
	IntValue      *int64         `json:"int_value"`
	DoubleValue   *float64       `json:"double_value"`
	Count         *int64         `json:"count"`
	Sum           *float64       `json:"sum"`
	Min           *float64       `json:"min"`
	Max           *float64       `json:"max"`
	Buckets       any            `json:"buckets"`
	ReceivedAtMs  int64          `json:"received_at_ms"`
	TraceID       *string        `json:"trace_id"`
	SpanID        *string        `json:"span_id"`
}

type LogEntry struct {
	TimeNs         int64          `json:"time_ns"`
	ObservedTimeNs int64          `json:"observed_time_ns"`
	TraceID        *string        `json:"trace_id"`
	SpanID         *string        `json:"span_id"`
	SeverityNumber int32          `json:"severity_number"`
	SeverityText   string         `json:"severity_text"`
	Body           any            `json:"body"`
	ServiceName    string         `json:"service_name"`
	ResourceAttrs  map[string]any `json:"resource_attrs"`
	ScopeName      string         `json:"scope_name"`
	ScopeVersion   string         `json:"scope_version"`
	Attributes     map[string]any `json:"attributes"`
	ReceivedAtMs   int64          `json:"received_at_ms"`
}

// UsageTotals leaves a field nil when no span in the set reported it.
type UsageTotals struct {
	TotalTokens     *int64   `json:"total_tokens,omitempty"`
	TotalCost       *float64 `json:"total_cost,omitempty"`
	CacheReadTokens *int64   `json:"cache_read_tokens,omitempty"`
	Model           *string  `json:"model,omitempty"`
}

// Sum expects spans ordered by start time so Model is the earliest span's model.
func (UsageTotals) Sum(spans []*SpanRecord) UsageTotals {
	var totals UsageTotals
	for _, span := range spans {
		u := span.Usage
		if u.TotalTokens != nil {
			n := int64(0)
			if totals.TotalTokens != nil {
				n = *totals.TotalTokens
			}
			v := n + *u.TotalTokens
			totals.TotalTokens = &v
		}
		if u.Cost != nil {
			n := 0.0
			if totals.TotalCost != nil {
				n = *totals.TotalCost
			}
			v := n + *u.Cost
			totals.TotalCost = &v
		}
		if u.CacheReadTokens != nil {
			n := int64(0)
			if totals.CacheReadTokens != nil {
				n = *totals.CacheReadTokens
			}
			v := n + *u.CacheReadTokens
			totals.CacheReadTokens = &v
		}
		if totals.Model == nil && u.Model != nil {
			m := *u.Model
			totals.Model = &m
		}
	}
	if totals.TotalCost != nil {
		c := Round1e6(*totals.TotalCost)
		totals.TotalCost = &c
	}
	return totals
}

func Round1e6(v float64) float64 {
	return math.Round(v*1e6) / 1e6
}
