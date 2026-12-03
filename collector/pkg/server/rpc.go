package server

import (
	"net/http"
	"time"

	"github.com/overmind/tracing/graph"
	"github.com/overmind/tracing/otel"
	"github.com/overmind/tracing/signals"
	"github.com/overmind/tracing/tracetypes"
)

func (a *App) traceRPC(w http.ResponseWriter, r *http.Request, method string) {
	body, err := decode(r)
	if err != nil {
		writeErr(w, 400, "invalid_argument", err.Error())
		return
	}
	switch method {
	case "ListTraces":
		off, lim, err := page(body)
		if err != nil {
			he := err.(*httpError)
			writeErr(w, he.status, he.code, he.msg)
			return
		}
		q := otel.TraceQuery{
			PageSize: lim, Offset: off, AllSpans: boolish(body["allSpans"]),
			TraceID: str(body, "traceId"), SpanID: str(body, "spanId"),
			NameContains: str(body, "nameContains"), Model: str(body, "model"),
			ServiceNames: strs(body, "serviceNames"),
			StatusCode:   i32opt(body, "statusCode"), HasError: boolp(body, "hasError"), HasModel: boolp(body, "hasModel"),
			StartGte: i64opt(body, "startTimeNsGte"), StartLte: i64opt(body, "startTimeNsLte"),
			DurGte: i64opt(body, "durationNsGte"), DurLte: i64opt(body, "durationNsLte"),
			TokensGte: i64opt(body, "totalTokensGte"), TokensLte: i64opt(body, "totalTokensLte"),
			CostGte: f64opt(body, "totalCostGte"), CostLte: f64opt(body, "totalCostLte"),
			OrderBy: orderField(body["orderBy"]), Ascending: boolish(body["ascending"]),
		}
		pg := a.Store.ListSpans(q)
		var rows []any
		for i, sp := range pg.Rows {
			row := doc{}
			row.put("span", spanJSON(sp))
			row.put("usage", usageJSON(pg.Usage[i]))
			rows = append(rows, row)
		}
		out := doc{}
		out.put("rows", rows)
		out.put("nextPageToken", nextToken(off, len(pg.Rows), pg.TotalCount))
		out.put("totalCount", s64(pg.TotalCount))
		writeJSON(w, 200, out)
	case "GetTrace":
		id := str(body, "traceId")
		root, spans, usage, ok := a.Store.Trace(id)
		if !ok {
			writeErr(w, 404, "not_found", "trace not found")
			return
		}
		var list []any
		for _, sp := range spans {
			list = append(list, spanJSON(sp))
		}
		out := doc{}
		out.put("traceId", id)
		out.put("root", spanJSON(root))
		out.put("spanCount", int32(len(spans)))
		out.put("usage", usageJSON(usage))
		out.put("spans", list)
		writeJSON(w, 200, out)
	case "ListServices":
		out := doc{}
		out.put("serviceNames", strList(a.Store.Services()))
		writeJSON(w, 200, out)
	case "ListModels":
		out := doc{}
		out.put("models", strList(a.Store.Models()))
		writeJSON(w, 200, out)
	case "ListMetrics":
		off, lim, err := page(body)
		if err != nil {
			he := err.(*httpError)
			writeErr(w, he.status, he.code, he.msg)
			return
		}
		pts, total := a.Store.ListMetrics(otel.MetricQuery{
			Offset: off, Limit: lim, NameContains: str(body, "nameContains"), MetricType: str(body, "metricType"),
			Services: strs(body, "serviceNames"), TraceID: str(body, "traceId"), SpanID: str(body, "spanId"),
			StartGte: i64opt(body, "startTimeNsGte"), StartLte: i64opt(body, "startTimeNsLte"),
		})
		var list []any
		for _, p := range pts {
			list = append(list, metricJSON(p))
		}
		out := doc{}
		out.put("points", list)
		out.put("nextPageToken", nextToken(off, len(pts), total))
		out.put("totalCount", s64(total))
		writeJSON(w, 200, out)
	case "ListEvents":
		off, lim, err := page(body)
		if err != nil {
			he := err.(*httpError)
			writeErr(w, he.status, he.code, he.msg)
			return
		}
		rows, total := a.Store.ListEvents(str(body, "traceId"), str(body, "spanId"), str(body, "nameContains"), off, lim)
		var list []any
		for _, ev := range rows {
			d := doc{}
			d.put("traceId", ev.TraceID)
			d.put("spanId", ev.SpanID)
			d.put("spanName", ev.SpanName)
			d.put("serviceName", ev.Service)
			d.put("name", ev.Name)
			d.put("timeNs", s64(ev.TimeNs))
			if len(ev.Attributes) > 0 {
				d.put("attributes", ev.Attributes)
			}
			list = append(list, d)
		}
		out := doc{}
		out.put("events", list)
		out.put("nextPageToken", nextToken(off, len(rows), total))
		out.put("totalCount", s64(total))
		writeJSON(w, 200, out)
	case "ListLogs":
		off, lim, err := page(body)
		if err != nil {
			he := err.(*httpError)
			writeErr(w, he.status, he.code, he.msg)
			return
		}
		logs, total := a.Store.ListLogs(otel.LogQuery{
			Offset: off, Limit: lim, Service: str(body, "serviceName"), Severity: str(body, "severityText"),
			Body: str(body, "bodyContains"), TraceID: str(body, "traceId"), SpanID: str(body, "spanId"),
			StartGte: i64opt(body, "timeNsGte"), StartLte: i64opt(body, "timeNsLte"),
		})
		var list []any
		for _, l := range logs {
			list = append(list, logJSON(l))
		}
		out := doc{}
		out.put("logs", list)
		out.put("nextPageToken", nextToken(off, len(logs), total))
		out.put("totalCount", s64(total))
		writeJSON(w, 200, out)
	case "GetTelemetryMetrics":
		writeJSON(w, 200, a.telemetry(body))
	case "QueryMetrics":
		writeJSON(w, 200, a.queryMetrics(body))
	default:
		writeErr(w, 404, "unimplemented", "unknown method "+method)
	}
}

