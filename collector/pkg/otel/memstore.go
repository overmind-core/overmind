package otel

import (
	"encoding/json"
	"os"
	"sort"
	"strings"
	"sync"

	"github.com/overmind/tracing/tracetypes"
)

type Store struct {
	mu      sync.Mutex
	path    string
	spans   []tracetypes.SpanRecord
	metrics []tracetypes.MetricPoint
	logs    []tracetypes.LogEntry
}

type diskSnap struct {
	Spans   []tracetypes.SpanRecord  `json:"spans"`
	Metrics []tracetypes.MetricPoint `json:"metrics"`
	Logs    []tracetypes.LogEntry    `json:"logs"`
}

func NewStore() *Store { return &Store{} }

func OpenStore(path string) *Store {
	s := &Store{path: path}
	if path == "" {
		return s
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return s
	}
	var snap diskSnap
	if json.Unmarshal(b, &snap) == nil {
		s.spans, s.metrics, s.logs = snap.Spans, snap.Metrics, snap.Logs
	}
	return s
}

func (s *Store) AddSpans(in []tracetypes.SpanRecord) {
	if len(in) == 0 {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.spans = append(s.spans, in...)
	s.flush()
}

func (s *Store) AddMetrics(in []tracetypes.MetricPoint) {
	if len(in) == 0 {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.metrics = append(s.metrics, in...)
	s.flush()
}

func (s *Store) AddLogs(in []tracetypes.LogEntry) {
	if len(in) == 0 {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.logs = append(s.logs, in...)
	s.flush()
}

func (s *Store) AppendScoreEvent(traceID, spanID string, timeNs, receivedMs int64, attrs map[string]any) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for i := range s.spans {
		if s.spans[i].TraceID != traceID || s.spans[i].SpanID != spanID {
			continue
		}
		events := tracetypes.AsArray(s.spans[i].Events)
		events = append(events, map[string]any{
			"name": "overmind.score", "time_unix_nano": timeNs, "attributes": attrs,
		})
		s.spans[i].Events = events
		s.flush()
		return
	}
}

func (s *Store) flush() {
	if s.path == "" {
		return
	}
	b, err := json.Marshal(diskSnap{Spans: s.spans, Metrics: s.metrics, Logs: s.logs})
	if err != nil {
		return
	}
	_ = os.WriteFile(s.path, b, 0o644)
}

func (s *Store) RecentSpans(sinceReceivedMs int64, limit int) ([]tracetypes.SpanRecord, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out []tracetypes.SpanRecord
	for _, sp := range s.spans {
		if sp.ReceivedAtMs >= sinceReceivedMs {
			out = append(out, sp)
		}
	}
	if limit > 0 && len(out) > limit {
		out = out[len(out)-limit:]
	}
	if out == nil {
		out = []tracetypes.SpanRecord{}
	}
	return out, nil
}

type TraceQuery struct {
	PageSize, Offset                     int
	AllSpans                             bool
	TraceID, SpanID, NameContains, Model string
	ServiceNames                         []string
	StatusCode                           *int32
	HasError, HasModel                   *bool
	StartGte, StartLte, DurGte, DurLte   *int64
	TokensGte, TokensLte                 *int64
	CostGte, CostLte                     *float64
	OrderBy                              int
	Ascending                            bool
}

type SpanPage struct {
	Rows       []tracetypes.SpanRecord
	Usage      []tracetypes.UsageTotals
	TotalCount int64
}

func (s *Store) ListSpans(q TraceQuery) SpanPage {
	s.mu.Lock()
	defer s.mu.Unlock()
	byTrace := map[string][]tracetypes.SpanRecord{}
	var order []string
	for _, sp := range s.spans {
		if _, ok := byTrace[sp.TraceID]; !ok {
			order = append(order, sp.TraceID)
		}
		byTrace[sp.TraceID] = append(byTrace[sp.TraceID], sp)
	}
	type row struct {
		span  tracetypes.SpanRecord
		usage tracetypes.UsageTotals
	}
	var rows []row
	if q.AllSpans {
		for _, id := range order {
			spans := byTrace[id]
			totals := (tracetypes.UsageTotals{}).Sum(ptrs(spans))
			for _, sp := range spans {
				if spanMatch(sp, totals, spans, q, true) {
					own := (tracetypes.UsageTotals{}).Sum([]*tracetypes.SpanRecord{&sp})
					rows = append(rows, row{sp, own})
				}
			}
		}
	} else {
		for _, id := range order {
			spans := byTrace[id]
			head := headSpan(spans)
			totals := (tracetypes.UsageTotals{}).Sum(ptrs(spans))
			if spanMatch(head, totals, spans, q, false) {
				rows = append(rows, row{head, totals})
			}
		}
	}
	sort.SliceStable(rows, func(i, j int) bool {
		if q.Ascending {
			return compareRows(rows[i].span, rows[i].usage, rows[j].span, rows[j].usage, q.OrderBy)
		}
		return compareRows(rows[j].span, rows[j].usage, rows[i].span, rows[i].usage, q.OrderBy)
	})
	total := int64(len(rows))
	start := q.Offset
	if start < 0 {
		start = 0
	}
	if start > len(rows) {
		start = len(rows)
	}
	end := len(rows)
	limit := q.PageSize
	if limit <= 0 {
		limit = 50
	}
	if start+limit < end {
		end = start + limit
	}
	page := rows[start:end]
	out := SpanPage{TotalCount: total}
	for _, r := range page {
		out.Rows = append(out.Rows, r.span)
		out.Usage = append(out.Usage, r.usage)
	}
	return out
}

func compareRows(a tracetypes.SpanRecord, au tracetypes.UsageTotals, b tracetypes.SpanRecord, bu tracetypes.UsageTotals, order int) bool {
	switch order {
	case 2:
		if a.DurationNs != b.DurationNs {
			return a.DurationNs < b.DurationNs
		}
	case 3:
		if a.Name != b.Name {
			return a.Name < b.Name
		}
	case 4:
		if a.StatusCode != b.StatusCode {
			return a.StatusCode < b.StatusCode
		}
	case 5:
		if a.ServiceName != b.ServiceName {
			return a.ServiceName < b.ServiceName
		}
	case 6:
		at, bt := int64(0), int64(0)
		if au.TotalTokens != nil {
			at = *au.TotalTokens
		}
		if bu.TotalTokens != nil {
			bt = *bu.TotalTokens
		}
		if at != bt {
			return at < bt
		}
	case 7:
		ac, bc := 0.0, 0.0
		if au.TotalCost != nil {
			ac = *au.TotalCost
		}
		if bu.TotalCost != nil {
			bc = *bu.TotalCost
		}
		if ac != bc {
			return ac < bc
		}
	case 8:
		am, bm := modelOf(a), modelOf(b)
		if am != bm {
			return am < bm
		}
	default:
		if a.StartTimeNs != b.StartTimeNs {
			return a.StartTimeNs < b.StartTimeNs
		}
	}
	return a.SpanID < b.SpanID
}

func spanMatch(sp tracetypes.SpanRecord, totals tracetypes.UsageTotals, trace []tracetypes.SpanRecord, q TraceQuery, row bool) bool {
	if q.TraceID != "" && sp.TraceID != q.TraceID {
		return false
	}
	if q.SpanID != "" && sp.SpanID != q.SpanID {
		return false
	}
	if q.NameContains != "" && !strings.Contains(strings.ToLower(sp.Name), strings.ToLower(q.NameContains)) {
		return false
	}
	if len(q.ServiceNames) > 0 && !containsFold(q.ServiceNames, sp.ServiceName) {
		return false
	}
	if q.StatusCode != nil && sp.StatusCode != *q.StatusCode {
		return false
	}
	if q.HasError != nil {
		err := false
		if row {
			err = sp.StatusCode == 2
		} else {
			for _, s := range trace {
				if s.StatusCode == 2 {
					err = true
					break
				}
			}
		}
		if *q.HasError != err {
			return false
		}
	}
	if q.StartGte != nil && sp.StartTimeNs < *q.StartGte {
		return false
	}
	if q.StartLte != nil && sp.StartTimeNs > *q.StartLte {
		return false
	}
	if q.DurGte != nil && sp.DurationNs < *q.DurGte {
		return false
	}
	if q.DurLte != nil && sp.DurationNs > *q.DurLte {
		return false
	}
	models := traceModels(trace)
	if q.Model != "" && !containsFold(models, q.Model) && !strings.EqualFold(modelOf(sp), q.Model) {
		return false
	}
	if q.HasModel != nil {
		has := len(models) > 0
		if row {
			has = modelOf(sp) != ""
		}
		if *q.HasModel != has {
			return false
		}
	}
	var tokens int64
	if totals.TotalTokens != nil {
		tokens = *totals.TotalTokens
	}
	if q.TokensGte != nil && (totals.TotalTokens == nil || tokens < *q.TokensGte) {
		return false
	}
	if q.TokensLte != nil && totals.TotalTokens != nil && tokens > *q.TokensLte {
		return false
	}
	if q.CostGte != nil && (totals.TotalCost == nil || *totals.TotalCost < *q.CostGte) {
		return false
	}
	if q.CostLte != nil && totals.TotalCost != nil && *totals.TotalCost > *q.CostLte {
		return false
	}
	return true
}

func headSpan(spans []tracetypes.SpanRecord) tracetypes.SpanRecord {
	best := spans[0]
	for _, sp := range spans[1:] {
		if betterHead(sp, best) {
			best = sp
		}
	}
	return best
}

func betterHead(a, b tracetypes.SpanRecord) bool {
	aRoot := a.ParentSpanID == nil || strings.TrimSpace(*a.ParentSpanID) == ""
	bRoot := b.ParentSpanID == nil || strings.TrimSpace(*b.ParentSpanID) == ""
	if aRoot != bRoot {
		return aRoot
	}
	if a.StartTimeNs != b.StartTimeNs {
		return a.StartTimeNs < b.StartTimeNs
	}
	return a.SpanID < b.SpanID
}

func (s *Store) Trace(id string) (root tracetypes.SpanRecord, spans []tracetypes.SpanRecord, usage tracetypes.UsageTotals, ok bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, sp := range s.spans {
		if sp.TraceID == id {
			spans = append(spans, sp)
		}
	}
	if len(spans) == 0 {
		return root, nil, usage, false
	}
	sort.Slice(spans, func(i, j int) bool {
		if spans[i].StartTimeNs != spans[j].StartTimeNs {
			return spans[i].StartTimeNs < spans[j].StartTimeNs
		}
		return spans[i].SpanID < spans[j].SpanID
	})
	return headSpan(spans), spans, (tracetypes.UsageTotals{}).Sum(ptrs(spans)), true
}

func (s *Store) Services() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	seen := map[string]struct{}{}
	for _, sp := range s.spans {
		if sp.ServiceName != "" {
			seen[sp.ServiceName] = struct{}{}
		}
	}
	for _, m := range s.metrics {
		if m.ServiceName != "" {
			seen[m.ServiceName] = struct{}{}
		}
	}
	for _, l := range s.logs {
		if l.ServiceName != "" {
			seen[l.ServiceName] = struct{}{}
		}
	}
	var out []string
	for name := range seen {
		out = append(out, name)
	}
	sort.Strings(out)
	return out
}

func (s *Store) Models() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	seen := map[string]struct{}{}
	for _, sp := range s.spans {
		if m := modelOf(sp); m != "" {
			seen[m] = struct{}{}
		}
	}
	var out []string
	for name := range seen {
		out = append(out, name)
	}
	sort.Strings(out)
	return out
}

