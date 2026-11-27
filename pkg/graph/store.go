package graph

import (
	"encoding/json"
	"errors"
	"os"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/overmind/tracing/tracetypes"
)

// SchemaSQL is the DuckDB document the Rust GraphStore materializes.
// This port persists the same rows as JSON so Open/reopen keeps amend semantics
// without a CGO DuckDB build.
const SchemaSQL = `
CREATE TABLE IF NOT EXISTS graph_meta (
    id INTEGER PRIMARY KEY,
    revision BIGINT NOT NULL,
    last_amended_at_ns BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_traces (
    trace_id VARCHAR PRIMARY KEY,
    service_name VARCHAR NOT NULL,
    span_count BIGINT NOT NULL,
    path_id VARCHAR NOT NULL,
    fingerprint VARCHAR NOT NULL,
    extracted_json JSON NOT NULL,
    start_time_ns BIGINT NOT NULL,
    amended_at_ns BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_nodes (
    node_id VARCHAR PRIMARY KEY,
    node_json JSON NOT NULL,
    trace_count BIGINT NOT NULL,
    span_count BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_edges (
    edge_id VARCHAR PRIMARY KEY,
    edge_json JSON NOT NULL,
    transition_count BIGINT NOT NULL,
    trace_count BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_paths (
    path_id VARCHAR PRIMARY KEY,
    path_json JSON NOT NULL,
    trace_count BIGINT NOT NULL,
    last_seen_ns BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_context (
    id INTEGER PRIMARY KEY,
    context_json JSON NOT NULL
);
`

type snapshot struct {
	Revision        uint64                     `json:"revision"`
	LastAmendedAtNs int64                      `json:"last_amended_at_ns"`
	Traces          map[string]*ExtractedTrace `json:"traces"`
}

type GraphStore struct {
	mu   sync.Mutex
	path string
	snap snapshot
}

func OpenInMemory() (*GraphStore, error) {
	return &GraphStore{snap: snapshot{Traces: map[string]*ExtractedTrace{}}}, nil
}

func Open(path string) (*GraphStore, error) {
	s := &GraphStore{path: path, snap: snapshot{Traces: map[string]*ExtractedTrace{}}}
	b, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return s, nil
		}
		return nil, err
	}
	if len(b) == 0 {
		return s, nil
	}
	if err := json.Unmarshal(b, &s.snap); err != nil {
		return nil, err
	}
	if s.snap.Traces == nil {
		s.snap.Traces = map[string]*ExtractedTrace{}
	}
	return s, nil
}

func (s *GraphStore) Revision() (uint64, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.snap.Revision, nil
}

func (s *GraphStore) AmendTrace(spans []tracetypes.SpanRecord) (TraceAmendOutcome, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(spans) == 0 {
		return TraceAmendOutcome{Status: AmendSkipped, Revision: s.snap.Revision}, nil
	}
	first := spans[0].TraceID
	for i := range spans {
		if spans[i].TraceID != first {
			return TraceAmendOutcome{}, errors.New("amend_trace expects spans from a single trace_id")
		}
	}
	extracted := ExtractTrace(spans)
	if extracted == nil {
		return TraceAmendOutcome{TraceID: first, Status: AmendSkipped, Revision: s.snap.Revision}, nil
	}
	if prev, ok := s.snap.Traces[extracted.TraceID]; ok && prev.Fingerprint == extracted.Fingerprint {
		return TraceAmendOutcome{TraceID: extracted.TraceID, PathID: extracted.PathID, Status: AmendUnchanged, Revision: s.snap.Revision}, nil
	}
	status := AmendInserted
	if _, ok := s.snap.Traces[extracted.TraceID]; ok {
		status = AmendUpdated
	}
	now := nowNs()
	s.snap.Traces[extracted.TraceID] = extracted
	s.snap.Revision++
	s.snap.LastAmendedAtNs = now
	if err := s.flush(); err != nil {
		return TraceAmendOutcome{}, err
	}
	return TraceAmendOutcome{TraceID: extracted.TraceID, PathID: extracted.PathID, Status: status, Revision: s.snap.Revision}, nil
}

func (s *GraphStore) AmendSpans(spans []tracetypes.SpanRecord) (AmendReport, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	by := map[string][]tracetypes.SpanRecord{}
	var ids []string
	for i := range spans {
		id := strings.TrimSpace(spans[i].TraceID)
		if id == "" {
			continue
		}
		if _, ok := by[id]; !ok {
			ids = append(ids, id)
		}
		by[id] = append(by[id], spans[i])
	}
	sort.Strings(ids)
	scanned := len(ids)
	if scanned == 0 {
		n, e, p := s.countsLocked()
		return AmendReport{TotalNodes: n, TotalEdges: e, TotalPaths: p, Revision: s.snap.Revision}, nil
	}
	var upsert []*ExtractedTrace
	skipped := 0
	for _, id := range ids {
		extracted := ExtractTrace(by[id])
		if extracted == nil {
			continue
		}
		if prev, ok := s.snap.Traces[extracted.TraceID]; ok && prev.Fingerprint == extracted.Fingerprint {
			skipped++
			continue
		}
		upsert = append(upsert, extracted)
	}
	if len(upsert) == 0 {
		n, e, p := s.countsLocked()
		return AmendReport{ScannedTraces: scanned, SkippedTraces: skipped, TotalNodes: n, TotalEdges: e, TotalPaths: p, Revision: s.snap.Revision}, nil
	}
	now := nowNs()
	for _, extracted := range upsert {
		s.snap.Traces[extracted.TraceID] = extracted
	}
	s.snap.Revision++
	s.snap.LastAmendedAtNs = now
	g := s.graphLocked(nil, 0)
	if err := s.flush(); err != nil {
		return AmendReport{}, err
	}
	return AmendReport{
		ScannedTraces: scanned, AmendedTraces: len(upsert), SkippedTraces: skipped,
		TotalNodes: len(g.Nodes), TotalEdges: len(g.Edges), TotalPaths: len(g.Paths), Revision: s.snap.Revision,
	}, nil
}