func (a *App) signalRPC(w http.ResponseWriter, r *http.Request, method string) {
	body, err := decode(r)
	if err != nil {
		writeErr(w, 400, "invalid_argument", err.Error())
		return
	}
	switch method {
	case "ListSignalEvents":
		off, lim, err := page(body)
		if err != nil {
			he := err.(*httpError)
			writeErr(w, he.status, he.code, he.msg)
			return
		}
		sev := str(body, "severity")
		if sev != "" {
			if _, ok := signals.ParseSeverity(sev); !ok {
				writeErr(w, 400, "invalid_argument", "invalid severity: "+sev)
				return
			}
		}
		unseen, _ := boolopt(body, "unseenOnly")
		page, err := a.Signals.ListEvents(&signals.ListFilter{
			ServiceName: str(body, "serviceName"), SignalType: str(body, "signalType"), Severity: sev,
			TraceID: str(body, "traceId"), UnseenOnly: unseen, SinceMs: i64opt(body, "sinceMs"),
		}, off, lim)
		if err != nil {
			writeErr(w, 500, "internal", err.Error())
			return
		}
		var events []any
		for _, ev := range page.Events {
			events = append(events, eventJSON(ev))
		}
		out := doc{}
		out.put("events", events)
		out.put("nextPageToken", nextToken(off, len(page.Events), page.TotalCount))
		out.put("totalCount", s64(page.TotalCount))
		out.put("unseenCount", s64(page.UnseenCount))
		writeJSON(w, 200, out)
	case "GetSignalInsights":
		days := int64(num(body["days"]))
		svc := str(body, "serviceName")
		var sp *string
		if svc != "" {
			sp = &svc
		}
		sum, err := a.Signals.Insights(days, sp)
		if err != nil {
			writeErr(w, 500, "internal", err.Error())
			return
		}
		var items []any
		for _, ins := range sum.Insights {
			items = append(items, insightJSON(ins))
		}
		var daily []any
		for _, d := range sum.DailyCounts {
			item := doc{}
			item.put("date", d.Date)
			item.put("count", s64(d.Count))
			daily = append(daily, item)
		}
		out := doc{}
		out.put("insights", items)
		out.put("totalEvents", s64(sum.TotalEvents))
		out.put("totalUnseen", s64(sum.TotalUnseen))
		out.put("dailyCounts", daily)
		writeJSON(w, 200, out)
	case "ListSignalCatalog":
		svc := str(body, "serviceName")
		subs, _ := a.Signals.ListSubscriptions(nil)
		var items []any
		for _, item := range signals.Catalog() {
			enabled, cfg := signals.EffectiveConfig(item, svc, subs)
			items = append(items, catalogJSON(item, enabled, cfg))
		}
		customs, _ := a.Signals.ListCustom()
		for _, c := range customs {
			item := c.ToCatalogItem()
			enabled, cfg := signals.EffectiveConfig(item, svc, subs)
			items = append(items, catalogJSON(item, enabled, cfg))
		}
		var subJSON []any
		for _, s := range subs {
			if svc != "" && s.ServiceName != svc && s.ServiceName != "" {
				continue
			}
			subJSON = append(subJSON, subJSONItem(s))
		}
		out := doc{}
		out.put("items", items)
		out.put("subscriptions", subJSON)
		writeJSON(w, 200, out)
	case "SetSignalSubscription":
		typ := str(body, "signalType")
		if typ == "" || !a.Signals.HasSignalType(typ) {
			writeErr(w, 400, "invalid_argument", "unknown signal_type: "+typ)
			return
		}
		enabled, _ := boolopt(body, "enabled")
		cfg := asObj(body["config"])
		if cfg == nil {
			cfg = map[string]any{}
		}
		saved, err := a.Signals.UpsertSubscription(&signals.Subscription{
			ServiceName: str(body, "serviceName"), SignalType: typ, Enabled: enabled, Config: cfg, UpdatedAtMs: time.Now().UnixMilli(),
		})
		if err != nil {
			writeErr(w, 500, "internal", err.Error())
			return
		}
		out := doc{}
		out.put("subscription", subJSONItem(saved))
		writeJSON(w, 200, out)
	case "MarkSignalsSeen":
		var ids []string
		for _, id := range asArr(body["ids"]) {
			if s, ok := id.(string); ok {
				ids = append(ids, s)
			}
		}
		markAll, _ := boolopt(body, "markAll")
		svc, sig := str(body, "serviceName"), str(body, "signalType")
		var sp, tp *string
		if svc != "" {
			sp = &svc
		}
		if sig != "" {
			tp = &sig
		}
		n, err := a.Signals.MarkSeen(ids, markAll, sp, tp, time.Now().UnixMilli())
		if err != nil {
			writeErr(w, 500, "internal", err.Error())
			return
		}
		out := doc{}
		out.put("updatedCount", s64(n))
		writeJSON(w, 200, out)
	case "RunSignals":
		n, err := a.Runner.RunOnce()
		if err != nil {
			writeErr(w, 500, "internal", err.Error())
			return
		}
		out := doc{}
		out.put("createdCount", s64(int64(n)))
		writeJSON(w, 200, out)
	case "CreateCustomSignal":
		def, err := signalDef(body, true)
		if err != nil {
			writeSignalErr(w, err)
			return
		}
		saved, err := a.Signals.CreateCustom(&def)
		if err != nil {
			writeSignalErr(w, err)
			return
		}
		out := doc{}
		out.put("item", catalogJSON(saved.ToCatalogItem(), saved.Enabled, map[string]any{}))
		writeJSON(w, 200, out)
	case "UpdateCustomSignal":
		def, err := signalDef(body, false)
		if err != nil {
			writeSignalErr(w, err)
			return
		}
		saved, _, err := a.Signals.UpdateCustom(&def)
		if err != nil {
			writeSignalErr(w, err)
			return
		}
		out := doc{}
		out.put("item", catalogJSON(saved.ToCatalogItem(), saved.Enabled, map[string]any{}))
		writeJSON(w, 200, out)
	case "DeleteCustomSignal":
		ok, err := a.Signals.DeleteCustom(str(body, "signalType"))
		if err != nil {
			writeErr(w, 500, "internal", err.Error())
			return
		}
		out := doc{}
		out.put("deleted", ok)
		writeJSON(w, 200, out)
	case "TestCustomSignal":
		def, err := signalDef(body, true)
		if err != nil {
			writeSignalErr(w, err)
			return
		}
		if def.SignalType == "" {
			def.SignalType = "preview"
		}
		res, err := a.Runner.TestCustom(&def, uint32(num(body["windowDays"])))
		if err != nil {
			writeSignalErr(w, err)
			return
		}
		var samples []any
		for _, s := range res.Samples {
			item := doc{}
			item.put("traceId", s.TraceID)
			item.put("serviceName", s.ServiceName)
			item.put("summary", s.Summary)
			item.put("why", s.Why)
			item.put("evidenceCount", int32(s.EvidenceCount))
			item.put("occurredAtNs", s64(s.OccurredAtNs))
			samples = append(samples, item)
		}
		out := doc{}
		out.put("matchedGroups", int32(res.MatchedGroups))
		out.put("scannedGroups", int32(res.ScannedGroups))
		out.put("samples", samples)
		writeJSON(w, 200, out)
	default:
		writeErr(w, 404, "unimplemented", "unknown method "+method)
	}
}