type MetricQuery struct {
	Offset, Limit                             int
	NameContains, MetricType, TraceID, SpanID string
	Services                                  []string
	StartGte, StartLte                        *int64
}

func (s *Store) ListMetrics(q MetricQuery) (points []tracetypes.MetricPoint, total int64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var matched []tracetypes.MetricPoint
	for _, p := range s.metrics {
		if q.NameContains != "" && !strings.Contains(strings.ToLower(p.MetricName), strings.ToLower(q.NameContains)) {
			continue
		}
		if q.MetricType != "" && !strings.EqualFold(p.MetricType, q.MetricType) {
			continue
		}
		if len(q.Services) > 0 && !containsFold(q.Services, p.ServiceName) {
			continue
		}
		if q.TraceID != "" && (p.TraceID == nil || *p.TraceID != q.TraceID) {
			continue
		}
		if q.SpanID != "" && (p.SpanID == nil || *p.SpanID != q.SpanID) {
			continue
		}
		if q.StartGte != nil && p.TimeNs < *q.StartGte {
			continue
		}
		if q.StartLte != nil && p.TimeNs > *q.StartLte {
			continue
		}
		matched = append(matched, p)
	}
	sort.Slice(matched, func(i, j int) bool { return matched[i].TimeNs > matched[j].TimeNs })
	total = int64(len(matched))
	return pageSlice(matched, q.Offset, q.Limit), total
}

