package server

import (
	"sort"

	"github.com/overmind/tracing/tracetypes"
)

func (a *App) telemetry(body map[string]any) doc {
	spans := a.Store.SnapshotSpans()
	services, models := strs(body, "serviceNames"), strs(body, "models")
	start, end := i64opt(body, "startTimeNs"), i64opt(body, "endTimeNs")
	var kept []tracetypes.SpanRecord
	for _, sp := range spans {
		if len(services) > 0 && !contains(services, sp.ServiceName) {
			continue
		}
		if len(models) > 0 && !contains(models, modelOfSpan(sp)) {
			continue
		}
		if start != nil && sp.StartTimeNs < *start {
			continue
		}
		if end != nil && sp.StartTimeNs > *end {
			continue
		}
		kept = append(kept, sp)
	}
	bucket := int64(num(body["bucketSeconds"]))
	if bucket <= 0 {
		bucket = 60
	}
	out := doc{}
	traces := map[string]struct{}{}
	var errSpans int64
	var durs []float64
	var inTok, outTok, totalTok int64
	var cost float64
	haveCost := false
	bySvc := map[string][]tracetypes.SpanRecord{}
	byModel := map[string][]tracetypes.SpanRecord{}
	buckets := map[int64][]tracetypes.SpanRecord{}
	for _, sp := range kept {
		traces[sp.TraceID] = struct{}{}
		if sp.StatusCode == 2 {
			errSpans++
		}
		durs = append(durs, float64(sp.DurationNs)/1e6)
		if n, ok := attrI64(sp, tracetypes.GenAIUsageInputTokens); ok {
			inTok += n
		}
		if n, ok := attrI64(sp, tracetypes.GenAIUsageOutputTokens); ok {
			outTok += n
		}
		if sp.Usage.TotalTokens != nil {
			totalTok += *sp.Usage.TotalTokens
		}
		if sp.Usage.Cost != nil {
			cost += *sp.Usage.Cost
			haveCost = true
		}
		bySvc[sp.ServiceName] = append(bySvc[sp.ServiceName], sp)
		if m := modelOfSpan(sp); m != "" {
			byModel[m] = append(byModel[m], sp)
		}
		b := (sp.StartTimeNs / 1e9 / bucket) * bucket * 1e9
		buckets[b] = append(buckets[b], sp)
	}
	out.put("totalTraces", s64(int64(len(traces))))
	out.put("totalSpans", s64(int64(len(kept))))
	out.put("errorSpans", s64(errSpans))
	if len(kept) > 0 {
		out.put("errorRate", float64(errSpans)/float64(len(kept)))
	}
	if len(durs) > 0 {
		sort.Float64s(durs)
		out.put("p50DurationMs", pct(durs, 0.50))
		out.put("p95DurationMs", pct(durs, 0.95))
		out.put("p99DurationMs", pct(durs, 0.99))
		out.put("avgDurationMs", avg(durs))
	}
	out.put("totalInputTokens", s64(inTok))
	out.put("totalOutputTokens", s64(outTok))
	out.put("totalTokens", s64(totalTok))
	if haveCost {
		out.put("totalCostUsd", cost)
	}
	out.put("bucketSeconds", s64(bucket))
	var keys []int64
	for k := range buckets {
		keys = append(keys, k)
	}
	sort.Slice(keys, func(i, j int) bool { return keys[i] < keys[j] })
	var series []any
	for _, k := range keys {
		series = append(series, bucketJSON(k, buckets[k]))
	}
	out.put("buckets", series)
	var svcNames []string
	for name := range bySvc {
		svcNames = append(svcNames, name)
	}
	sort.Strings(svcNames)
	var svcRows []any
	for _, name := range svcNames {
		svcRows = append(svcRows, serviceSummary(name, bySvc[name]))
	}
	out.put("byService", svcRows)
	var modelNames []string
	for name := range byModel {
		modelNames = append(modelNames, name)
	}
	sort.Strings(modelNames)
	var modelRows []any
	for _, name := range modelNames {
		modelRows = append(modelRows, modelSummary(name, byModel[name]))
	}
	out.put("byModel", modelRows)
	return out
}

