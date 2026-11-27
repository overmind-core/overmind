package otel

import (
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/overmind/tracing/tracetypes"
)

func IngestJSON(kind string, body []byte, receivedAtMs int64) (spans []tracetypes.SpanRecord, metrics []tracetypes.MetricPoint, logs []tracetypes.LogEntry, err error) {
	var root map[string]any
	if err = json.Unmarshal(body, &root); err != nil {
		return nil, nil, nil, fmt.Errorf("invalid json: %s", err)
	}
	switch kind {
	case "traces":
		spans, err = tracesFrom(root, receivedAtMs)
	case "metrics":
		metrics, err = metricsFrom(root, receivedAtMs)
	case "logs":
		logs, err = logsFrom(root, receivedAtMs)
	default:
		err = fmt.Errorf("unknown export %s", kind)
	}
	return spans, metrics, logs, err
}

func tracesFrom(root map[string]any, received int64) ([]tracetypes.SpanRecord, error) {
	var out []tracetypes.SpanRecord
	for _, rs := range arr(first(root, "resourceSpans", "resource_spans")) {
		res := asMap(first(asMap(rs), "resource"))
		resAttrs := kvList(first(res, "attributes"))
		service := serviceName(resAttrs)
		for _, ss := range arr(first(asMap(rs), "scopeSpans", "scope_spans")) {
			scope := asMap(first(asMap(ss), "scope"))
			scopeName, _ := first(scope, "name").(string)
			scopeVer, _ := first(scope, "version").(string)
			for _, raw := range arr(first(asMap(ss), "spans")) {
				sp := asMap(raw)
				if sp == nil {
					continue
				}
				attrs := tracetypes.NormalizeAttributes(kvList(first(sp, "attributes")))
				start := nanos(first(sp, "startTimeUnixNano", "start_time_unix_nano"))
				end := nanos(first(sp, "endTimeUnixNano", "end_time_unix_nano"))
				status := asMap(first(sp, "status"))
				code := int32(num(first(status, "code")))
				msg, _ := first(status, "message").(string)
				traceID := idHex(first(sp, "traceId", "trace_id"))
				spanID := idHex(first(sp, "spanId", "span_id"))
				var parent *string
				if p := idHex(first(sp, "parentSpanId", "parent_span_id")); p != "" {
					parent = &p
				}
				var events []any
				for _, ev := range arr(first(sp, "events")) {
					e := asMap(ev)
					events = append(events, map[string]any{
						"name":           str(first(e, "name")),
						"time_unix_nano": nanos(first(e, "timeUnixNano", "time_unix_nano")),
						"attributes":     tracetypes.NormalizeAttributes(kvList(first(e, "attributes"))),
					})
				}
				if events == nil {
					events = []any{}
				}
				var links []any
				for _, lk := range arr(first(sp, "links")) {
					l := asMap(lk)
					links = append(links, map[string]any{
						"trace_id":    idHex(first(l, "traceId", "trace_id")),
						"span_id":     idHex(first(l, "spanId", "span_id")),
						"trace_state": str(first(l, "traceState", "trace_state")),
						"attributes":  kvList(first(l, "attributes")),
					})
				}
				if links == nil {
					links = []any{}
				}
				dur := end - start
				if dur < 0 {
					dur = 0
				}
				out = append(out, tracetypes.SpanRecord{
					SpanID: spanID, TraceID: traceID, ParentSpanID: parent,
					Name: str(first(sp, "name")), Kind: int32(num(first(sp, "kind"))),
					StartTimeNs: start, EndTimeNs: end, DurationNs: dur,
					StatusCode: code, StatusMessage: msg, ServiceName: service,
					ResourceAttrs: resAttrs, ScopeName: scopeName, ScopeVersion: scopeVer,
					Attributes: attrs, Events: events, Links: links,
					Usage: tracetypes.SpanUsage{}.FromNormalized(attrs), ReceivedAtMs: received,
				})
			}
		}
	}
	return out, nil
}

func metricsFrom(root map[string]any, received int64) ([]tracetypes.MetricPoint, error) {
	var out []tracetypes.MetricPoint
	for _, rm := range arr(first(root, "resourceMetrics", "resource_metrics")) {
		res := asMap(first(asMap(rm), "resource"))
		resAttrs := kvList(first(res, "attributes"))
		service := serviceName(resAttrs)
		for _, sm := range arr(first(asMap(rm), "scopeMetrics", "scope_metrics")) {
			scope := asMap(first(asMap(sm), "scope"))
			scopeName, _ := first(scope, "name").(string)
			scopeVer, _ := first(scope, "version").(string)
			for _, raw := range arr(first(asMap(sm), "metrics")) {
				m := asMap(raw)
				base := tracetypes.MetricPoint{
					MetricName: str(first(m, "name")), Description: str(first(m, "description")),
					Unit: str(first(m, "unit")), ServiceName: service, ResourceAttrs: resAttrs,
					ScopeName: scopeName, ScopeVersion: scopeVer, ReceivedAtMs: received,
				}
				out = append(out, metricPoints(m, base)...)
			}
		}
	}
	return out, nil
}

