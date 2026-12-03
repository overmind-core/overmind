package server

import (
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/overmind/tracing/graph"
	"github.com/overmind/tracing/otel"
	"github.com/overmind/tracing/signals"
	"github.com/overmind/tracing/tracetypes"
)

const (
	maxBody          = 32 * 1024 * 1024
	defaultProjectID = "default"
)

// Routes is the public table the React UI and the Rust server tests call.
var Routes = []string{
	"GET /healthz",
	"POST /api/v1/traces", "POST /v1/traces",
	"POST /api/v1/metrics", "POST /v1/metrics",
	"POST /api/v1/logs", "POST /v1/logs",
	"POST /otel.trace.v1.TraceService/ListTraces",
	"POST /otel.trace.v1.TraceService/GetTrace",
	"POST /otel.trace.v1.TraceService/ListServices",
	"POST /otel.trace.v1.TraceService/ListModels",
	"POST /otel.trace.v1.TraceService/ListMetrics",
	"POST /otel.trace.v1.TraceService/ListEvents",
	"POST /otel.trace.v1.TraceService/ListLogs",
	"POST /otel.trace.v1.TraceService/GetTelemetryMetrics",
	"POST /otel.trace.v1.TraceService/QueryMetrics",
	"POST /otel.signals.v1.SignalService/ListSignalEvents",
	"POST /otel.signals.v1.SignalService/GetSignalInsights",
	"POST /otel.signals.v1.SignalService/ListSignalCatalog",
	"POST /otel.signals.v1.SignalService/SetSignalSubscription",
	"POST /otel.signals.v1.SignalService/MarkSignalsSeen",
	"POST /otel.signals.v1.SignalService/RunSignals",
	"POST /otel.signals.v1.SignalService/CreateCustomSignal",
	"POST /otel.signals.v1.SignalService/UpdateCustomSignal",
	"POST /otel.signals.v1.SignalService/DeleteCustomSignal",
	"POST /otel.signals.v1.SignalService/TestCustomSignal",
	"POST /otel.graph.v1.GraphService/GetGraph",
	"POST /otel.graph.v1.GraphService/ListPaths",
	"POST /otel.graph.v1.GraphService/GetPathDetail",
	"POST /otel.graph.v1.GraphService/RebuildGraph",
	"GET /api/controlplane/auth/me",
	"GET /api/controlplane/projects",
}

type App struct {
	Store     *otel.Store
	Signals   *signals.Store
	Runner    *signals.Runner
	Graph     *graph.GraphStore
	Builder   *graph.GraphBuilder
	StaticDir string
}

func New() *App {
	store := otel.NewStore()
	gs, _ := graph.OpenInMemory()
	if dir := os.Getenv("DATA_DIR"); dir != "" {
		_ = os.MkdirAll(dir, 0o755)
		store = otel.OpenStore(filepath.Join(dir, "otel.json"))
		gs, _ = graph.Open(filepath.Join(dir, "graph.json"))
	}
	sig := signals.InMemory()
	return &App{
		Store: store, Signals: sig,
		Runner:  signals.NewRunner(store, sig),
		Graph:   gs,
		Builder: graph.NewGraphBuilder(store, gs, 30),
	}
}

func (a *App) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/", a.route)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Access-Control-Allow-Origin", "*")
		w.Header().Set("Access-Control-Allow-Headers", "*")
		w.Header().Set("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		mux.ServeHTTP(w, r)
	})
}

func (a *App) route(w http.ResponseWriter, r *http.Request) {
	path := r.URL.Path
	switch {
	case r.Method == http.MethodGet && path == "/healthz":
		writeJSON(w, http.StatusOK, map[string]any{"status": "ok"})
	case r.Method == http.MethodPost && (path == "/api/v1/traces" || path == "/v1/traces"):
		a.ingest(w, r, "traces")
	case r.Method == http.MethodPost && (path == "/api/v1/metrics" || path == "/v1/metrics"):
		a.ingest(w, r, "metrics")
	case r.Method == http.MethodPost && (path == "/api/v1/logs" || path == "/v1/logs"):
		a.ingest(w, r, "logs")
	case r.Method == http.MethodPost && strings.HasPrefix(path, "/otel.trace.v1.TraceService/"):
		a.traceRPC(w, r, strings.TrimPrefix(path, "/otel.trace.v1.TraceService/"))
	case r.Method == http.MethodPost && strings.HasPrefix(path, "/otel.signals.v1.SignalService/"):
		a.signalRPC(w, r, strings.TrimPrefix(path, "/otel.signals.v1.SignalService/"))
	case r.Method == http.MethodPost && strings.HasPrefix(path, "/otel.graph.v1.GraphService/"):
		a.graphRPC(w, r, strings.TrimPrefix(path, "/otel.graph.v1.GraphService/"))
	case strings.HasPrefix(path, "/api/controlplane/"):
		a.controlPlane(w, r, strings.TrimPrefix(path, "/api/controlplane"))
	default:
		if r.Method == http.MethodGet && a.serveStatic(w, r) {
			return
		}
		writeErr(w, http.StatusNotFound, "unimplemented", "not found")
	}
}

func (a *App) ingest(w http.ResponseWriter, r *http.Request, kind string) {
	format, ok := otel.FormatFromContentType(r.Header.Get("Content-Type"), []string{otel.IngestProtoType})
	if !ok {
		http.Error(w, "content-type must be application/x-protobuf or application/json", http.StatusUnsupportedMediaType)
		return
	}
	body, err := readBody(r)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}
	body, err = otel.Decompress(r.Header.Get("Content-Encoding"), body)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}
	if format == otel.FormatProto {
		http.Error(w, "protobuf OTLP decode is not available in this build; send application/json", http.StatusUnsupportedMediaType)
		return
	}
	spans, metrics, logs, err := otel.IngestJSON(kind, body, otel.NowMS())
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}
	a.Store.AddSpans(spans)
	a.Store.AddMetrics(metrics)
	a.Store.AddLogs(logs)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write([]byte("{}"))
}