func (a *App) graphRPC(w http.ResponseWriter, r *http.Request, method string) {
	body, err := decode(r)
	if err != nil {
		writeErr(w, 400, "invalid_argument", err.Error())
		return
	}
	switch method {
	case "GetGraph":
		svc := str(body, "serviceName")
		var sp *string
		if svc != "" {
			sp = &svc
		}
		limit := int(num(body["limitPaths"]))
		if limit <= 0 {
			limit = 200
		}
		if limit > 1000 {
			limit = 1000
		}
		g, err := a.Graph.GetGraph(sp, limit)
		if err != nil {
			writeErr(w, 500, "internal", err.Error())
			return
		}
		writeJSON(w, 200, graphJSON(g))
	case "ListPaths":
		svc, node := str(body, "serviceName"), str(body, "nodeId")
		var sp, np *string
		if svc != "" {
			sp = &svc
		}
		if node != "" {
			np = &node
		}
		limit := int(num(body["limit"]))
		if limit <= 0 {
			limit = 200
		}
		paths, err := a.Graph.ListPaths(sp, np, limit)
		if err != nil {
			writeErr(w, 500, "internal", err.Error())
			return
		}
		var list []any
		for _, p := range paths {
			list = append(list, pathJSON(p))
		}
		out := doc{}
		out.put("paths", list)
		writeJSON(w, 200, out)
	case "GetPathDetail":
		id := str(body, "pathId")
		limit := int(num(body["traceLimit"]))
		if limit <= 0 {
			limit = 100
		}
		if limit > 500 {
			limit = 500
		}
		detail, err := a.Graph.GetPathDetail(id, limit)
		if err != nil {
			writeErr(w, 500, "internal", err.Error())
			return
		}
		if detail == nil {
			writeErr(w, 404, "not_found", "path not found")
			return
		}
		writeJSON(w, 200, pathDetailJSON(*detail))
	case "RebuildGraph":
		rep, err := a.Builder.AmendOnce()
		if err != nil {
			writeErr(w, 500, "internal", err.Error())
			return
		}
		out := doc{}
		out.put("scannedTraces", u64s(uint64(rep.ScannedTraces)))
		out.put("amendedTraces", u64s(uint64(rep.AmendedTraces)))
		out.put("skippedTraces", u64s(uint64(rep.SkippedTraces)))
		out.put("totalNodes", u64s(uint64(rep.TotalNodes)))
		out.put("totalEdges", u64s(uint64(rep.TotalEdges)))
		out.put("totalPaths", u64s(uint64(rep.TotalPaths)))
		out.put("revision", u64s(rep.Revision))
		writeJSON(w, 200, out)
	default:
		writeErr(w, 404, "unimplemented", "unknown method "+method)
	}
}

