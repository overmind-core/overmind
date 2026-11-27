package signals

import "strings"

const (
	MaxEvidenceItems = 10
	MaxExcerptChars  = 500
)

type Severity string

const (
	SeverityHigh   Severity = "high"
	SeverityMedium Severity = "medium"
	SeverityLow    Severity = "low"
)

func ParseSeverity(value string) (Severity, bool) {
	switch strings.ToLower(strings.TrimSpace(value)) {
	case "high":
		return SeverityHigh, true
	case "medium":
		return SeverityMedium, true
	case "low":
		return SeverityLow, true
	default:
		return "", false
	}
}

func (s Severity) Rank() int {
	switch s {
	case SeverityHigh:
		return 3
	case SeverityMedium:
		return 2
	case SeverityLow:
		return 1
	default:
		return 0
	}
}

type CatalogItem struct {
	SignalType     string         `json:"signal_type"`
	Title          string         `json:"title"`
	Description    string         `json:"description"`
	Category       string         `json:"category"`
	Severity       Severity       `json:"severity"`
	DefaultEnabled bool           `json:"default_enabled"`
	DefaultParams  map[string]any `json:"default_params"`
	Remedy         string         `json:"remedy"`
	IsCustom       bool           `json:"is_custom"`
	Spec           *SignalSpec    `json:"spec,omitempty"`
}

type Subscription struct {
	ServiceName string
	SignalType  string
	Enabled     bool
	Config      map[string]any
	UpdatedAtMs int64
}

type Evidence struct {
	SpanID, TraceID, Name, Status                               string
	SpanType, StatusMessage, Model, Tool, Input, Output, Reason *string
	DurationMs                                                  float64
	Tokens                                                      *int64
	Cost                                                        *float64
}

type Action struct{ Kind, Label string }

type Details struct {
	Spans                            int
	Group                            string
	TraceIDs, GroupTraceIDs, SpanIDs []string
	Why                              string
	Parameters, Measurements         map[string]any
	Evidence                         []Evidence
	EvidenceTruncated                bool
	RecommendedActions               []Action
}

type Event struct {
	ID, SignalType, ServiceName, Message, TraceID, DedupeKey string
	Severity                                                 Severity
	Details                                                  Details
	ConversationID                                           *string
	OccurredAtMs                                             int64
	SeenAtMs                                                 *int64
}

type DailyCount struct {
	Date  string
	Count int64
}

type Insight struct {
	SignalType, Title, Category, Status, Remedy                         string
	IsCustom                                                            bool
	Severity                                                            Severity
	TotalCount, UnseenCount, RecentCount, PreviousCount, AffectedTraces int64
	TopCauses                                                           []string
	DailyCounts                                                         []DailyCount
}

type secretMatch struct {
	start, end        int
	kind, replacement string
}

func isTokenChar(b byte) bool {
	return (b >= 'a' && b <= 'z') || (b >= 'A' && b <= 'Z') || (b >= '0' && b <= '9') || b == '_' || b == '-' || b == '.'
}

func isBoundaryBefore(b []byte, idx int) bool {
	return idx == 0 || !((b[idx-1] >= 'a' && b[idx-1] <= 'z') || (b[idx-1] >= 'A' && b[idx-1] <= 'Z') || (b[idx-1] >= '0' && b[idx-1] <= '9'))
}

func scanSecrets(text string) []secretMatch {
	b := []byte(text)
	var matches []secretMatch
	for i := 0; i < len(b); {
		if hasPrefix(b[i:], "Bearer ") && isBoundaryBefore(b, i) {
			start := i + 7
			end := start
			for end < len(b) && isTokenChar(b[end]) {
				end++
			}
			if end-start >= 20 {
				matches = append(matches, secretMatch{i, end, "bearer_token", "Bearer [REDACTED]"})
				i = end
				continue
			}
		}
		if hasPrefix(b[i:], "AKIA") && isBoundaryBefore(b, i) && i+20 <= len(b) {
			ok := true
			for _, c := range b[i+4 : i+20] {
				if !((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')) {
					ok = false
					break
				}
			}
			boundary := i+20 == len(b) || !((b[i+20] >= 'a' && b[i+20] <= 'z') || (b[i+20] >= 'A' && b[i+20] <= 'Z') || (b[i+20] >= '0' && b[i+20] <= '9'))
			if ok && boundary {
				matches = append(matches, secretMatch{i, i + 20, "aws_access_key", "[REDACTED]"})
				i += 20
				continue
			}
		}
		if hasPrefix(b[i:], "ghp_") && isBoundaryBefore(b, i) {
			end := i + 4
			for end < len(b) && ((b[end] >= 'a' && b[end] <= 'z') || (b[end] >= 'A' && b[end] <= 'Z') || (b[end] >= '0' && b[end] <= '9') || b[end] == '_') {
				end++
			}
			if end-(i+4) >= 8 {
				matches = append(matches, secretMatch{i, end, "github_token", "[REDACTED]"})
				i = end
				continue
			}
		}
		if hasPrefix(b[i:], "sk-") && isBoundaryBefore(b, i) {
			end := i + 3
			for end < len(b) && isTokenChar(b[end]) {
				end++
			}
			if end-(i+3) >= 8 {
				matches = append(matches, secretMatch{i, end, "api_key", "[REDACTED]"})
				i = end
				continue
			}
		}
		i++
	}
	return matches
}

func hasPrefix(b []byte, s string) bool { return len(b) >= len(s) && string(b[:len(s)]) == s }

func FindSecretMatches(text string) []string {
	var kinds []string
	for _, m := range scanSecrets(text) {
		if !containsStr(kinds, m.kind) {
			kinds = append(kinds, m.kind)
		}
	}
	return kinds
}

func RedactSecrets(text string) string {
	matches := scanSecrets(text)
	if len(matches) == 0 {
		return text
	}
	var b strings.Builder
	cursor := 0
	for _, m := range matches {
		b.WriteString(text[cursor:m.start])
		b.WriteString(m.replacement)
		cursor = m.end
	}
	b.WriteString(text[cursor:])
	return b.String()
}

func ClipAndRedact(text string, maxChars int) string {
	redacted := RedactSecrets(text)
	runes := []rune(redacted)
	if len(runes) <= maxChars {
		return redacted
	}
	return string(runes[:maxChars]) + "…"
}

func containsStr(ss []string, s string) bool {
	for _, x := range ss {
		if x == s {
			return true
		}
	}
	return false
}