func (a *App) serveStatic(w http.ResponseWriter, r *http.Request) bool {
	dir := a.StaticDir
	if dir == "" || !isDir(dir) {
		return false
	}
	clean := filepath.Clean("/" + r.URL.Path)
	target := filepath.Join(dir, clean)
	if info, err := os.Stat(target); err == nil && !info.IsDir() {
		http.ServeFile(w, r, target)
		return true
	}
	index := filepath.Join(dir, "index.html")
	if _, err := os.Stat(index); err != nil {
		return false
	}
	http.ServeFile(w, r, index)
	return true
}

func isDir(p string) bool {
	info, err := os.Stat(p)
	return err == nil && info.IsDir()
}

func readBody(r *http.Request) ([]byte, error) {
	defer r.Body.Close()
	return io.ReadAll(io.LimitReader(r.Body, maxBody+1))
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	enc := json.NewEncoder(w)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(v)
}

func writeErr(w http.ResponseWriter, status int, code, msg string) {
	writeJSON(w, status, map[string]any{"code": code, "message": msg})
}

type doc map[string]any

func (d doc) put(k string, v any) {
	if v == nil {
		return
	}
	switch t := v.(type) {
	case string:
		if t == "" {
			return
		}
	case bool:
		if !t {
			return
		}
	case int:
		if t == 0 {
			return
		}
	case int32:
		if t == 0 {
			return
		}
	case int64:
		if t == 0 {
			return
		}
	case uint32:
		if t == 0 {
			return
		}
	case uint64:
		if t == 0 {
			return
		}
	case float64:
		if t == 0 {
			return
		}
	case []any:
		if len(t) == 0 {
			return
		}
	case doc:
		if len(t) == 0 {
			return
		}
	case map[string]any:
		if len(t) == 0 {
			return
		}
	}
	d[k] = v
}

func s64(n int64) string   { return strconv.FormatInt(n, 10) }
func u64s(n uint64) string { return strconv.FormatUint(n, 10) }

func decode(r *http.Request) (map[string]any, error) {
	b, err := readBody(r)
	if err != nil {
		return nil, err
	}
	if len(b) == 0 || strings.TrimSpace(string(b)) == "" || string(b) == "{}" {
		return map[string]any{}, nil
	}
	var m map[string]any
	if err := json.Unmarshal(b, &m); err != nil {
		return nil, err
	}
	if m == nil {
		m = map[string]any{}
	}
	return m, nil
}

func str(m map[string]any, k string) string {
	v, _ := m[k].(string)
	return strings.TrimSpace(v)
}

func strs(m map[string]any, k string) []string {
	var out []string
	for _, item := range asArr(m[k]) {
		if s, ok := item.(string); ok && strings.TrimSpace(s) != "" {
			out = append(out, s)
		}
	}
	return out
}

func asArr(v any) []any {
	a, _ := v.([]any)
	return a
}

func asObj(v any) map[string]any {
	m, _ := v.(map[string]any)
	return m
}

func i64opt(m map[string]any, k string) *int64 {
	v, ok := m[k]
	if !ok || v == nil {
		return nil
	}
	n, ok := tracetypes.AsI64(v)
	if !ok {
		return nil
	}
	return &n
}

func f64opt(m map[string]any, k string) *float64 {
	v, ok := m[k]
	if !ok || v == nil {
		return nil
	}
	n, ok := tracetypes.AsF64(v)
	if !ok {
		return nil
	}
	return &n
}

func i32opt(m map[string]any, k string) *int32 {
	n := i64opt(m, k)
	if n == nil {
		return nil
	}
	v := int32(*n)
	return &v
}

func boolopt(m map[string]any, k string) (bool, bool) {
	v, ok := m[k]
	if !ok {
		return false, false
	}
	b, ok := v.(bool)
	return b, ok
}

func page(m map[string]any) (offset, limit int, err error) {
	size := int(num(m["pageSize"]))
	switch {
	case size == 0:
		limit = 50
	case size >= 1 && size <= 500:
		limit = size
	default:
		return 0, 0, errPage
	}
	token := str(m, "pageToken")
	if token == "" {
		return 0, limit, nil
	}
	n, conv := strconv.Atoi(token)
	if conv != nil || n < 0 {
		return 0, 0, errToken
	}
	return n, limit, nil
}

var errPage = &httpError{400, "invalid_argument", "page_size must be between 1 and 500"}
var errToken = &httpError{400, "invalid_argument", "invalid page_token"}

type httpError struct {
	status    int
	code, msg string
}

func (e *httpError) Error() string { return e.msg }

func num(v any) float64 {
	f, _ := tracetypes.AsF64(v)
	return f
}

func orderField(v any) int {
	switch t := v.(type) {
	case string:
		switch t {
		case "ORDER_FIELD_DURATION":
			return 2
		case "ORDER_FIELD_NAME":
			return 3
		case "ORDER_FIELD_STATUS_CODE":
			return 4
		case "ORDER_FIELD_SERVICE_NAME":
			return 5
		case "ORDER_FIELD_TOTAL_TOKENS":
			return 6
		case "ORDER_FIELD_TOTAL_COST":
			return 7
		case "ORDER_FIELD_MODEL":
			return 8
		default:
			return 1
		}
	default:
		return int(num(v))
	}
}

func rfc3339(ms int64) string {
	if ms <= 0 {
		return ""
	}
	return time.UnixMilli(ms).UTC().Format(time.RFC3339Nano)
}