func (a *App) controlPlane(w http.ResponseWriter, r *http.Request, path string) {
	switch {
	case r.Method == http.MethodGet && path == "/auth/me":
		writeJSON(w, 200, map[string]any{
			"user": nil, "auth_required": false, "default_project_id": defaultProjectID,
		})
	case r.Method == http.MethodGet && path == "/projects":
		writeJSON(w, 200, map[string]any{
			"default_project_id": defaultProjectID,
			"projects": []any{map[string]any{
				"id": defaultProjectID, "slug": "default", "name": "Default",
				"owner_user_id": "", "created_at_ms": time.Now().UnixMilli(), "deleted_at_ms": nil,
			}},
		})
	default:
		writeErr(w, 404, "not_found", "unknown controlplane route")
	}
}

func signalDef(body map[string]any, create bool) (signals.SignalDef, error) {
	spec, err := parseSpec(asObj(body["spec"]))
	if err != nil {
		return signals.SignalDef{}, err
	}
	sev, ok := signals.ParseSeverity(str(body, "severity"))
	if !ok {
		sev = signals.SeverityMedium
	}
	enabled := true
	if b, present := boolopt(body, "enabled"); present {
		enabled = b
	}
	now := time.Now().UnixNano()
	def := signals.SignalDef{
		SignalType: str(body, "signalType"), Title: str(body, "title"), Description: str(body, "description"),
		Remedy: str(body, "remedy"), Severity: sev, Enabled: enabled, Spec: spec, CreatedAtNs: now, UpdatedAtNs: now,
	}
	if def.SignalType == "" {
		return def, nil
	}
	if err := signals.ValidateSignal(&def); err != nil {
		return signals.SignalDef{}, err
	}
	return def, nil
}

func parseSpec(m map[string]any) (signals.SignalSpec, error) {
	if m == nil {
		return signals.SignalSpec{}, signals.Validation("at least one condition is required")
	}
	scope := signals.Scope(str(m, "scope"))
	mode, ok := signals.ParseMatchMode(str(m, "matchMode"))
	if !ok {
		mode = signals.MatchAll
	}
	filters := asObj(m["filters"])
	var conds []signals.Condition
	for _, raw := range asArr(m["conditions"]) {
		c := asObj(raw)
		op := signals.Op(str(c, "op"))
		conds = append(conds, signals.Condition{Field: str(c, "field"), Op: op, Value: str(c, "value")})
	}
	spec := signals.SignalSpec{
		Scope: scope, MatchMode: mode,
		Filters: signals.Filters{
			ServiceName: str(filters, "serviceName"), SpanType: str(filters, "spanType"),
			SpanNameContains: str(filters, "spanNameContains"), ModelContains: str(filters, "modelContains"),
		},
		Conditions: conds,
	}
	if err := signals.ValidateSpec(&spec); err != nil {
		return spec, err
	}
	return spec, nil
}

