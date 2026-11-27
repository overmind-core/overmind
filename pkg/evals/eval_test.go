package evals

import (
	"math"
	"testing"
)

func TestParsesPlainAndFencedVerdict(t *testing.T) {
	v1, err := ParseVerdict(`{"score": 0.87, "reason": "Clear answer."}`)
	if err != nil {
		t.Fatal(err)
	}
	if math.Abs(v1.Score-0.87) >= 1e-9 || v1.Reason != "Clear answer." {
		t.Fatalf("%+v", v1)
	}
	v2, err := ParseVerdict("```json\n{\"score\": 1.5, \"reason\": \"Clamped.\"}\n```")
	if err != nil {
		t.Fatal(err)
	}
	if v2.Score != 1 || v2.Reason != "Clamped." {
		t.Fatalf("%+v", v2)
	}
}

func TestBoundedTraceSetEvictsOldest(t *testing.T) {
	s := NewBoundedTraceSet(2)
	s.Insert("t1")
	s.Insert("t2")
	if !s.Contains("t1") || !s.Contains("t2") {
		t.Fatal("missing")
	}
	s.Insert("t3")
	if s.Contains("t1") || !s.Contains("t2") || !s.Contains("t3") {
		t.Fatal("evict")
	}
}

func TestConfigFromEnv(t *testing.T) {
	t.Setenv("EVALS_ENABLED", "1")
	t.Setenv("OPENROUTER_API_KEY", "")
	t.Setenv("OVERMIND_OPENROUTER_API_KEY", "sk-test")
	t.Setenv("EVALS_MODEL", "")
	t.Setenv("EVALS_INTERVAL_SECS", "1")
	t.Setenv("EVALS_MAX_PER_TICK", "99")
	cfg := ConfigFromEnv()
	if cfg == nil || cfg.Model != DefaultEvalModel || cfg.Interval != minInterval || cfg.MaxPerTick != 20 || cfg.APIKey != "sk-test" {
		t.Fatalf("%+v", cfg)
	}
	t.Setenv("EVALS_ENABLED", "off")
	if ConfigFromEnv() != nil {
		t.Fatal("disabled")
	}
}
