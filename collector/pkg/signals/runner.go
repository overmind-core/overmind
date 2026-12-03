package signals

import (
	"crypto/sha256"
	"encoding/hex"
	"strings"
	"time"

	"github.com/overmind/tracing/tracetypes"
)

const (
	DefaultWindowDays int64 = 30
	DefaultSpanLimit        = 20_000
	msPerDay          int64 = 24 * 60 * 60 * 1000
)

type Runner struct {
	source    tracetypes.SpanSource
	store     *Store
	rules     []Rule
	windowMs  int64
	spanLimit int
}

func NewRunner(source tracetypes.SpanSource, store *Store) *Runner {
	return &Runner{source: source, store: store, rules: BuiltinRules(), windowMs: DefaultWindowDays * msPerDay, spanLimit: DefaultSpanLimit}
}

func (r *Runner) RunOnce() (int, error) {
	since := time.Now().UnixMilli() - r.windowMs
	spans, err := r.source.RecentSpans(since, r.spanLimit)
	if err != nil || len(spans) == 0 {
		return 0, err
	}
	subs, err := r.store.ListSubscriptions(nil)
	if err != nil {
		return 0, err
	}
	subMap := map[[2]string]Subscription{}
	for _, s := range subs {
		subMap[[2]string{s.ServiceName, s.SignalType}] = s
	}
	customs, err := r.store.ListCustom()
	if err != nil {
		return 0, err
	}
	var compiled []*CompiledSignal
	for _, def := range customs {
		c, err := Compile(def)
		if err == nil {
			compiled = append(compiled, c)
		}
	}
	type gk struct{ service, group string }
	groups := map[gk][]*tracetypes.SpanRecord{}
	var keys []gk
	for i := range spans {
		span := &spans[i]
		k := gk{span.ServiceName, tracetypes.GroupKey(span)}
		if _, ok := groups[k]; !ok {
			keys = append(keys, k)
		}
		groups[k] = append(groups[k], span)
	}
	created := 0
	for _, k := range keys {
		group := groups[k]
		occurred := latestMs(group)
		date := UTCDate(occurred)
		var conv *string
		if rest, ok := strings.CutPrefix(k.group, "conversation:"); ok {
			conv = &rest
		}
		for _, rule := range r.rules {
			item := rule.CatalogItem()
			enabled, params := resolve(item, k.service, subMap)
			if !enabled {
				continue
			}
			hit := rule.Evaluate(&RuleContext{ServiceName: k.service, GroupKey: k.group, Spans: group, Params: params})
			if hit == nil {
				continue
			}
			ok, err := r.persist(item, k.service, k.group, date, occurred, conv, group, hit)
			if err != nil {
				return created, err
			}
			if ok {
				created++
			}
		}
		for _, custom := range compiled {
			item := custom.Def.ToCatalogItem()
			enabled, params := resolve(item, k.service, subMap)
			if !enabled {
				continue
			}
			hit := custom.Evaluate(&RuleContext{ServiceName: k.service, GroupKey: k.group, Spans: group, Params: params})
			if hit == nil {
				continue
			}
			ok, err := r.persist(item, k.service, k.group, date, occurred, conv, group, hit)
			if err != nil {
				return created, err
			}
			if ok {
				created++
			}
		}
	}
	return created, nil
}

func (r *Runner) persist(item CatalogItem, service, gkey, date string, occurred int64, conv *string, group []*tracetypes.SpanRecord, hit *RuleHit) (bool, error) {
	dedupe := sha256Hex(service + ":" + item.SignalType + ":" + gkey + ":" + date)
	id := "sig_" + dedupe[:24]
	traceID := ""
	if len(hit.Details.TraceIDs) > 0 {
		traceID = hit.Details.TraceIDs[0]
	} else if len(group) > 0 {
		traceID = group[0].TraceID
	}
	return r.store.InsertEvent(&Event{
		ID: id, SignalType: item.SignalType, Severity: item.Severity, ServiceName: service,
		Message: hit.Message, Details: hit.Details, TraceID: traceID, ConversationID: conv,
		DedupeKey: dedupe, OccurredAtMs: occurred,
	})
}