func writeSignalErr(w http.ResponseWriter, err error) {
	if se, ok := err.(*signals.SignalError); ok {
		switch se.Kind {
		case "validation":
			writeErr(w, 400, "invalid_argument", se.Msg)
		case "exists":
			writeErr(w, 409, "already_exists", se.Msg)
		case "notfound":
			writeErr(w, 404, "not_found", se.Msg)
		default:
			writeErr(w, 400, "invalid_argument", se.Msg)
		}
		return
	}
	writeErr(w, 400, "invalid_argument", err.Error())
}

func boolish(v any) bool { b, _ := v.(bool); return b }
func boolp(m map[string]any, k string) *bool {
	b, ok := boolopt(m, k)
	if !ok {
		return nil
	}
	return &b
}

func nextToken(offset, count int, total int64) string {
	next := int64(offset + count)
	if next < total {
		return s64(next)
	}
	return ""
}

func strList(in []string) []any {
	var out []any
	for _, s := range in {
		out = append(out, s)
	}
	return out
}

func spanJSON(sp tracetypes.SpanRecord) doc {
	d := doc{}
	d.put("spanId", sp.SpanID)
	d.put("traceId", sp.TraceID)
	if sp.ParentSpanID != nil {
		d.put("parentSpanId", *sp.ParentSpanID)
	}
	d.put("name", sp.Name)
	d.put("kind", int32(sp.Kind))
	d.put("startTimeNs", s64(sp.StartTimeNs))
	d.put("endTimeNs", s64(sp.EndTimeNs))
	d.put("durationNs", s64(sp.DurationNs))
	d.put("statusCode", int32(sp.StatusCode))
	d.put("statusMessage", sp.StatusMessage)
	d.put("serviceName", sp.ServiceName)
	if len(sp.ResourceAttrs) > 0 {
		d.put("resourceAttributes", sp.ResourceAttrs)
	}
	d.put("scopeName", sp.ScopeName)
	d.put("scopeVersion", sp.ScopeVersion)
	if len(sp.Attributes) > 0 {
		d.put("attributes", sp.Attributes)
	}
	if ev := asArr(sp.Events); len(ev) > 0 {
		d.put("events", ev)
	}
	if lk := asArr(sp.Links); len(lk) > 0 {
		d.put("links", lk)
	}
	if ts := rfc3339(sp.ReceivedAtMs); ts != "" {
		d.put("receivedAt", ts)
	}
	return d
}

func usageJSON(u tracetypes.UsageTotals) doc {
	d := doc{}
	if u.TotalTokens != nil {
		d.put("totalTokens", s64(*u.TotalTokens))
	}
	if u.TotalCost != nil {
		d.put("totalCost", *u.TotalCost)
	}
	if u.CacheReadTokens != nil {
		d.put("cacheReadTokens", s64(*u.CacheReadTokens))
	}
	if u.Model != nil {
		d.put("model", *u.Model)
	}
	return d
}

func metricJSON(p tracetypes.MetricPoint) doc {
	d := doc{}
	d.put("metricName", p.MetricName)
	d.put("description", p.Description)
	d.put("unit", p.Unit)
	d.put("metricType", p.MetricType)
	if p.Temporality != nil {
		d.put("temporality", *p.Temporality)
	}
	if p.IsMonotonic != nil && *p.IsMonotonic {
		d.put("isMonotonic", true)
	}
	d.put("serviceName", p.ServiceName)
	d.put("scopeName", p.ScopeName)
	d.put("scopeVersion", p.ScopeVersion)
	if len(p.Attributes) > 0 {
		d.put("attributes", p.Attributes)
	}
	if p.StartTimeNs != nil {
		d.put("startTimeNs", s64(*p.StartTimeNs))
	}
	d.put("timeNs", s64(p.TimeNs))
	if p.IntValue != nil {
		d.put("intValue", s64(*p.IntValue))
	}
	if p.DoubleValue != nil {
		d.put("doubleValue", *p.DoubleValue)
	}
	if p.Count != nil {
		d.put("count", s64(*p.Count))
	}
	if p.Sum != nil {
		d.put("sum", *p.Sum)
	}
	if p.TraceID != nil {
		d.put("traceId", *p.TraceID)
	}
	if p.SpanID != nil {
		d.put("spanId", *p.SpanID)
	}
	return d
}