type LogQuery struct {
	Offset, Limit                            int
	Service, Severity, Body, TraceID, SpanID string
	StartGte, StartLte                       *int64
}

func (s *Store) ListLogs(q LogQuery) (logs []tracetypes.LogEntry, total int64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var matched []tracetypes.LogEntry
	for _, l := range s.logs {
		if q.Service != "" && !strings.EqualFold(l.ServiceName, q.Service) {
			continue
		}
		if q.Severity != "" && !strings.EqualFold(l.SeverityText, q.Severity) {
			continue
		}
		if q.Body != "" && !strings.Contains(strings.ToLower(bodyText(l.Body)), strings.ToLower(q.Body)) {
			continue
		}
		if q.TraceID != "" && (l.TraceID == nil || *l.TraceID != q.TraceID) {
			continue
		}
		if q.SpanID != "" && (l.SpanID == nil || *l.SpanID != q.SpanID) {
			continue
		}
		if q.StartGte != nil && l.TimeNs < *q.StartGte {
			continue
		}
		if q.StartLte != nil && l.TimeNs > *q.StartLte {
			continue
		}
		matched = append(matched, l)
	}
	sort.Slice(matched, func(i, j int) bool { return matched[i].TimeNs > matched[j].TimeNs })
	total = int64(len(matched))
	return pageSlice(matched, q.Offset, q.Limit), total
}