func (r *Runner) TestCustom(def *SignalDef, windowDays uint32) (TestResult, error) {
	compiled, err := Compile(*def)
	if err != nil {
		return TestResult{}, err
	}
	days := int64(windowDays)
	if days == 0 {
		days = DefaultWindowDays
	}
	if days < 1 {
		days = 1
	}
	if days > 365 {
		days = 365
	}
	since := time.Now().UnixMilli() - days*msPerDay
	spans, err := r.source.RecentSpans(since, r.spanLimit)
	if err != nil {
		return TestResult{}, err
	}
	type gk struct{ service, group string }
	groups := map[gk][]*tracetypes.SpanRecord{}
	var keys []gk
	for i := range spans {
		span := &spans[i]
		k := gk{span.ServiceName, tracetypes.GroupKey(span)}
		if _, ok := groups[k]; !ok {
			keys = append(keys, k)
		}
		groups[k] = append(groups[k], span)
	}
	var samples []SampleMatch
	for _, k := range keys {
		group := groups[k]
		hit := compiled.Evaluate(&RuleContext{ServiceName: k.service, GroupKey: k.group, Spans: group, Params: map[string]any{}})
		if hit == nil {
			continue
		}
		occurred := latestMs(group)
		traceID := ""
		if len(hit.Details.TraceIDs) > 0 {
			traceID = hit.Details.TraceIDs[0]
		} else if len(group) > 0 {
			traceID = group[0].TraceID
		}
		samples = append(samples, SampleMatch{
			TraceID: traceID, ServiceName: k.service, Summary: hit.Message, Why: hit.Details.Why,
			EvidenceCount: len(hit.Details.SpanIDs), OccurredAtNs: occurred * 1_000_000,
		})
	}
	matched := len(samples)
	if len(samples) > 10 {
		samples = samples[:10]
	}
	if samples == nil {
		samples = []SampleMatch{}
	}
	return TestResult{MatchedGroups: matched, ScannedGroups: len(keys), Samples: samples}, nil
}

// EffectiveConfig applies a service subscription, else the global one, else catalog defaults.
func EffectiveConfig(item CatalogItem, service string, subs []Subscription) (bool, map[string]any) {
	subMap := map[[2]string]Subscription{}
	for _, s := range subs {
		subMap[[2]string{s.ServiceName, s.SignalType}] = s
	}
	return resolve(item, service, subMap)
}

func resolve(item CatalogItem, service string, subs map[[2]string]Subscription) (bool, map[string]any) {
	var sub *Subscription
	if service != "" {
		if s, ok := subs[[2]string{service, item.SignalType}]; ok {
			sub = &s
		} else if s, ok := subs[[2]string{"", item.SignalType}]; ok {
			sub = &s
		}
	} else if s, ok := subs[[2]string{"", item.SignalType}]; ok {
		sub = &s
	}
	if sub == nil {
		return item.DefaultEnabled, cloneMap(item.DefaultParams)
	}
	return sub.Enabled, mergeMaps(item.DefaultParams, sub.Config)
}

func mergeMaps(defaults, overrides map[string]any) map[string]any {
	out := cloneMap(defaults)
	for k, v := range overrides {
		out[k] = v
	}
	return out
}

func cloneMap(m map[string]any) map[string]any {
	out := map[string]any{}
	for k, v := range m {
		out[k] = v
	}
	return out
}

func latestMs(spans []*tracetypes.SpanRecord) int64 {
	var max int64
	found := false
	for _, s := range spans {
		ms := s.StartTimeNs / 1_000_000
		if ms > 0 && (!found || ms > max) {
			max = ms
			found = true
		}
	}
	if found {
		return max
	}
	for _, s := range spans {
		if !found || s.ReceivedAtMs > max {
			max = s.ReceivedAtMs
			found = true
		}
	}
	if !found {
		return time.Now().UnixMilli()
	}
	return max
}

func sha256Hex(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}