func logJSON(l tracetypes.LogEntry) doc {
	d := doc{}
	d.put("timeNs", s64(l.TimeNs))
	d.put("observedTimeNs", s64(l.ObservedTimeNs))
	if l.TraceID != nil {
		d.put("traceId", *l.TraceID)
	}
	if l.SpanID != nil {
		d.put("spanId", *l.SpanID)
	}
	d.put("severityNumber", int32(l.SeverityNumber))
	d.put("severityText", l.SeverityText)
	if l.Body != nil {
		d.put("body", l.Body)
	}
	d.put("serviceName", l.ServiceName)
	d.put("scopeName", l.ScopeName)
	if len(l.Attributes) > 0 {
		d.put("attributes", l.Attributes)
	}
	return d
}

func eventJSON(ev signals.Event) doc {
	d := doc{}
	d.put("id", ev.ID)
	d.put("signalType", ev.SignalType)
	d.put("severity", string(ev.Severity))
	d.put("serviceName", ev.ServiceName)
	d.put("message", ev.Message)
	d.put("details", detailsJSON(ev.Details))
	d.put("traceId", ev.TraceID)
	if ev.ConversationID != nil {
		d.put("conversationId", *ev.ConversationID)
	}
	d.put("dedupeKey", ev.DedupeKey)
	d.put("occurredAtMs", s64(ev.OccurredAtMs))
	if ev.SeenAtMs != nil {
		d.put("seenAtMs", s64(*ev.SeenAtMs))
	}
	return d
}

func detailsJSON(d signals.Details) doc {
	out := doc{}
	out.put("spans", int32(d.Spans))
	out.put("group", d.Group)
	out.put("traceIds", strList(d.TraceIDs))
	out.put("groupTraceIds", strList(d.GroupTraceIDs))
	out.put("spanIds", strList(d.SpanIDs))
	out.put("why", d.Why)
	if len(d.Parameters) > 0 {
		out.put("parameters", d.Parameters)
	}
	if len(d.Measurements) > 0 {
		out.put("measurements", d.Measurements)
	}
	var evs []any
	for _, e := range d.Evidence {
		item := doc{}
		item.put("spanId", e.SpanID)
		item.put("traceId", e.TraceID)
		item.put("name", e.Name)
		if e.SpanType != nil {
			item.put("spanType", *e.SpanType)
		}
		item.put("status", e.Status)
		if e.StatusMessage != nil {
			item.put("statusMessage", *e.StatusMessage)
		}
		if e.Model != nil {
			item.put("model", *e.Model)
		}
		if e.Tool != nil {
			item.put("tool", *e.Tool)
		}
		item.put("durationMs", e.DurationMs)
		if e.Tokens != nil {
			item.put("tokens", s64(*e.Tokens))
		}
		if e.Cost != nil {
			item.put("cost", *e.Cost)
		}
		if e.Input != nil {
			item.put("input", *e.Input)
		}
		if e.Output != nil {
			item.put("output", *e.Output)
		}
		if e.Reason != nil {
			item.put("reason", *e.Reason)
		}
		evs = append(evs, item)
	}
	out.put("evidence", evs)
	if d.EvidenceTruncated {
		out.put("evidenceTruncated", true)
	}
	var actions []any
	for _, a := range d.RecommendedActions {
		item := doc{}
		item.put("kind", a.Kind)
		item.put("label", a.Label)
		actions = append(actions, item)
	}
	out.put("recommendedActions", actions)
	return out
}

func insightJSON(ins signals.Insight) doc {
	d := doc{}
	d.put("signalType", ins.SignalType)
	d.put("title", ins.Title)
	d.put("severity", string(ins.Severity))
	d.put("status", ins.Status)
	d.put("totalCount", s64(ins.TotalCount))
	d.put("unseenCount", s64(ins.UnseenCount))
	d.put("recentCount", s64(ins.RecentCount))
	d.put("previousCount", s64(ins.PreviousCount))
	d.put("affectedTraces", s64(ins.AffectedTraces))
	d.put("remedy", ins.Remedy)
	d.put("topCauses", strList(ins.TopCauses))
	var daily []any
	for _, c := range ins.DailyCounts {
		item := doc{}
		item.put("date", c.Date)
		item.put("count", s64(c.Count))
		daily = append(daily, item)
	}
	d.put("dailyCounts", daily)
	d.put("category", ins.Category)
	d.put("isCustom", ins.IsCustom)
	return d
}

func catalogJSON(item signals.CatalogItem, enabled bool, cfg map[string]any) doc {
	d := doc{}
	d.put("signalType", item.SignalType)
	d.put("title", item.Title)
	d.put("description", item.Description)
	d.put("category", item.Category)
	d.put("severity", string(item.Severity))
	d.put("defaultEnabled", item.DefaultEnabled)
	if len(item.DefaultParams) > 0 {
		d.put("defaultParams", item.DefaultParams)
	}
	d.put("remedy", item.Remedy)
	d.put("enabled", enabled)
	if len(cfg) > 0 {
		d.put("effectiveConfig", cfg)
	}
	d.put("isCustom", item.IsCustom)
	if item.Spec != nil {
		d.put("spec", specJSON(*item.Spec))
	}
	return d
}