type EventRow struct {
	TraceID, SpanID, SpanName, Service, Name string
	TimeNs                                   int64
	Attributes                               map[string]any
}

func (s *Store) ListEvents(traceID, spanID, name string, offset, limit int) ([]EventRow, int64) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var rows []EventRow
	for _, sp := range s.spans {
		if traceID != "" && sp.TraceID != traceID {
			continue
		}
		if spanID != "" && sp.SpanID != spanID {
			continue
		}
		for _, ev := range tracetypes.AsArray(sp.Events) {
			e := tracetypes.AsObject(ev)
			n, _ := e["name"].(string)
			if name != "" && !strings.Contains(strings.ToLower(n), strings.ToLower(name)) {
				continue
			}
			tm, _ := tracetypes.AsI64(e["time_unix_nano"])
			rows = append(rows, EventRow{
				TraceID: sp.TraceID, SpanID: sp.SpanID, SpanName: sp.Name, Service: sp.ServiceName,
				Name: n, TimeNs: tm, Attributes: tracetypes.AsObject(e["attributes"]),
			})
		}
	}
	sort.Slice(rows, func(i, j int) bool { return rows[i].TimeNs > rows[j].TimeNs })
	total := int64(len(rows))
	return pageSlice(rows, offset, limit), total
}

func (s *Store) SnapshotSpans() []tracetypes.SpanRecord {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]tracetypes.SpanRecord(nil), s.spans...)
}

func (s *Store) SnapshotMetrics() []tracetypes.MetricPoint {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]tracetypes.MetricPoint(nil), s.metrics...)
}

func ptrs(spans []tracetypes.SpanRecord) []*tracetypes.SpanRecord {
	out := make([]*tracetypes.SpanRecord, len(spans))
	for i := range spans {
		out[i] = &spans[i]
	}
	return out
}

func modelOf(sp tracetypes.SpanRecord) string {
	if sp.Usage.Model != nil {
		return *sp.Usage.Model
	}
	return ""
}

func traceModels(spans []tracetypes.SpanRecord) []string {
	var out []string
	seen := map[string]struct{}{}
	for _, sp := range spans {
		if m := modelOf(sp); m != "" {
			if _, ok := seen[m]; !ok {
				seen[m] = struct{}{}
				out = append(out, m)
			}
		}
	}
	return out
}

func containsFold(list []string, v string) bool {
	for _, s := range list {
		if strings.EqualFold(s, v) {
			return true
		}
	}
	return false
}

func bodyText(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return tracetypes.JSONText(v)
}

func pageSlice[T any](in []T, offset, limit int) []T {
	if offset < 0 {
		offset = 0
	}
	if offset > len(in) {
		offset = len(in)
	}
	end := len(in)
	if limit <= 0 {
		limit = 50
	}
	if offset+limit < end {
		end = offset + limit
	}
	out := in[offset:end]
	if out == nil {
		return []T{}
	}
	return out
}