func (s *GraphStore) GetGraph(serviceName *string, limitPaths int) (ExecutionGraph, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.graphLocked(serviceName, limitPaths), nil
}

func (s *GraphStore) ListPaths(serviceName, nodeID *string, limit int) ([]GraphPath, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	g := s.graphLocked(serviceName, 0)
	paths := g.Paths
	if nodeID != nil && strings.TrimSpace(*nodeID) != "" {
		nid := strings.TrimSpace(*nodeID)
		var filtered []GraphPath
		for _, p := range paths {
			for _, id := range p.NodeIDs {
				if id == nid {
					filtered = append(filtered, p)
					break
				}
			}
		}
		paths = filtered
	}
	if limit > 0 && len(paths) > limit {
		paths = paths[:limit]
	}
	if paths == nil {
		paths = []GraphPath{}
	}
	return paths, nil
}

func (s *GraphStore) GetPathDetail(pathID string, traceLimit int) (*PathDetail, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var traces []*ExtractedTrace
	for _, t := range s.snap.Traces {
		if t.PathID == pathID {
			traces = append(traces, t)
		}
	}
	if len(traces) == 0 {
		return nil, nil
	}
	sort.Slice(traces, func(i, j int) bool {
		if traces[i].StartTimeNs != traces[j].StartTimeNs {
			return traces[i].StartTimeNs > traces[j].StartTimeNs
		}
		return traces[i].TraceID < traces[j].TraceID
	})
	path := aggregatePathRefs(traces)
	share := 0.0
	if n := len(s.snap.Traces); n > 0 {
		share = float64(path.TraceCount) / float64(n)
	}
	var refs []PathTraceRef
	for _, t := range traces {
		refs = append(refs, PathTraceRef{
			TraceID: t.TraceID, ServiceName: t.ServiceName, RootSpanName: t.RootSpanName,
			StartTimeNs: t.StartTimeNs, DurationMs: t.DurationMs, StatusCode: t.StatusCode,
			SpanCount: t.SpanCount, LLMCalls: uint64(len(t.LLMCalls)), ToolCalls: uint64(len(t.ToolCalls)),
			TotalTokens: t.TotalTokens, CostUSD: t.TotalCostUSD, EvalSummary: BuildTraceEvalSummary(t), OutputLabel: t.OutputLabel,
		})
	}
	if traceLimit > 0 && len(refs) > traceLimit {
		refs = refs[:traceLimit]
	}
	return &PathDetail{
		Path: path, ShareOfTraces: share,
		LLMCalls: AggregatePathLLMCalls(traces), ToolCalls: AggregatePathToolCalls(traces),
		Evals: AggregatePathEvals(traces), CodeContext: AggregatePathCodeContext(traces), Traces: refs,
	}, nil
}

func (s *GraphStore) graphLocked(serviceName *string, limitPaths int) ExecutionGraph {
	var traces []*ExtractedTrace
	if serviceName != nil && strings.TrimSpace(*serviceName) != "" {
		svc := strings.TrimSpace(*serviceName)
		for _, t := range s.snap.Traces {
			if t.ServiceName == svc {
				traces = append(traces, t)
			}
		}
		sort.Slice(traces, func(i, j int) bool {
			if traces[i].StartTimeNs != traces[j].StartTimeNs {
				return traces[i].StartTimeNs < traces[j].StartTimeNs
			}
			return traces[i].TraceID < traces[j].TraceID
		})
	} else {
		for _, t := range s.snap.Traces {
			traces = append(traces, t)
		}
	}
	g := AggregateTraces(traces, s.snap.Revision, s.snap.LastAmendedAtNs)
	if limitPaths > 0 && len(g.Paths) > limitPaths {
		g.Paths = g.Paths[:limitPaths]
	}
	return g
}

func (s *GraphStore) countsLocked() (int, int, int) {
	g := s.graphLocked(nil, 0)
	return len(g.Nodes), len(g.Edges), len(g.Paths)
}

func (s *GraphStore) flush() error {
	if s.path == "" {
		return nil
	}
	b, err := json.Marshal(s.snap)
	if err != nil {
		return err
	}
	return os.WriteFile(s.path, b, 0o644)
}

func nowNs() int64 { return time.Now().UnixNano() }
