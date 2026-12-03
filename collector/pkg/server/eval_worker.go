package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"time"

	"github.com/overmind/tracing/evals"
	"github.com/overmind/tracing/tracetypes"
)

func RunEvalWorker(store interface {
	RecentSpans(int64, int) ([]tracetypes.SpanRecord, error)
	AppendScoreEvent(string, string, int64, int64, map[string]any)
}) {
	cfg := evals.ConfigFromEnv()
	if cfg == nil {
		return
	}
	client := &http.Client{Timeout: evals.RequestTimeout}
	seen := evals.NewBoundedTraceSet(evals.MaxTrackedTraces)
	time.Sleep(evals.InitialDelay)
	ticker := time.NewTicker(cfg.Interval)
	defer ticker.Stop()
	for range ticker.C {
		since := time.Now().Add(-30 * 24 * time.Hour).UnixMilli()
		spans, err := store.RecentSpans(since, 2000)
		if err != nil {
			continue
		}
		n := 0
		for _, sp := range spans {
			if n >= cfg.MaxPerTick {
				break
			}
			if seen.Contains(sp.TraceID) {
				continue
			}
			in, out, ok := spanText(&sp)
			if !ok {
				continue
			}
			seen.Insert(sp.TraceID)
			n++
			verdict, err := judge(client, cfg, in, out)
			if err != nil {
				continue
			}
			now := time.Now().UnixMilli()
			store.AppendScoreEvent(sp.TraceID, sp.SpanID, now*1_000_000, now, map[string]any{
				"score.name": "auto_quality", "score.value": verdict.Score,
				"score.reason": verdict.Reason, "score.model": cfg.Model,
			})
		}
	}
}

func spanText(sp *tracetypes.SpanRecord) (string, string, bool) {
	if sp.Attributes == nil {
		return "", "", false
	}
	in := textAttr(sp.Attributes["overmind.input"])
	if in == "" {
		in = textAttr(sp.Attributes["gen_ai.input.messages"])
	}
	out := textAttr(sp.Attributes["overmind.output"])
	if out == "" {
		out = textAttr(sp.Attributes["gen_ai.output.messages"])
	}
	if in == "" || out == "" {
		return "", "", false
	}
	return evals.Truncate(in, evals.MaxTextChars), evals.Truncate(out, evals.MaxTextChars), true
}

func textAttr(v any) string {
	switch t := v.(type) {
	case string:
		return t
	case nil:
		return ""
	default:
		b, err := json.Marshal(t)
		if err != nil || string(b) == "[]" || string(b) == "{}" {
			return ""
		}
		return string(b)
	}
}

func judge(client *http.Client, cfg *evals.Config, input, output string) (evals.Verdict, error) {
	payload := map[string]any{
		"model": cfg.Model, "response_format": map[string]any{"type": "json_object"}, "max_tokens": 300,
		"messages": []any{
			map[string]any{"role": "system", "content": "You are a strict trace quality evaluator. Return ONLY valid JSON: {\"score\": <number from 0.0 to 1.0>, \"reason\": \"<concise 1-sentence reason>\"}."},
			map[string]any{"role": "user", "content": fmt.Sprintf("Input:\n%s\n\nOutput:\n%s", input, output)},
		},
	}
	body, _ := json.Marshal(payload)
	req, err := http.NewRequest(http.MethodPost, evals.OpenRouterURL, bytes.NewReader(body))
	if err != nil {
		return evals.Verdict{}, err
	}
	req.Header.Set("Authorization", "Bearer "+cfg.APIKey)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("HTTP-Referer", "https://overmind.dev")
	req.Header.Set("X-Title", "Overmind OTel Eval Worker")
	resp, err := client.Do(req)
	if err != nil {
		return evals.Verdict{}, err
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode >= 300 {
		return evals.Verdict{}, fmt.Errorf("openrouter status %d", resp.StatusCode)
	}
	var parsed struct {
		Choices []struct {
			Message struct {
				Content string `json:"content"`
			} `json:"message"`
		} `json:"choices"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return evals.Verdict{}, err
	}
	if len(parsed.Choices) == 0 || parsed.Choices[0].Message.Content == "" {
		return evals.Verdict{}, fmt.Errorf("missing completion content")
	}
	return evals.ParseVerdict(parsed.Choices[0].Message.Content)
}