func (a *App) queryMetrics(body map[string]any) doc {
	points := a.Store.SnapshotMetrics()
	services := strs(body, "serviceNames")
	start, end := i64opt(body, "startTimeNs"), i64opt(body, "endTimeNs")
	name := str(body, "metricName")
	agg := str(body, "aggregation")
	if agg == "" {
		agg = "avg"
	}
	group := str(body, "groupBy")
	bucket := int64(num(body["bucketSeconds"]))
	if bucket <= 0 {
		bucket = 60
	}
	type key struct{ name, kind, unit, desc, svc string }
	catalog := map[string]*cat{}
	var selected []tracetypes.MetricPoint
	for _, p := range points {
		if len(services) > 0 && !contains(services, p.ServiceName) {
			continue
		}
		if start != nil && p.TimeNs < *start {
			continue
		}
		if end != nil && p.TimeNs > *end {
			continue
		}
		c := catalog[p.MetricName]
		if c == nil {
			c = &cat{name: p.MetricName, kind: p.MetricType, unit: p.Unit, desc: p.Description, services: map[string]struct{}{}}
			catalog[p.MetricName] = c
		}
		c.count++
		c.services[p.ServiceName] = struct{}{}
		if v, ok := pointValue(p); ok {
			c.values = append(c.values, v)
			c.latest = v
			c.latestNs = p.TimeNs
			c.have = true
		}
		if name != "" && p.MetricName == name {
			selected = append(selected, p)
		}
	}
	var names []string
	for n := range catalog {
		names = append(names, n)
	}
	sort.Strings(names)
	var catRows []any
	for _, n := range names {
		catRows = append(catRows, catalog[n].json())
	}
	out := doc{}
	out.put("catalog", catRows)
	out.put("bucketSeconds", s64(bucket))
	if name == "" || catalog[name] == nil {
		return out
	}
	out.put("selectedMetric", catalog[name].json())
	out.put("summary", summaryJSON(catalog[name].values))
	groups := map[string][]tracetypes.MetricPoint{}
	for _, p := range selected {
		label := p.MetricName
		if group == "service" || group == "service_name" {
			label = p.ServiceName
		}
		groups[label] = append(groups[label], p)
	}
	var labels []string
	for l := range groups {
		labels = append(labels, l)
	}
	sort.Strings(labels)
	var series []any
	for _, label := range labels {
		series = append(series, seriesJSON(label, groups[label], bucket, agg))
	}
	out.put("series", series)
	return out
}

type cat struct {
	name, kind, unit, desc string
	count                  int64
	services               map[string]struct{}
	values                 []float64
	latest                 float64
	latestNs               int64
	have                   bool
}

func (c *cat) json() doc {
	if c.services == nil {
		c.services = map[string]struct{}{}
	}
	d := doc{}
	d.put("name", c.name)
	d.put("kind", c.kind)
	d.put("unit", c.unit)
	d.put("description", c.desc)
	var svcs []string
	for s := range c.services {
		if s != "" {
			svcs = append(svcs, s)
		}
	}
	sort.Strings(svcs)
	d.put("services", strList(svcs))
	d.put("pointCount", s64(c.count))
	if c.have {
		d.put("latestValue", c.latest)
		d.put("latestTimeNs", s64(c.latestNs))
	}
	return d
}

func summaryJSON(values []float64) doc {
	d := doc{}
	d.put("totalPoints", s64(int64(len(values))))
	if len(values) == 0 {
		return d
	}
	sorted := append([]float64(nil), values...)
	sort.Float64s(sorted)
	sum := 0.0
	for _, v := range values {
		sum += v
	}
	d.put("latest", values[len(values)-1])
	d.put("avg", sum/float64(len(values)))
	d.put("min", sorted[0])
	d.put("max", sorted[len(sorted)-1])
	d.put("p50", pct(sorted, 0.50))
	d.put("p95", pct(sorted, 0.95))
	d.put("p99", pct(sorted, 0.99))
	return d
}

func seriesJSON(label string, points []tracetypes.MetricPoint, bucket int64, agg string) doc {
	groups := map[int64][]float64{}
	for _, p := range points {
		v, ok := pointValue(p)
		if !ok {
			continue
		}
		b := (p.TimeNs / 1e9 / bucket) * bucket * 1e9
		groups[b] = append(groups[b], v)
	}
	var keys []int64
	for k := range groups {
		keys = append(keys, k)
	}
	sort.Slice(keys, func(i, j int) bool { return keys[i] < keys[j] })
	var pts []any
	for _, k := range keys {
		item := doc{}
		item.put("bucketStartNs", s64(k))
		item.put("value", reduce(groups[k], agg))
		item.put("count", s64(int64(len(groups[k]))))
		pts = append(pts, item)
	}
	d := doc{}
	d.put("label", label)
	d.put("points", pts)
	return d
}

func bucketJSON(start int64, spans []tracetypes.SpanRecord) doc {
	traces := map[string]struct{}{}
	var errs int64
	var durs []float64
	var inTok, outTok int64
	var cost float64
	have := false
	for _, sp := range spans {
		traces[sp.TraceID] = struct{}{}
		if sp.StatusCode == 2 {
			errs++
		}
		durs = append(durs, float64(sp.DurationNs)/1e6)
		if n, ok := attrI64(sp, tracetypes.GenAIUsageInputTokens); ok {
			inTok += n
		}
		if n, ok := attrI64(sp, tracetypes.GenAIUsageOutputTokens); ok {
			outTok += n
		}
		if sp.Usage.Cost != nil {
			cost += *sp.Usage.Cost
			have = true
		}
	}
	sort.Float64s(durs)
	d := doc{}
	d.put("bucketStartNs", s64(start))
	d.put("spanCount", s64(int64(len(spans))))
	d.put("traceCount", s64(int64(len(traces))))
	d.put("errorCount", s64(errs))
	if len(durs) > 0 {
		d.put("p50DurationMs", pct(durs, 0.50))
		d.put("p95DurationMs", pct(durs, 0.95))
		d.put("p99DurationMs", pct(durs, 0.99))
	}
	d.put("inputTokens", s64(inTok))
	d.put("outputTokens", s64(outTok))
	if have {
		d.put("costUsd", cost)
	}
	return d
}