func metricPoints(m map[string]any, base tracetypes.MetricPoint) []tracetypes.MetricPoint {
	if g := asMap(first(m, "gauge")); g != nil {
		return numberPoints(g, base, "gauge", "", nil)
	}
	if s := asMap(first(m, "sum")); s != nil {
		temp := temporality(first(s, "aggregationTemporality", "aggregation_temporality"))
		mono := boolPtr(first(s, "isMonotonic", "is_monotonic"))
		return numberPoints(s, base, "sum", temp, mono)
	}
	if h := asMap(first(m, "histogram")); h != nil {
		temp := temporality(first(h, "aggregationTemporality", "aggregation_temporality"))
		var out []tracetypes.MetricPoint
		for _, dp := range arr(first(h, "dataPoints", "data_points")) {
			p := pointBase(asMap(dp), base, "histogram", temp, nil)
			d := asMap(dp)
			if c, ok := tracetypes.AsI64(first(d, "count")); ok {
				p.Count = &c
			}
			if s, ok := tracetypes.AsF64(first(d, "sum")); ok {
				p.Sum = &s
			}
			if n, ok := tracetypes.AsF64(first(d, "min")); ok {
				p.Min = &n
			}
			if n, ok := tracetypes.AsF64(first(d, "max")); ok {
				p.Max = &n
			}
			p.Buckets = histogramBuckets(d)
			out = append(out, p)
		}
		return out
	}
	return nil
}

func numberPoints(wrapper map[string]any, base tracetypes.MetricPoint, kind, temp string, mono *bool) []tracetypes.MetricPoint {
	var out []tracetypes.MetricPoint
	for _, dp := range arr(first(wrapper, "dataPoints", "data_points")) {
		d := asMap(dp)
		p := pointBase(d, base, kind, temp, mono)
		if n, ok := tracetypes.AsI64(first(d, "asInt", "as_int")); ok {
			p.IntValue = &n
		} else if n, ok := tracetypes.AsF64(first(d, "asDouble", "as_double")); ok {
			p.DoubleValue = &n
		}
		out = append(out, p)
	}
	return out
}

func pointBase(d map[string]any, base tracetypes.MetricPoint, kind, temp string, mono *bool) tracetypes.MetricPoint {
	p := base
	p.MetricType = kind
	if temp != "" {
		p.Temporality = &temp
	}
	p.IsMonotonic = mono
	attrs := tracetypes.NormalizeAttributes(kvList(first(d, "attributes")))
	p.Attributes = attrs
	if start := nanos(first(d, "startTimeUnixNano", "start_time_unix_nano")); start > 0 {
		p.StartTimeNs = &start
	}
	p.TimeNs = nanos(first(d, "timeUnixNano", "time_unix_nano"))
	traceID, spanID := metricContext(d, attrs)
	p.TraceID, p.SpanID = traceID, spanID
	return p
}

func metricContext(d map[string]any, attrs map[string]any) (*string, *string) {
	var traceID, spanID string
	for _, ex := range arr(first(d, "exemplars")) {
		e := asMap(ex)
		if traceID == "" {
			traceID = idHex(first(e, "traceId", "trace_id"))
		}
		if spanID == "" {
			spanID = idHex(first(e, "spanId", "span_id"))
		}
	}
	if traceID == "" {
		traceID = strAttr(attrs, "trace_id", "trace.id")
	}
	if spanID == "" {
		spanID = strAttr(attrs, "span_id", "span.id")
	}
	return nonemptyPtr(traceID), nonemptyPtr(spanID)
}

func histogramBuckets(d map[string]any) any {
	bounds := arr(first(d, "explicitBounds", "explicit_bounds"))
	counts := arr(first(d, "bucketCounts", "bucket_counts"))
	if len(bounds) == 0 && len(counts) == 0 {
		return nil
	}
	return map[string]any{"explicitBounds": bounds, "bucketCounts": counts}
}

func logsFrom(root map[string]any, received int64) ([]tracetypes.LogEntry, error) {
	var out []tracetypes.LogEntry
	for _, rl := range arr(first(root, "resourceLogs", "resource_logs")) {
		res := asMap(first(asMap(rl), "resource"))
		resAttrs := kvList(first(res, "attributes"))
		service := serviceName(resAttrs)
		for _, sl := range arr(first(asMap(rl), "scopeLogs", "scope_logs")) {
			scope := asMap(first(asMap(sl), "scope"))
			scopeName, _ := first(scope, "name").(string)
			scopeVer, _ := first(scope, "version").(string)
			for _, raw := range arr(first(asMap(sl), "logRecords", "log_records")) {
				l := asMap(raw)
				observed := nanos(first(l, "observedTimeUnixNano", "observed_time_unix_nano"))
				tm := nanos(first(l, "timeUnixNano", "time_unix_nano"))
				if tm == 0 {
					tm = observed
				}
				sev := int32(num(first(l, "severityNumber", "severity_number")))
				text := str(first(l, "severityText", "severity_text"))
				if text == "" {
					text = defaultSeverity(sev)
				}
				attrs := tracetypes.NormalizeAttributes(kvList(first(l, "attributes")))
				out = append(out, tracetypes.LogEntry{
					TimeNs: tm, ObservedTimeNs: observed,
					TraceID:        nonemptyPtr(idHex(first(l, "traceId", "trace_id"))),
					SpanID:         nonemptyPtr(idHex(first(l, "spanId", "span_id"))),
					SeverityNumber: sev, SeverityText: text, Body: anyValue(first(l, "body")),
					ServiceName: service, ResourceAttrs: resAttrs,
					ScopeName: scopeName, ScopeVersion: scopeVer, Attributes: attrs, ReceivedAtMs: received,
				})
			}
		}
	}
	return out, nil
}

