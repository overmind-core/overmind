package evals

import (
	"encoding/json"
	"fmt"
	"math"
	"os"
	"strings"
	"time"
	"unicode/utf8"
)

const (
	OpenRouterURL         = "https://openrouter.ai/api/v1/chat/completions"
	DefaultEvalModel      = "openai/gpt-5-mini"
	DefaultEvalInterval   = 60 * time.Second
	DefaultEvalMaxPerTick = 2
	InitialDelay          = 10 * time.Second
	RequestTimeout        = 15 * time.Second
	MaxTrackedTraces      = 10_000
	MaxTextChars          = 1_000
	MaxReasonChars        = 240
	minInterval           = 5 * time.Second
)

type Config struct {
	APIKey     string
	Model      string
	Interval   time.Duration
	MaxPerTick int
}

func ConfigFromEnv() *Config {
	if v, ok := os.LookupEnv("EVALS_ENABLED"); ok {
		low := strings.ToLower(strings.TrimSpace(v))
		if low == "0" || low == "false" || low == "off" || low == "no" {
			return nil
		}
	}
	key := strings.TrimSpace(os.Getenv("OPENROUTER_API_KEY"))
	if key == "" {
		key = strings.TrimSpace(os.Getenv("OVERMIND_OPENROUTER_API_KEY"))
	}
	if key == "" {
		return nil
	}
	model := strings.TrimSpace(os.Getenv("EVALS_MODEL"))
	if model == "" {
		model = DefaultEvalModel
	}
	interval := DefaultEvalInterval
	if raw := strings.TrimSpace(os.Getenv("EVALS_INTERVAL_SECS")); raw != "" {
		var secs int
		if _, err := fmt.Sscan(raw, &secs); err == nil && secs >= 0 {
			interval = time.Duration(secs) * time.Second
		}
	}
	if interval < minInterval {
		interval = minInterval
	}
	maxPer := DefaultEvalMaxPerTick
	if raw := strings.TrimSpace(os.Getenv("EVALS_MAX_PER_TICK")); raw != "" {
		var n int
		if _, err := fmt.Sscan(raw, &n); err == nil {
			maxPer = n
		}
	}
	if maxPer < 1 {
		maxPer = 1
	}
	if maxPer > 20 {
		maxPer = 20
	}
	return &Config{APIKey: key, Model: model, Interval: interval, MaxPerTick: maxPer}
}

type Verdict struct {
	Score  float64
	Reason string
}

func ParseVerdict(raw string) (Verdict, error) {
	trimmed := strings.TrimSpace(raw)
	stripped := trimmed
	if rest, ok := strings.CutPrefix(trimmed, "```json"); ok {
		if body, ok := strings.CutSuffix(rest, "```"); ok {
			stripped = strings.TrimSpace(body)
		}
	} else if rest, ok := strings.CutPrefix(trimmed, "```"); ok {
		if body, ok := strings.CutSuffix(rest, "```"); ok {
			stripped = strings.TrimSpace(body)
		}
	}
	var payload map[string]json.RawMessage
	if err := json.Unmarshal([]byte(stripped), &payload); err != nil {
		return Verdict{}, fmt.Errorf("invalid verdict json: %s", err)
	}
	scoreRaw, ok := payload["score"]
	if !ok {
		return Verdict{}, fmt.Errorf("invalid verdict json: missing field `score`")
	}
	reasonRaw, ok := payload["reason"]
	if !ok {
		return Verdict{}, fmt.Errorf("invalid verdict json: missing field `reason`")
	}
	var score float64
	if err := json.Unmarshal(scoreRaw, &score); err != nil {
		return Verdict{}, fmt.Errorf("invalid verdict json: %s", err)
	}
	var reason string
	if err := json.Unmarshal(reasonRaw, &reason); err != nil {
		return Verdict{}, fmt.Errorf("invalid verdict json: %s", err)
	}
	if math.IsNaN(score) || math.IsInf(score, 0) {
		return Verdict{}, fmt.Errorf("non-finite score")
	}
	if score < 0 {
		score = 0
	}
	if score > 1 {
		score = 1
	}
	return Verdict{Score: score, Reason: Truncate(strings.TrimSpace(reason), MaxReasonChars)}, nil
}

func Truncate(s string, maxChars int) string {
	if utf8.RuneCountInString(s) <= maxChars {
		return s
	}
	runes := []rune(s)
	return string(runes[:maxChars]) + "..."
}

type BoundedTraceSet struct {
	cap   int
	set   map[string]struct{}
	order []string
}

func NewBoundedTraceSet(cap int) *BoundedTraceSet {
	if cap < 1 {
		cap = 1
	}
	return &BoundedTraceSet{cap: cap, set: map[string]struct{}{}}
}

func (s *BoundedTraceSet) Contains(traceID string) bool {
	_, ok := s.set[traceID]
	return ok
}

func (s *BoundedTraceSet) Insert(traceID string) {
	if _, ok := s.set[traceID]; ok {
		return
	}
	if len(s.order) >= s.cap {
		oldest := s.order[0]
		s.order = s.order[1:]
		delete(s.set, oldest)
	}
	s.set[traceID] = struct{}{}
	s.order = append(s.order, traceID)
}