func serviceSummary(name string, spans []tracetypes.SpanRecord) doc {
	traces := map[string]struct{}{}
	var errs int64
	var durs []float64
	var tokens int64
	var cost float64
	have := false
	for _, sp := range spans {
		traces[sp.TraceID] = struct{}{}
		if sp.StatusCode == 2 {
			errs++
		}
		durs = append(durs, float64(sp.DurationNs)/1e6)
		if sp.Usage.TotalTokens != nil {
			tokens += *sp.Usage.TotalTokens
		}
		if sp.Usage.Cost != nil {
			cost += *sp.Usage.Cost
			have = true
		}
	}
	sort.Float64s(durs)
	d := doc{}
	d.put("serviceName", name)
	d.put("traceCount", s64(int64(len(traces))))
	d.put("spanCount", s64(int64(len(spans))))
	d.put("errorCount", s64(errs))
	if len(spans) > 0 {
		d.put("errorRate", float64(errs)/float64(len(spans)))
	}
	if len(durs) > 0 {
		d.put("p50DurationMs", pct(durs, 0.50))
		d.put("p95DurationMs", pct(durs, 0.95))
	}
	d.put("totalTokens", s64(tokens))
	if have {
		d.put("costUsd", cost)
	}
	return d
}

func modelSummary(name string, spans []tracetypes.SpanRecord) doc {
	var errs int64
	var durs []float64
	var inTok, outTok int64
	var cost float64
	have := false
	for _, sp := range spans {
		if sp.StatusCode == 2 {
			errs++
		}
		durs = append(durs, float64(sp.DurationNs)/1e6)
		if n, ok := attrI64(sp, tracetypes.GenAIUsageInputTokens); ok {
			inTok += n
		}
		if n, ok := attrI64(sp, tracetypes.GenAIUsageOutputTokens); ok {
			outTok += n
		}
		if sp.Usage.Cost != nil {
			cost += *sp.Usage.Cost
			have = true
		}
	}
	sort.Float64s(durs)
	d := doc{}
	d.put("model", name)
	d.put("callCount", s64(int64(len(spans))))
	d.put("errorCount", s64(errs))
	if len(durs) > 0 {
		d.put("p50DurationMs", pct(durs, 0.50))
		d.put("p95DurationMs", pct(durs, 0.95))
	}
	d.put("inputTokens", s64(inTok))
	d.put("outputTokens", s64(outTok))
	if have {
		d.put("costUsd", cost)
	}
	return d
}

func pointValue(p tracetypes.MetricPoint) (float64, bool) {
	if p.DoubleValue != nil {
		return *p.DoubleValue, true
	}
	if p.IntValue != nil {
		return float64(*p.IntValue), true
	}
	if p.Sum != nil {
		return *p.Sum, true
	}
	return 0, false
}

func reduce(vs []float64, agg string) float64 {
	if len(vs) == 0 {
		return 0
	}
	switch agg {
	case "sum":
		s := 0.0
		for _, v := range vs {
			s += v
		}
		return s
	case "min":
		m := vs[0]
		for _, v := range vs[1:] {
			if v < m {
				m = v
			}
		}
		return m
	case "max":
		m := vs[0]
		for _, v := range vs[1:] {
			if v > m {
				m = v
			}
		}
		return m
	case "count":
		return float64(len(vs))
	default:
		return avg(vs)
	}
}

func pct(sorted []float64, p float64) float64 {
	if len(sorted) == 0 {
		return 0
	}
	idx := int(p * float64(len(sorted)-1))
	if idx < 0 {
		idx = 0
	}
	if idx >= len(sorted) {
		idx = len(sorted) - 1
	}
	return sorted[idx]
}

func avg(vs []float64) float64 {
	if len(vs) == 0 {
		return 0
	}
	s := 0.0
	for _, v := range vs {
		s += v
	}
	return s / float64(len(vs))
}

func attrI64(sp tracetypes.SpanRecord, key string) (int64, bool) {
	if sp.Attributes == nil {
		return 0, false
	}
	return tracetypes.AsI64(sp.Attributes[key])
}

func modelOfSpan(sp tracetypes.SpanRecord) string {
	if sp.Usage.Model != nil {
		return *sp.Usage.Model
	}
	return ""
}

func contains(list []string, v string) bool {
	for _, s := range list {
		if s == v {
			return true
		}
	}
	return false
}