func defaultSeverity(n int32) string {
	switch {
	case n >= 21:
		return "FATAL"
	case n >= 17:
		return "ERROR"
	case n >= 13:
		return "WARN"
	case n >= 9:
		return "INFO"
	case n >= 5:
		return "DEBUG"
	case n >= 1:
		return "TRACE"
	default:
		return ""
	}
}

func kvList(v any) map[string]any {
	out := map[string]any{}
	for _, item := range arr(v) {
		kv := asMap(item)
		key := str(first(kv, "key"))
		if key == "" {
			continue
		}
		out[key] = anyValue(first(kv, "value"))
	}
	return out
}

func anyValue(v any) any {
	m := asMap(v)
	if m == nil {
		return v
	}
	if s, ok := m["stringValue"].(string); ok {
		return s
	}
	if s, ok := m["string_value"].(string); ok {
		return s
	}
	if n, ok := m["intValue"]; ok && n != nil {
		if i, ok := tracetypes.AsI64(n); ok {
			return i
		}
	}
	if n, ok := m["int_value"]; ok && n != nil {
		if i, ok := tracetypes.AsI64(n); ok {
			return i
		}
	}
	if n, ok := m["doubleValue"]; ok && n != nil {
		if f, ok := tracetypes.AsF64(n); ok {
			return f
		}
	}
	if n, ok := m["double_value"]; ok && n != nil {
		if f, ok := tracetypes.AsF64(n); ok {
			return f
		}
	}
	if b, ok := m["boolValue"].(bool); ok {
		return b
	}
	if b, ok := m["bool_value"].(bool); ok {
		return b
	}
	if arrv := asMap(first(m, "arrayValue", "array_value")); arrv != nil {
		var items []any
		for _, el := range arr(first(arrv, "values")) {
			items = append(items, anyValue(el))
		}
		return items
	}
	if kv := asMap(first(m, "kvlistValue", "kvlist_value")); kv != nil {
		return kvList(first(kv, "values"))
	}
	return nil
}

func serviceName(attrs map[string]any) string {
	if s, ok := attrs["service.name"].(string); ok {
		return s
	}
	return ""
}

func strAttr(attrs map[string]any, keys ...string) string {
	for _, k := range keys {
		if s, ok := tracetypes.NonEmptyString(attrs[k]); ok {
			return s
		}
	}
	return ""
}

func idHex(v any) string {
	s := strings.TrimSpace(str(v))
	if s == "" {
		return ""
	}
	if isHex(s) && len(s)%2 == 0 {
		return strings.ToLower(s)
	}
	if b, err := hex.DecodeString(s); err == nil && len(b) > 0 {
		return hex.EncodeToString(b)
	}
	raw, err := decodeB64(s)
	if err == nil && len(raw) > 0 {
		return hex.EncodeToString(raw)
	}
	return strings.ToLower(s)
}

func isHex(s string) bool {
	for _, c := range s {
		if !((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F')) {
			return false
		}
	}
	return true
}

func decodeB64(s string) ([]byte, error) {
	return base64.StdEncoding.DecodeString(s)
}

func nanos(v any) int64 {
	switch t := v.(type) {
	case string:
		n, _ := strconv.ParseInt(strings.TrimSpace(t), 10, 64)
		return n
	default:
		n, _ := tracetypes.AsI64(v)
		return n
	}
}

func num(v any) float64 {
	f, _ := tracetypes.AsF64(v)
	return f
}

func str(v any) string {
	switch t := v.(type) {
	case string:
		return t
	case nil:
		return ""
	default:
		return fmt.Sprint(t)
	}
}

func temporality(v any) string {
	switch int(num(v)) {
	case 1:
		return "delta"
	case 2:
		return "cumulative"
	default:
		if s, ok := v.(string); ok {
			return strings.ToLower(s)
		}
		return ""
	}
}

func boolPtr(v any) *bool {
	b, ok := v.(bool)
	if !ok {
		return nil
	}
	return &b
}

func nonemptyPtr(s string) *string {
	if strings.TrimSpace(s) == "" || strings.Trim(s, "0") == "" {
		return nil
	}
	return &s
}

func first(m map[string]any, keys ...string) any {
	if m == nil {
		return nil
	}
	for _, k := range keys {
		if v, ok := m[k]; ok {
			return v
		}
	}
	return nil
}

func asMap(v any) map[string]any {
	m, _ := v.(map[string]any)
	return m
}

func arr(v any) []any {
	a, _ := v.([]any)
	return a
}

func NowMS() int64 { return time.Now().UnixMilli() }