func specJSON(spec signals.SignalSpec) doc {
	d := doc{}
	d.put("scope", string(spec.Scope))
	filters := doc{}
	filters.put("serviceName", spec.Filters.ServiceName)
	filters.put("spanType", spec.Filters.SpanType)
	filters.put("spanNameContains", spec.Filters.SpanNameContains)
	filters.put("modelContains", spec.Filters.ModelContains)
	d.put("filters", filters)
	d.put("matchMode", string(spec.MatchMode))
	var conds []any
	for _, c := range spec.Conditions {
		item := doc{}
		item.put("field", c.Field)
		item.put("op", string(c.Op))
		item.put("value", c.Value)
		conds = append(conds, item)
	}
	d.put("conditions", conds)
	return d
}

func subJSONItem(s signals.Subscription) doc {
	d := doc{}
	d.put("serviceName", s.ServiceName)
	d.put("signalType", s.SignalType)
	d.put("enabled", s.Enabled)
	if len(s.Config) > 0 {
		d.put("config", s.Config)
	}
	d.put("updatedAtMs", s64(s.UpdatedAtMs))
	return d
}

func graphJSON(g graph.ExecutionGraph) doc {
	var nodes, edges, paths []any
	for _, n := range g.Nodes {
		nodes = append(nodes, nodeJSON(n))
	}
	for _, e := range g.Edges {
		edges = append(edges, edgeJSON(e))
	}
	for _, p := range g.Paths {
		paths = append(paths, pathJSON(p))
	}
	out := doc{}
	out.put("nodes", nodes)
	out.put("edges", edges)
	out.put("paths", paths)
	out.put("context", contextJSON(g.Context))
	return out
}

func nodeJSON(n graph.GraphNode) doc {
	d := doc{}
	d.put("nodeId", n.NodeID)
	d.put("label", n.Label)
	d.put("kind", string(n.Kind))
	d.put("services", strList(n.Services))
	d.put("spanCount", u64s(n.SpanCount))
	d.put("traceCount", u64s(n.TraceCount))
	d.put("errorCount", u64s(n.ErrorCount))
	d.put("avgDurationMs", n.AvgDurationMs)
	d.put("totalTokens", u64s(n.TotalTokens))
	d.put("totalCostUsd", n.TotalCostUSD)
	d.put("isEntry", n.IsEntry)
	d.put("isExit", n.IsExit)
	d.put("hasSelfLoop", n.HasSelfLoop)
	cc := doc{}
	cc.put("filepaths", strList(n.CodeContext.Filepaths))
	cc.put("functions", strList(n.CodeContext.Functions))
	cc.put("namespaces", strList(n.CodeContext.Namespaces))
	cc.put("capabilities", strList(n.CodeContext.Capabilities))
	cc.put("models", strList(n.CodeContext.Models))
	cc.put("tools", strList(n.CodeContext.Tools))
	cc.put("spanTypes", strList(n.CodeContext.SpanTypes))
	d.put("codeContext", cc)
	return d
}

func edgeJSON(e graph.GraphEdge) doc {
	d := doc{}
	d.put("edgeId", e.EdgeID)
	d.put("fromNodeId", e.FromNodeID)
	d.put("toNodeId", e.ToNodeID)
	d.put("kind", string(e.Kind))
	d.put("transitionCount", u64s(e.TransitionCount))
	d.put("traceCount", u64s(e.TraceCount))
	d.put("isLoop", e.IsLoop)
	d.put("avgGapMs", e.AvgGapMs)
	return d
}

func pathJSON(p graph.GraphPath) doc {
	d := doc{}
	d.put("pathId", p.PathID)
	d.put("signature", p.Signature)
	d.put("collapsedSignature", p.CollapsedSignature)
	var steps []any
	for _, s := range p.Steps {
		item := doc{}
		item.put("stepIndex", int32(s.StepIndex))
		item.put("nodeId", s.NodeID)
		item.put("label", s.Label)
		item.put("kind", string(s.Kind))
		item.put("depth", int32(s.Depth))
		item.put("isLoopBack", s.IsLoopBack)
		steps = append(steps, item)
	}
	d.put("steps", steps)
	d.put("nodeIds", strList(p.NodeIDs))
	d.put("edgeIds", strList(p.EdgeIDs))
	d.put("hasLoops", p.HasLoops)
	d.put("loopCount", int32(p.LoopCount))
	d.put("maxDepth", int32(p.MaxDepth))
	d.put("services", strList(p.Services))
	d.put("traceCount", u64s(p.TraceCount))
	d.put("errorCount", u64s(p.ErrorCount))
	d.put("avgDurationMs", p.AvgDurationMs)
	d.put("p95DurationMs", p.P95DurationMs)
	d.put("totalTokens", u64s(p.TotalTokens))
	d.put("totalCostUsd", p.TotalCostUSD)
	d.put("llmCallCount", u64s(p.LLMCallCount))
	d.put("toolCallCount", u64s(p.ToolCallCount))
	d.put("evalCount", u64s(p.EvalCount))
	if p.AvgEvalScore != nil {
		d.put("avgEvalScore", *p.AvgEvalScore)
	}
	d.put("firstSeenNs", s64(p.FirstSeenNs))
	d.put("lastSeenNs", s64(p.LastSeenNs))
	return d
}

