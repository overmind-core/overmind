package signals

import (
	"encoding/json"
	"sort"
	"strings"
	"sync"
	"time"
)

type ListFilter struct {
	ServiceName, SignalType, Severity, TraceID string
	UnseenOnly                                 bool
	SinceMs                                    *int64
}

type EventPage struct {
	Events                  []Event
	TotalCount, UnseenCount int64
}

type InsightsSummary struct {
	Insights                 []Insight
	TotalEvents, TotalUnseen int64
	DailyCounts              []DailyCount
}

type Store struct {
	mu      sync.Mutex
	events  []Event
	subs    []Subscription
	customs []SignalDef
}

func InMemory() *Store { return &Store{} }

func (s *Store) InsertEvent(ev *Event) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, existing := range s.events {
		if existing.DedupeKey == ev.DedupeKey {
			return false, nil
		}
	}
	s.events = append(s.events, *ev)
	return true, nil
}

func (s *Store) ListEvents(f *ListFilter, offset, limit int) (EventPage, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if f == nil {
		f = &ListFilter{}
	}
	var matched []Event
	var unseen int64
	for _, ev := range s.events {
		if ev.SeenAtMs == nil {
			unseen++
		}
		if !matchEvent(ev, f) {
			continue
		}
		matched = append(matched, ev)
	}
	sort.Slice(matched, func(i, j int) bool { return matched[i].OccurredAtMs > matched[j].OccurredAtMs })
	total := int64(len(matched))
	if offset < 0 {
		offset = 0
	}
	if offset > len(matched) {
		offset = len(matched)
	}
	end := len(matched)
	if limit > 0 && offset+limit < end {
		end = offset + limit
	}
	page := matched[offset:end]
	if page == nil {
		page = []Event{}
	}
	return EventPage{Events: page, TotalCount: total, UnseenCount: unseen}, nil
}

func matchEvent(ev Event, f *ListFilter) bool {
	if f.ServiceName != "" && ev.ServiceName != f.ServiceName {
		return false
	}
	if f.SignalType != "" && ev.SignalType != f.SignalType {
		return false
	}
	if f.Severity != "" && string(ev.Severity) != f.Severity {
		return false
	}
	if f.TraceID != "" && ev.TraceID != f.TraceID {
		return false
	}
	if f.UnseenOnly && ev.SeenAtMs != nil {
		return false
	}
	if f.SinceMs != nil && ev.OccurredAtMs < *f.SinceMs {
		return false
	}
	return true
}

func (s *Store) ListSubscriptions(service *string) ([]Subscription, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out []Subscription
	for _, sub := range s.subs {
		if service != nil && *service != "" && sub.ServiceName != *service && sub.ServiceName != "" {
			continue
		}
		out = append(out, sub)
	}
	if out == nil {
		out = []Subscription{}
	}
	return out, nil
}

func (s *Store) UpsertSubscription(sub *Subscription) (Subscription, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	found := false
	for i := range s.subs {
		if s.subs[i].ServiceName == sub.ServiceName && s.subs[i].SignalType == sub.SignalType {
			s.subs[i] = *sub
			found = true
			break
		}
	}
	if !found {
		s.subs = append(s.subs, *sub)
	}
	if sub.ServiceName == "" {
		for i := range s.customs {
			if s.customs[i].SignalType == sub.SignalType {
				s.customs[i].Enabled = sub.Enabled
				s.customs[i].UpdatedAtNs = sub.UpdatedAtMs * 1_000_000
			}
		}
	}
	return *sub, nil
}

func (s *Store) ListCustom() ([]SignalDef, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := append([]SignalDef(nil), s.customs...)
	if out == nil {
		out = []SignalDef{}
	}
	return out, nil
}

func (s *Store) HasSignalType(signalType string) bool {
	if IsBuiltin(signalType) {
		return true
	}
	def, _ := s.GetCustom(signalType)
	return def != nil
}

func (s *Store) GetCustom(signalType string) (*SignalDef, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for i := range s.customs {
		if s.customs[i].SignalType == signalType {
			d := s.customs[i]
			return &d, nil
		}
	}
	return nil, nil
}

