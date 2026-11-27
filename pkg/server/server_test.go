package server

import (
	"bytes"
	"encoding/json"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

const (
	traceErr  = "0af7651916cd43dd8448eb211c80319c"
	traceSlow = "4bf92f3577b34da6a3ce929d0e0e4736"
)

func postJSON(t *testing.T, h http.Handler, path string, body any) (int, map[string]any) {
	t.Helper()
	var buf bytes.Buffer
	if body == nil {
		buf.WriteString("{}")
	} else {
		if err := json.NewEncoder(&buf).Encode(body); err != nil {
			t.Fatal(err)
		}
	}
	req := httptest.NewRequest(http.MethodPost, path, &buf)
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	raw, _ := io.ReadAll(rec.Body)
	var parsed map[string]any
	if len(bytes.TrimSpace(raw)) > 0 {
		if err := json.Unmarshal(raw, &parsed); err != nil {
			t.Fatalf("%s %d body %s", path, rec.Code, raw)
		}
	}
	return rec.Code, parsed
}

func strv(v any) string {
	s, _ := v.(string)
	return s
}

func numv(v any) float64 {
	switch n := v.(type) {
	case float64:
		return n
	case string:
		var f float64
		_, _ = json.Number(n).Float64()
		f, _ = json.Number(n).Float64()
		return f
	default:
		return 0
	}
}

func arr(v any) []any {
	a, _ := v.([]any)
	return a
}

func obj(v any) map[string]any {
	m, _ := v.(map[string]any)
	return m
}

func TestRouteTable(t *testing.T) {
	h := New().Handler()
	for _, route := range Routes {
		method, path, _ := strings.Cut(route, " ")
		var body io.Reader = strings.NewReader("{}")
		req := httptest.NewRequest(method, path, body)
		if method == http.MethodPost {
			req.Header.Set("Content-Type", "application/json")
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		msg := strv(map[string]any{})
		var parsed map[string]any
		_ = json.Unmarshal(rec.Body.Bytes(), &parsed)
		msg = strv(parsed["message"])
		if msg == "not found" || strings.Contains(msg, "unknown method") {
			t.Fatalf("%s -> %d %s", route, rec.Code, rec.Body.String())
		}
	}
}

func TestIngestSignalsAndGraph(t *testing.T) {
	h := New().Handler()
	now := uint64(time.Now().UnixNano())
	t0 := now - 10_000_000_000
	export := map[string]any{"resourceSpans": []any{map[string]any{
		"resource": map[string]any{"attributes": []any{kv("service.name", "support-agent")}},
		"scopeSpans": []any{map[string]any{
			"scope": map[string]any{"name": "agent", "version": "1.0"},
			"spans": []any{
				span(traceErr, "1111111111111111", "", "llm.chat", t0, t0+500_000_000, 2, "upstream 502", []any{
					kv("gen_ai.request.model", "openai/gpt-5-mini"),
					kv("overmind.output", "leaked sk-live-secret1234567890"),
				}),
				span(traceSlow, "2222222222222222", "", "agent.run", t0, t0+7_000_000_000, 1, "", []any{
					kv("gen_ai.request.model", "openai/gpt-5-mini"),
				}),
			},
		}},
	}}}
	if code, _ := postJSON(t, h, "/api/v1/traces", export); code != 200 {
		t.Fatal(code)
	}
	code, traces := postJSON(t, h, "/otel.trace.v1.TraceService/ListTraces", map[string]any{})
	if code != 200 || strv(traces["totalCount"]) != "2" {
		t.Fatalf("%d %+v", code, traces)
	}
	code, run := postJSON(t, h, "/otel.signals.v1.SignalService/RunSignals", map[string]any{})
	if code != 200 || strv(run["createdCount"]) != "3" {
		t.Fatalf("run %d %+v", code, run)
	}
	code, list := postJSON(t, h, "/otel.signals.v1.SignalService/ListSignalEvents", map[string]any{})
	if code != 200 || strv(list["totalCount"]) != "3" || strv(list["unseenCount"]) != "3" {
		t.Fatalf("%+v", list)
	}
	var secret map[string]any
	for _, ev := range arr(list["events"]) {
		if strv(obj(ev)["signalType"]) == "secret_leak" {
			secret = obj(ev)
		}
	}
	out := strv(obj(arr(obj(secret["details"])["evidence"])[0])["output"])
	if strings.Contains(out, "sk-live-secret1234567890") || !strings.Contains(out, "[REDACTED]") {
		t.Fatal(out)
	}
	code, insights := postJSON(t, h, "/otel.signals.v1.SignalService/GetSignalInsights", map[string]any{"days": 14})
	if code != 200 || strv(insights["totalEvents"]) != "3" || len(arr(insights["insights"])) != 3 {
		t.Fatalf("%+v", insights)
	}
	code, sub := postJSON(t, h, "/otel.signals.v1.SignalService/SetSignalSubscription", map[string]any{
		"serviceName": "", "signalType": "slow_trace", "enabled": false, "config": map[string]any{"threshold_ms": 2000},
	})
	if code != 200 || obj(sub["subscription"])["enabled"] == true {
		t.Fatalf("%+v", sub)
	}
	_, catalog := postJSON(t, h, "/otel.signals.v1.SignalService/ListSignalCatalog", map[string]any{})
	for _, item := range arr(catalog["items"]) {
		if strv(obj(item)["signalType"]) == "slow_trace" && obj(item)["enabled"] == true {
			t.Fatal("slow still enabled")
		}
	}
	first := strv(obj(arr(list["events"])[0])["id"])
	code, marked := postJSON(t, h, "/otel.signals.v1.SignalService/MarkSignalsSeen", map[string]any{"ids": []any{first}})
	if code != 200 || strv(marked["updatedCount"]) != "1" {
		t.Fatal(marked)
	}
	code, markedAll := postJSON(t, h, "/otel.signals.v1.SignalService/MarkSignalsSeen", map[string]any{"markAll": true})
	if code != 200 || strv(markedAll["updatedCount"]) != "2" {
		t.Fatal(markedAll)
	}
	_, after := postJSON(t, h, "/otel.signals.v1.SignalService/ListSignalEvents", map[string]any{"unseenOnly": true})
	if strv(after["totalCount"]) != "" && strv(after["totalCount"]) != "0" {
		t.Fatal(after)
	}
}

func TestCustomSignalCRUD(t *testing.T) {
	h := New().Handler()
	t0 := uint64(time.Now().UnixNano()) - 5_000_000_000
	export := map[string]any{"resourceSpans": []any{map[string]any{
		"resource": map[string]any{"attributes": []any{kv("service.name", "checkout-agent")}},
		"scopeSpans": []any{map[string]any{"scope": map[string]any{"name": "agent", "version": "1.0"}, "spans": []any{
			span(traceErr, "aaaa111111111111", "", "llm.chat", t0, t0+1_200_000_000, 1, "", []any{
				kv("gen_ai.operation.name", "chat"), kv("gen_ai.request.model", "openai/gpt-5-mini"),
				kv("overmind.output", "Sorry, I cannot process this refund."), kv("checkout.region", "eu-west"),
			}),
			span(traceSlow, "bbbb222222222222", "", "llm.chat", t0, t0+250_000_000, 1, "", []any{
				kv("gen_ai.operation.name", "chat"), kv("gen_ai.request.model", "openai/gpt-5-mini"),
				kv("overmind.output", "Order confirmed."), kv("checkout.region", "us-east"),
			}),
		}}},
	}}}
	if code, _ := postJSON(t, h, "/api/v1/traces", export); code != 200 {
		t.Fatal(code)
	}
	code, errBody := postJSON(t, h, "/otel.signals.v1.SignalService/CreateCustomSignal", map[string]any{
		"signalType": "errors", "title": "Reserved slug", "severity": "high",
		"spec": map[string]any{"scope": "span", "matchMode": "all", "conditions": []any{map[string]any{"field": "duration_ms", "op": "gt", "value": "100"}}},
	})
	if code != 400 || strv(errBody["code"]) != "invalid_argument" {
		t.Fatalf("%d %+v", code, errBody)
	}
	spec := map[string]any{
		"scope": "span", "matchMode": "all",
		"filters": map[string]any{"serviceName": "checkout-agent", "spanType": "llm"},
		"conditions": []any{
			map[string]any{"field": "output", "op": "regex", "value": "(?i)cannot process"},
			map[string]any{"field": "attr:checkout.region", "op": "eq", "value": "eu-west"},
		},
	}
	code, preview := postJSON(t, h, "/otel.signals.v1.SignalService/TestCustomSignal", map[string]any{
		"title": "EU refund refusal", "severity": "high", "windowDays": 30, "spec": spec,
	})
	if code != 200 || numv(preview["scannedGroups"]) != 2 || numv(preview["matchedGroups"]) != 1 || strv(obj(arr(preview["samples"])[0])["traceId"]) != traceErr {
		t.Fatalf("%d %+v", code, preview)
	}
	code, created := postJSON(t, h, "/otel.signals.v1.SignalService/CreateCustomSignal", map[string]any{
		"signalType": "eu_refund_refusal", "title": "EU refund refusal", "description": "Detects EU checkout refund refusals",
		"severity": "high", "remedy": "Escalate to EU support queue", "enabled": true, "spec": spec,
	})
	item := obj(created["item"])
	if code != 200 || strv(item["signalType"]) != "eu_refund_refusal" || item["isCustom"] != true || strv(item["category"]) != "custom" {
		t.Fatalf("%+v", created)
	}
	_, catalog := postJSON(t, h, "/otel.signals.v1.SignalService/ListSignalCatalog", map[string]any{})
	if len(arr(catalog["items"])) < 17 {
		t.Fatal(len(arr(catalog["items"])))
	}
	code, run := postJSON(t, h, "/otel.signals.v1.SignalService/RunSignals", map[string]any{})
	if code != 200 || strv(run["createdCount"]) != "1" {
		t.Fatalf("%+v", run)
	}
	_, events := postJSON(t, h, "/otel.signals.v1.SignalService/ListSignalEvents", map[string]any{"signalType": "eu_refund_refusal"})
	if strv(events["totalCount"]) != "1" || strv(obj(arr(events["events"])[0])["traceId"]) != traceErr {
		t.Fatal(events)
	}
	code, updated := postJSON(t, h, "/otel.signals.v1.SignalService/UpdateCustomSignal", map[string]any{
		"signalType": "eu_refund_refusal", "title": "US refund refusal", "description": "Checks US region instead",
		"severity": "medium", "remedy": "Review US policy", "enabled": true,
		"spec": map[string]any{"scope": "span", "filters": map[string]any{"serviceName": "checkout-agent"}, "matchMode": "all", "conditions": []any{
			map[string]any{"field": "attr:checkout.region", "op": "eq", "value": "us-east"},
			map[string]any{"field": "duration_ms", "op": "gte", "value": "200"},
		}},
	})
	if code != 200 || strv(obj(updated["item"])["title"]) != "US refund refusal" {
		t.Fatal(updated)
	}
	code, run2 := postJSON(t, h, "/otel.signals.v1.SignalService/RunSignals", map[string]any{})
	if code != 200 || strv(run2["createdCount"]) != "1" {
		t.Fatal(run2)
	}
	_, events2 := postJSON(t, h, "/otel.signals.v1.SignalService/ListSignalEvents", map[string]any{"signalType": "eu_refund_refusal"})
	if strv(events2["totalCount"]) != "1" || strv(obj(arr(events2["events"])[0])["traceId"]) != traceSlow {
		t.Fatal(events2)
	}
	code, deleted := postJSON(t, h, "/otel.signals.v1.SignalService/DeleteCustomSignal", map[string]any{"signalType": "eu_refund_refusal"})
	if code != 200 || deleted["deleted"] != true {
		t.Fatal(deleted)
	}
}

func TestGraphRPCs(t *testing.T) {
	h := New().Handler()
	t0 := uint64(time.Now().UnixNano()) - 10_000_000_000
	loopID := "11111111111111111111111111111111"
	linearID := "22222222222222222222222222222222"
	otherID := "33333333333333333333333333333333"
	export := map[string]any{"resourceSpans": []any{
		map[string]any{
			"resource": map[string]any{"attributes": []any{kv("service.name", "support-agent")}},
			"scopeSpans": []any{map[string]any{"scope": map[string]any{"name": "agent", "version": "1.0"}, "spans": []any{
				span(loopID, "0000000000000001", "", "agent.run", t0, t0+900_000_000, 1, "", []any{
					kv("overmind.span.type", "agent"), kv("code.filepath", "src/support.py"), kv("code.function", "handle_ticket"),
					kv("overmind.capability.id", "cap.support.triage"), map[string]any{"key": "overmind.score.helpfulness", "value": map[string]any{"doubleValue": 0.92}},
				}),
				span(loopID, "0000000000000002", "0000000000000001", "llm.chat", t0+50_000_000, t0+250_000_000, 1, "", []any{
					kv("gen_ai.operation.name", "chat"), kv("gen_ai.request.model", "openai/gpt-5-mini"),
					map[string]any{"key": "gen_ai.usage.input_tokens", "value": map[string]any{"intValue": "200"}},
					map[string]any{"key": "gen_ai.usage.output_tokens", "value": map[string]any{"intValue": "50"}},
					map[string]any{"key": "gen_ai.usage.total_tokens", "value": map[string]any{"intValue": "250"}},
					map[string]any{"key": "overmind.cost", "value": map[string]any{"doubleValue": 0.002}},
				}),
				span(loopID, "0000000000000003", "0000000000000001", "execute_tool", t0+260_000_000, t0+460_000_000, 1, "", []any{
					kv("gen_ai.tool.name", "search_kb"), kv("code.filepath", "src/tools/kb.py"),
				}),
				span(loopID, "0000000000000004", "0000000000000001", "llm.chat", t0+480_000_000, t0+800_000_000, 1, "", []any{
					kv("gen_ai.operation.name", "chat"), kv("gen_ai.request.model", "openai/gpt-5-mini"),
					map[string]any{"key": "gen_ai.usage.input_tokens", "value": map[string]any{"intValue": "300"}},
					map[string]any{"key": "gen_ai.usage.output_tokens", "value": map[string]any{"intValue": "100"}},
					map[string]any{"key": "gen_ai.usage.total_tokens", "value": map[string]any{"intValue": "400"}},
					map[string]any{"key": "overmind.cost", "value": map[string]any{"doubleValue": 0.003}},
					kv("overmind.output.label", "stop"),
				}),
				span(linearID, "0000000000000011", "", "agent.run", t0+1_000_000_000, t0+1_400_000_000, 1, "", []any{kv("overmind.span.type", "agent")}),
				span(linearID, "0000000000000012", "0000000000000011", "llm.chat", t0+1_050_000_000, t0+1_350_000_000, 1, "", []any{
					kv("gen_ai.operation.name", "chat"), kv("gen_ai.request.model", "openai/gpt-5-mini"), kv("overmind.output.label", "stop"),
				}),
			}}},
		},
		map[string]any{
			"resource": map[string]any{"attributes": []any{kv("service.name", "billing-agent")}},
			"scopeSpans": []any{map[string]any{"scope": map[string]any{"name": "billing", "version": "1.0"}, "spans": []any{
				span(otherID, "0000000000000021", "", "billing.run", t0+2_000_000_000, t0+2_200_000_000, 1, "", []any{kv("overmind.output.label", "done")}),
			}}},
		},
	}}
	if code, _ := postJSON(t, h, "/v1/traces", export); code != 200 {
		t.Fatal(code)
	}
	code, rebuild := postJSON(t, h, "/otel.graph.v1.GraphService/RebuildGraph", map[string]any{})
	if code != 200 || strv(rebuild["scannedTraces"]) != "3" || strv(rebuild["amendedTraces"]) != "3" || strv(rebuild["totalPaths"]) != "3" || strv(rebuild["revision"]) != "1" {
		t.Fatalf("%+v", rebuild)
	}
	_, g := postJSON(t, h, "/otel.graph.v1.GraphService/GetGraph", map[string]any{})
	if len(arr(g["paths"])) != 3 || strv(obj(g["context"])["totalTraces"]) != "3" {
		t.Fatalf("paths %d ctx %+v", len(arr(g["paths"])), g["context"])
	}
	var llm map[string]any
	for _, n := range arr(g["nodes"]) {
		if strv(obj(n)["nodeId"]) == "llm:llm.chat" {
			llm = obj(n)
		}
	}
	if strv(llm["traceCount"]) != "2" || strv(llm["spanCount"]) != "3" {
		t.Fatal(llm)
	}
	loopEdge := false
	for _, e := range arr(g["edges"]) {
		ed := obj(e)
		if strv(ed["fromNodeId"]) == "tool:search_kb" && strv(ed["toNodeId"]) == "llm:llm.chat" && ed["isLoop"] == true {
			loopEdge = true
		}
	}
	if !loopEdge {
		t.Fatal("missing loop edge")
	}
	_, filtered := postJSON(t, h, "/otel.graph.v1.GraphService/ListPaths", map[string]any{"serviceName": "support-agent", "nodeId": "tool:search_kb"})
	if len(arr(filtered["paths"])) != 1 {
		t.Fatal(filtered)
	}
	pathID := strv(obj(arr(filtered["paths"])[0])["pathId"])
	_, detail := postJSON(t, h, "/otel.graph.v1.GraphService/GetPathDetail", map[string]any{"pathId": pathID, "traceLimit": 10})
	path := obj(detail["path"])
	if path["hasLoops"] != true || numv(path["loopCount"]) != 1 || math.Abs(numv(path["avgEvalScore"])-0.92) > 1e-6 {
		t.Fatalf("%+v", path)
	}
	if math.Abs(numv(detail["shareOfTraces"])-1.0/3.0) > 1e-6 {
		t.Fatal(detail["shareOfTraces"])
	}
	if strv(obj(arr(detail["llmCalls"])[0])["callCount"]) != "2" || strv(obj(arr(detail["llmCalls"])[0])["model"]) != "openai/gpt-5-mini" {
		t.Fatal(detail["llmCalls"])
	}
	if strv(obj(arr(detail["toolCalls"])[0])["toolName"]) != "search_kb" || strv(obj(arr(detail["evals"])[0])["name"]) != "helpfulness" {
		t.Fatal(detail)
	}
	if strv(obj(arr(detail["traces"])[0])["traceId"]) != loopID {
		t.Fatal(detail["traces"])
	}
	code, missing := postJSON(t, h, "/otel.graph.v1.GraphService/GetPathDetail", map[string]any{"pathId": "nonexistent-path"})
	if code != 404 || strv(missing["code"]) != "not_found" {
		t.Fatal(code, missing)
	}
}

func TestHealthzAndStatic(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "index.html"), []byte("<!doctype html><html><title>overmind</title></html>"), 0o644); err != nil {
		t.Fatal(err)
	}
	app := New()
	app.StaticDir = dir
	h := app.Handler()
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), `"status":"ok"`) && !strings.Contains(rec.Body.String(), `"status": "ok"`) {
		t.Fatal(rec.Body.String())
	}
	for _, path := range []string{"/", "/traces", "/graph"} {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
		if rec.Code != 200 || !strings.Contains(rec.Body.String(), "<title>overmind</title>") {
			t.Fatalf("%s %d %s", path, rec.Code, rec.Body.String())
		}
	}
	code, traces := postJSON(t, h, "/otel.trace.v1.TraceService/ListTraces", map[string]any{})
	if code != 200 || (strv(traces["totalCount"]) != "" && strv(traces["totalCount"]) != "0") {
		t.Fatal(traces)
	}
}

func kv(key, value string) map[string]any {
	return map[string]any{"key": key, "value": map[string]any{"stringValue": value}}
}

func span(trace, id, parent, name string, start, end uint64, status int, msg string, attrs []any) map[string]any {
	s := map[string]any{
		"traceId": trace, "spanId": id, "name": name, "kind": 1,
		"startTimeUnixNano": strconv.FormatUint(start, 10),
		"endTimeUnixNano":   strconv.FormatUint(end, 10),
		"status":            map[string]any{"code": status, "message": msg},
		"attributes":        attrs,
	}
	if parent != "" {
		s["parentSpanId"] = parent
	}
	return s
}