func contextJSON(c graph.CodebaseContext) doc {
	d := doc{}
	d.put("services", strList(c.Services))
	d.put("entrypoints", strList(c.Entrypoints))
	d.put("exits", strList(c.Exits))
	d.put("models", strList(c.Models))
	d.put("tools", strList(c.Tools))
	d.put("codeFiles", strList(c.CodeFiles))
	d.put("codeFunctions", strList(c.CodeFunctions))
	d.put("capabilities", strList(c.Capabilities))
	d.put("loopNodes", strList(c.LoopNodes))
	d.put("totalTraces", u64s(c.TotalTraces))
	d.put("totalSpans", u64s(c.TotalSpans))
	d.put("totalPaths", u64s(c.TotalPaths))
	d.put("revision", u64s(c.Revision))
	d.put("lastAmendedAtNs", s64(c.LastAmendedAtNs))
	return d
}

func pathDetailJSON(d graph.PathDetail) doc {
	out := doc{}
	out.put("path", pathJSON(d.Path))
	out.put("shareOfTraces", d.ShareOfTraces)
	var llms []any
	for _, c := range d.LLMCalls {
		item := doc{}
		item.put("nodeId", c.NodeID)
		item.put("label", c.Label)
		if c.Model != nil {
			item.put("model", *c.Model)
		}
		item.put("callCount", u64s(c.CallCount))
		item.put("errorCount", u64s(c.ErrorCount))
		item.put("avgDurationMs", c.AvgDurationMs)
		if c.AvgInputTokens != nil {
			item.put("avgInputTokens", *c.AvgInputTokens)
		}
		if c.AvgOutputTokens != nil {
			item.put("avgOutputTokens", *c.AvgOutputTokens)
		}
		item.put("totalCostUsd", c.TotalCostUSD)
		item.put("finishReasons", strList(c.FinishReasons))
		llms = append(llms, item)
	}
	var tools []any
	for _, c := range d.ToolCalls {
		item := doc{}
		item.put("nodeId", c.NodeID)
		item.put("toolName", c.ToolName)
		item.put("callCount", u64s(c.CallCount))
		item.put("errorCount", u64s(c.ErrorCount))
		item.put("avgDurationMs", c.AvgDurationMs)
		tools = append(tools, item)
	}
	var evals []any
	for _, c := range d.Evals {
		item := doc{}
		item.put("name", c.Name)
		item.put("kind", string(c.Kind))
		item.put("count", u64s(c.Count))
		item.put("passedCount", u64s(c.PassedCount))
		item.put("failedCount", u64s(c.FailedCount))
		if c.AvgScore != nil {
			item.put("avgScore", *c.AvgScore)
		}
		evals = append(evals, item)
	}
	cc := doc{}
	cc.put("services", strList(d.CodeContext.Services))
	cc.put("files", strList(d.CodeContext.Files))
	cc.put("functions", strList(d.CodeContext.Functions))
	cc.put("capabilities", strList(d.CodeContext.Capabilities))
	cc.put("models", strList(d.CodeContext.Models))
	cc.put("tools", strList(d.CodeContext.Tools))
	var traces []any
	for _, t := range d.Traces {
		item := doc{}
		item.put("traceId", t.TraceID)
		item.put("serviceName", t.ServiceName)
		item.put("rootSpanName", t.RootSpanName)
		item.put("startTimeNs", s64(t.StartTimeNs))
		item.put("durationMs", t.DurationMs)
		item.put("statusCode", int32(t.StatusCode))
		item.put("spanCount", u64s(t.SpanCount))
		item.put("llmCalls", u64s(t.LLMCalls))
		item.put("toolCalls", u64s(t.ToolCalls))
		item.put("totalTokens", u64s(t.TotalTokens))
		item.put("costUsd", t.CostUSD)
		if t.OutputLabel != nil {
			item.put("outputLabel", *t.OutputLabel)
		}
		traces = append(traces, item)
	}
	out.put("llmCalls", llms)
	out.put("toolCalls", tools)
	out.put("evals", evals)
	out.put("codeContext", cc)
	out.put("traces", traces)
	return out
}