func (s *Store) CreateCustom(def *SignalDef) (SignalDef, error) {
	if err := ValidateSignal(def); err != nil {
		return SignalDef{}, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, existing := range s.customs {
		if existing.SignalType == def.SignalType {
			return SignalDef{}, AlreadyExists("custom signal `" + def.SignalType + "` already exists")
		}
	}
	s.customs = append(s.customs, *def)
	return *def, nil
}

func (s *Store) UpdateCustom(def *SignalDef) (SignalDef, bool, error) {
	if err := ValidateSignal(def); err != nil {
		return SignalDef{}, false, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for i := range s.customs {
		if s.customs[i].SignalType != def.SignalType {
			continue
		}
		prev := s.customs[i]
		changed := specJSON(prev.Spec) != specJSON(def.Spec)
		updated := *def
		updated.CreatedAtNs = prev.CreatedAtNs
		s.customs[i] = updated
		for j := range s.subs {
			if s.subs[j].ServiceName == "" && s.subs[j].SignalType == updated.SignalType {
				s.subs[j].Enabled = updated.Enabled
			}
		}
		if changed {
			var kept []Event
			for _, ev := range s.events {
				if ev.SignalType != updated.SignalType {
					kept = append(kept, ev)
				}
			}
			s.events = kept
		}
		return updated, changed, nil
	}
	return SignalDef{}, false, NotFound("custom signal `" + def.SignalType + "` not found")
}

func (s *Store) DeleteCustom(signalType string) (bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	idx := -1
	for i := range s.customs {
		if s.customs[i].SignalType == signalType {
			idx = i
			break
		}
	}
	if idx < 0 {
		return false, nil
	}
	s.customs = append(s.customs[:idx], s.customs[idx+1:]...)
	var subs []Subscription
	for _, sub := range s.subs {
		if sub.SignalType != signalType {
			subs = append(subs, sub)
		}
	}
	s.subs = subs
	var evs []Event
	for _, ev := range s.events {
		if ev.SignalType != signalType {
			evs = append(evs, ev)
		}
	}
	s.events = evs
	return true, nil
}

func (s *Store) MarkSeen(ids []string, markAll bool, service, signalType *string, seenAt int64) (int64, error) {
	if !markAll && len(ids) == 0 {
		return 0, nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	idSet := map[string]struct{}{}
	for _, id := range ids {
		idSet[id] = struct{}{}
	}
	var n int64
	for i := range s.events {
		ev := &s.events[i]
		if ev.SeenAtMs != nil {
			continue
		}
		if !markAll {
			if _, ok := idSet[ev.ID]; !ok {
				continue
			}
		}
		if service != nil && strings.TrimSpace(*service) != "" && ev.ServiceName != *service {
			continue
		}
		if signalType != nil && strings.TrimSpace(*signalType) != "" && ev.SignalType != *signalType {
			continue
		}
		ts := seenAt
		ev.SeenAtMs = &ts
		n++
	}
	return n, nil
}

func (s *Store) Insights(days int64, service *string) (InsightsSummary, error) {
	if days <= 0 {
		days = 30
	}
	if days > 365 {
		days = 365
	}
	now := time.Now().UTC()
	today := time.Date(now.Year(), now.Month(), now.Day(), 0, 0, 0, 0, time.UTC)
	start := today.AddDate(0, 0, -int(days-1))
	since := start.UnixMilli()
	recentDays := days / 2
	if recentDays < 1 {
		recentDays = 1
	}
	recentCutoff := today.AddDate(0, 0, -int(recentDays-1)).UnixMilli()
	s.mu.Lock()
	defer s.mu.Unlock()
	dayKeys := make([]string, 0, days)
	for i := int64(0); i < days; i++ {
		dayKeys = append(dayKeys, start.AddDate(0, 0, int(i)).Format("2006-01-02"))
	}
	overall := map[string]int64{}
	for _, d := range dayKeys {
		overall[d] = 0
	}
	grouped := map[string][]Event{}
	var total, unseen int64
	for _, ev := range s.events {
		if ev.OccurredAtMs < since {
			continue
		}
		if service != nil && strings.TrimSpace(*service) != "" && ev.ServiceName != *service {
			continue
		}
		total++
		if ev.SeenAtMs == nil {
			unseen++
		}
		day := UTCDate(ev.OccurredAtMs)
		if _, ok := overall[day]; ok {
			overall[day]++
		}
		grouped[ev.SignalType] = append(grouped[ev.SignalType], ev)
	}
	catalog := map[string]CatalogItem{}
	for _, item := range Catalog() {
		catalog[item.SignalType] = item
	}
	for _, c := range s.customs {
		catalog[c.SignalType] = c.ToCatalogItem()
	}
	var insights []Insight
	for signalType, group := range grouped {
		meta, ok := catalog[signalType]
		title, category, remedy := signalType, "custom", ""
		sev := group[0].Severity
		isCustom := false
		if ok {
			title, category, remedy, sev, isCustom = meta.Title, meta.Category, meta.Remedy, meta.Severity, meta.IsCustom
		}
		var unseenC, recent, previous int64
		traces := map[string]struct{}{}
		causes := map[string]int{}
		perDay := map[string]int64{}
		for _, d := range dayKeys {
			perDay[d] = 0
		}
		for _, ev := range group {
			if ev.SeenAtMs == nil {
				unseenC++
			}
			if ev.OccurredAtMs >= recentCutoff {
				recent++
			} else {
				previous++
			}
			if ev.TraceID != "" {
				traces[ev.TraceID] = struct{}{}
			}
			for _, tid := range ev.Details.TraceIDs {
				traces[tid] = struct{}{}
			}
			day := UTCDate(ev.OccurredAtMs)
			if _, ok := perDay[day]; ok {
				perDay[day]++
			}
			cause := ev.Message
			if len(ev.Details.Evidence) > 0 {
				if ev.Details.Evidence[0].Reason != nil {
					cause = *ev.Details.Evidence[0].Reason
				} else {
					cause = ev.Details.Evidence[0].Name
				}
			}
			causes[cause]++
		}
		type pair struct {
			c string
			n int
		}
		var list []pair
		for c, n := range causes {
			list = append(list, pair{c, n})
		}
		sort.Slice(list, func(i, j int) bool {
			if list[i].n != list[j].n {
				return list[i].n > list[j].n
			}
			return list[i].c < list[j].c
		})
		var top []string
		for i := 0; i < len(list) && i < 3; i++ {
			top = append(top, list[i].c)
		}
		if top == nil {
			top = []string{}
		}
		var daily []DailyCount
		for _, d := range dayKeys {
			daily = append(daily, DailyCount{Date: d, Count: perDay[d]})
		}
		insights = append(insights, Insight{
			SignalType: signalType, Title: title, Category: category, IsCustom: isCustom, Severity: sev,
			Status: classify(recent, previous), TotalCount: int64(len(group)), UnseenCount: unseenC,
			RecentCount: recent, PreviousCount: previous, AffectedTraces: int64(len(traces)),
			Remedy: remedy, TopCauses: top, DailyCounts: daily,
		})
	}
	sort.Slice(insights, func(i, j int) bool {
		if insights[i].Severity.Rank() != insights[j].Severity.Rank() {
			return insights[i].Severity.Rank() > insights[j].Severity.Rank()
		}
		if insights[i].UnseenCount != insights[j].UnseenCount {
			return insights[i].UnseenCount > insights[j].UnseenCount
		}
		if insights[i].TotalCount != insights[j].TotalCount {
			return insights[i].TotalCount > insights[j].TotalCount
		}
		return insights[i].SignalType < insights[j].SignalType
	})
	var daily []DailyCount
	for _, d := range dayKeys {
		daily = append(daily, DailyCount{Date: d, Count: overall[d]})
	}
	if insights == nil {
		insights = []Insight{}
	}
	return InsightsSummary{Insights: insights, TotalEvents: total, TotalUnseen: unseen, DailyCounts: daily}, nil
}

func classify(recent, previous int64) string {
	switch {
	case recent > 0 && previous == 0:
		return "new"
	case recent == 0 && previous > 0:
		return "falling"
	case recent > previous:
		return "rising"
	case recent < previous:
		return "falling"
	default:
		return "ongoing"
	}
}

func UTCDate(ms int64) string {
	return time.UnixMilli(ms).UTC().Format("2006-01-02")
}

func specJSON(spec SignalSpec) string {
	b, _ := json.Marshal(spec)
	return string(b)
}
