package tracetypes

import "strings"

type SpanSource interface {
	RecentSpans(sinceReceivedMs int64, limit int) ([]SpanRecord, error)
}

func ConversationID(span *SpanRecord) (string, bool) {
	if span.Attributes == nil {
		return "", false
	}
	s, ok := NonEmptyString(span.Attributes[GenAIConversationID])
	return s, ok
}

func GroupKey(span *SpanRecord) string {
	if id, ok := ConversationID(span); ok {
		return "conversation:" + id
	}
	return "trace:" + span.TraceID
}

func Trim(s string) string { return strings.TrimSpace(s) }
