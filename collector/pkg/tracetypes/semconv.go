package tracetypes

import (
	"encoding/json"
	"math"
	"strconv"
	"strings"
)

const (
	ServiceName           = "service.name"
	ServiceVersion        = "service.version"
	DeploymentEnvironment = "deployment.environment.name"

	GenAIOperationName = "gen_ai.operation.name"
	GenAIProviderName  = "gen_ai.provider.name"
	GenAIRequestModel  = "gen_ai.request.model"
	GenAIResponseModel = "gen_ai.response.model"

	GenAIUsageInputTokens     = "gen_ai.usage.input_tokens"
	GenAIUsageOutputTokens    = "gen_ai.usage.output_tokens"
	GenAIUsageTotalTokens     = "gen_ai.usage.total_tokens"
	GenAIUsageCacheReadTokens = "gen_ai.usage.cache_read.input_tokens"

	GenAIRequestTemperature    = "gen_ai.request.temperature"
	GenAIRequestMaxTokens      = "gen_ai.request.max_tokens"
	GenAIRequestTopP           = "gen_ai.request.top_p"
	GenAIResponseFinishReasons = "gen_ai.response.finish_reasons"
	GenAIResponseID            = "gen_ai.response.id"

	GenAIInputMessages  = "gen_ai.input.messages"
	GenAIOutputMessages = "gen_ai.output.messages"

	GenAIToolName          = "gen_ai.tool.name"
	GenAIToolCallID        = "gen_ai.tool.call.id"
	GenAIToolCallArguments = "gen_ai.tool.call.arguments"
	GenAIToolCallResult    = "gen_ai.tool.call.result"

	GenAIConversationID = "gen_ai.conversation.id"
	EnduserID           = "enduser.id"
	ErrorType           = "error.type"

	OvermindInput        = "overmind.input"
	OvermindOutput       = "overmind.output"
	OvermindSpanType     = "overmind.span.type"
	OvermindCost         = "overmind.cost"
	OvermindExpectations = "overmind.expectations"

	OvermindScorePrefix    = "overmind.score."
	OvermindFeedbackPrefix = "overmind.feedback."
)

type valueKind int

const (
	kindAny valueKind = iota
	kindInt
	kindFloat
)

type rule struct {
	canonical string
	aliases   []string
	kind      valueKind
}

var rules = []rule{
	{ServiceName, []string{ServiceName}, kindAny},
	{ServiceVersion, []string{ServiceVersion}, kindAny},
	{DeploymentEnvironment, []string{DeploymentEnvironment, "deployment.environment", "langfuse.environment"}, kindAny},
	{GenAIOperationName, []string{GenAIOperationName, "openinference.span.kind", "langfuse.observation.type", "traceloop.span.kind", "langchain.span.kind", "span.type", "ai.operationId"}, kindAny},
	{GenAIProviderName, []string{GenAIProviderName, "gen_ai.system", "genai.provider", "llm.provider", "llm.system", "langfuse.observation.model.provider", "$ai_provider", "ai.model.provider"}, kindAny},
	{GenAIRequestModel, []string{GenAIRequestModel, "genai.model", "llm.model_name", "llm.model", "langfuse.observation.model.name", "$ai_model", "ai.model.id", "model"}, kindAny},
	{GenAIResponseModel, []string{GenAIResponseModel, "genai.response.model", "ai.response.model"}, kindAny},
	{GenAIUsageInputTokens, []string{GenAIUsageInputTokens, "genai.prompt_tokens", "genai.usage.prompt_tokens", "gen_ai.usage.prompt_tokens", "llm.token_count.prompt", "llm.usage.prompt_tokens", "langfuse.observation.usage_details.input", "langfuse.usage.input", "$ai_input_tokens", "ai.usage.inputTokens", "ai.usage.promptTokens"}, kindInt},
	{GenAIUsageOutputTokens, []string{GenAIUsageOutputTokens, "genai.completion_tokens", "genai.usage.completion_tokens", "gen_ai.usage.completion_tokens", "llm.token_count.completion", "llm.usage.completion_tokens", "langfuse.observation.usage_details.output", "langfuse.usage.output", "$ai_output_tokens", "ai.usage.outputTokens", "ai.usage.completionTokens"}, kindInt},
	{GenAIUsageTotalTokens, []string{GenAIUsageTotalTokens, "genai.total_tokens", "genai.usage.total_tokens", "llm.usage.total_tokens", "llm.token_count.total", "langfuse.observation.usage_details.total", "langfuse.usage.total", "$ai_total_tokens", "ai.usage.totalTokens"}, kindInt},
	{GenAIUsageCacheReadTokens, []string{GenAIUsageCacheReadTokens, "gen_ai.usage.input_tokens.cached", "genai.cache_read_tokens", "llm.token_count.prompt_details.cache_read", "langfuse.observation.usage_details.cache_read_input_tokens", "$ai_cache_read_input_tokens", "ai.usage.cachedInputTokens"}, kindInt},
	{GenAIRequestTemperature, []string{GenAIRequestTemperature, "genai.request.temperature", "llm.invocation_parameters.temperature", "ai.settings.temperature", "$ai_temperature"}, kindFloat},
	{GenAIRequestMaxTokens, []string{GenAIRequestMaxTokens, "genai.request.max_tokens", "llm.invocation_parameters.max_tokens", "ai.settings.maxTokens", "$ai_max_tokens"}, kindInt},
	{GenAIRequestTopP, []string{GenAIRequestTopP, "genai.request.top_p", "llm.invocation_parameters.top_p", "ai.settings.topP"}, kindFloat},
	{GenAIResponseFinishReasons, []string{GenAIResponseFinishReasons, "genai.response.finish_reason", "ai.response.finishReason", "$ai_finish_reason"}, kindAny},
	{GenAIResponseID, []string{GenAIResponseID, "ai.response.id"}, kindAny},
	{GenAIInputMessages, []string{GenAIInputMessages, "gen_ai.prompt", "genai.prompt", "llm.prompt", "llm.input_messages", "$ai_input", "ai.prompt.messages", "ai.prompt"}, kindAny},
	{GenAIOutputMessages, []string{GenAIOutputMessages, "gen_ai.completion", "llm.output_messages", "$ai_output_choices", "$ai_output", "ai.response.text", "ai.response.object"}, kindAny},
	{GenAIToolName, []string{GenAIToolName, "tool.name", "ai.toolCall.name", "langchain.tool.name"}, kindAny},
	{GenAIToolCallID, []string{GenAIToolCallID, "tool_call.id", "ai.toolCall.id"}, kindAny},
	{GenAIToolCallArguments, []string{GenAIToolCallArguments, "tool.parameters", "ai.toolCall.args", "tool_call.function.arguments"}, kindAny},
	{GenAIToolCallResult, []string{GenAIToolCallResult, "tool.result", "ai.toolCall.result"}, kindAny},
	{GenAIConversationID, []string{GenAIConversationID, "conversation.id", "session.id", "langfuse.session.id", "$ai_session_id", "traceloop.association.properties.session_id", "thread_id"}, kindAny},
	{EnduserID, []string{EnduserID, "user.id", "langfuse.user.id", "$ai_user_id", "traceloop.association.properties.user_id"}, kindAny},
	{ErrorType, []string{ErrorType, "overmind.error.type", "genai.error", "tool.error", "exception.type", "$ai_error"}, kindAny},
	{OvermindInput, []string{OvermindInput, "overmind.inputs", "gen_ai.input", "genai.input", "span.input", "llm.input", "input.value", "input", "inputs", "langfuse.observation.input", "langfuse.trace.input", "traceloop.entity.input", "traceloop.input", "langchain.input"}, kindAny},
	{OvermindOutput, []string{OvermindOutput, "overmind.outputs", "gen_ai.output", "genai.output", "span.output", "llm.output", "output.value", "output", "outputs", "langfuse.observation.output", "langfuse.trace.output", "traceloop.entity.output", "traceloop.output", "langchain.output"}, kindAny},
	{OvermindSpanType, []string{OvermindSpanType}, kindAny},
	{OvermindCost, []string{OvermindCost, "gen_ai.usage.total_cost", "gen_ai.usage.cost", "genai.cost", "llm.cost.total", "langfuse.observation.cost_details.total", "langfuse.cost.total", "$ai_total_cost_usd", "response_cost", "cost"}, kindFloat},
	{OvermindExpectations, []string{OvermindExpectations}, kindAny},
}

var indexedInputPrefixes = []string{"gen_ai.prompt.", "llm.input_messages."}
var indexedOutputPrefixes = []string{"gen_ai.completion.", "llm.output_messages."}

// NormalizeAttributes maps raw attributes onto canonical gen_ai.* and overmind.* keys
// and keeps unrecognized attributes verbatim. Unknown numbers stay absent.
func NormalizeAttributes(raw map[string]any) map[string]any {
	if len(raw) == 0 {
		return map[string]any{}
	}
	resolved := map[string]any{}
	consumed := map[string]struct{}{}
	for _, rule := range rules {
		if v, ok := resolveFirst(raw, rule.aliases, rule.kind); ok {
			resolved[rule.canonical] = v
		}
		for _, alias := range rule.aliases {
			if _, ok := raw[alias]; ok {
				consumed[alias] = struct{}{}
			}
		}
	}
	for _, pair := range []struct {
		canonical string
		prefixes  []string
	}{
		{GenAIInputMessages, indexedInputPrefixes},
		{GenAIOutputMessages, indexedOutputPrefixes},
	} {
		assembled, keys := assembleIndexedMessages(raw, pair.prefixes)
		if _, exists := resolved[pair.canonical]; !exists && assembled != "" {
			resolved[pair.canonical] = assembled
		}
		for _, k := range keys {
			consumed[k] = struct{}{}
		}
	}
	for _, pair := range []struct {
		canonical string
		suffix    string
	}{
		{OvermindInput, ".input"},
		{OvermindOutput, ".output"},
	} {
		var fallback any
		found := false
		for _, key := range SortedKeys(raw) {
			value := raw[key]
			if _, ok := consumed[key]; ok || !strings.HasSuffix(key, pair.suffix) || IsScoreKey(key) || IsFeedbackKey(key) {
				continue
			}
			consumed[key] = struct{}{}
			if !found && IsPresent(value) {
				fallback = value
				found = true
			}
		}
		if _, exists := resolved[pair.canonical]; !exists && found {
			resolved[pair.canonical] = fallback
		}
	}
	if _, ok := resolved[GenAIUsageTotalTokens]; !ok {
		in, inOK := AsI64(resolved[GenAIUsageInputTokens])
		out, outOK := AsI64(resolved[GenAIUsageOutputTokens])
		if inOK || outOK {
			if !inOK {
				in = 0
			}
			if !outOK {
				out = 0
			}
			resolved[GenAIUsageTotalTokens] = in + out
		}
	}
	if _, ok := resolved[OvermindSpanType]; !ok {
		if op, ok := resolved[GenAIOperationName].(string); ok {
			if spanType, ok := mapOperationToSpanType(op); ok {
				resolved[OvermindSpanType] = spanType
			}
		}
	}
	for _, key := range SortedKeys(raw) {
		value := raw[key]
		if _, ok := consumed[key]; !ok && IsPresent(value) {
			resolved[key] = value
		}
	}
	return resolved
}

func IsScoreKey(key string) bool {
	name := strings.ToLower(key)
	return strings.HasPrefix(name, OvermindScorePrefix) ||
		strings.HasPrefix(name, "eval.") ||
		strings.Contains(name, ".eval.") ||
		strings.Contains(name, "evaluation") ||
		name == "score" ||
		strings.HasSuffix(name, ".score") ||
		strings.Contains(name, "eval_score")
}

func IsFeedbackKey(key string) bool {
	name := strings.ToLower(key)
	return strings.HasPrefix(name, OvermindFeedbackPrefix) ||
		strings.Contains(name, "feedback") ||
		strings.Contains(name, "annotation") ||
		strings.Contains(name, "thumbs")
}

func mapOperationToSpanType(operation string) (string, bool) {
	switch strings.ToLower(strings.TrimSpace(operation)) {
	case "chat", "generate_content", "embeddings", "llm", "generation", "completion", "text_completion", "decisions":
		return "llm", true
	case "execute_tool", "tool", "tool_call":
		return "tool", true
	case "invoke_agent", "agent", "entry_point":
		return "agent", true
	case "retriever", "retrieval":
		return "retrieval", true
	case "chain", "workflow", "graph", "task":
		return "workflow", true
	default:
		return "", false
	}
}

func resolveFirst(raw map[string]any, aliases []string, kind valueKind) (any, bool) {
	for _, key := range aliases {
		value, ok := raw[key]
		if !ok || !IsPresent(value) {
			continue
		}
		switch kind {
		case kindAny:
			return value, true
		case kindInt:
			if n, ok := parseFinite(value); ok {
				return int64(math.Round(n)), true
			}
		case kindFloat:
			if n, ok := parseFinite(value); ok {
				return n, true
			}
		}
	}
	return nil, false
}

func assembleIndexedMessages(raw map[string]any, prefixes []string) (string, []string) {
	type item struct {
		idx    int
		fields map[string]any
	}
	items := map[int]map[string]any{}
	var keys []string
	for _, key := range SortedKeys(raw) {
		value := raw[key]
		for _, prefix := range prefixes {
			rest, ok := strings.CutPrefix(key, prefix)
			if !ok {
				continue
			}
			idxStr, fieldRaw, ok := strings.Cut(rest, ".")
			if !ok {
				continue
			}
			idx, err := strconv.Atoi(idxStr)
			if err != nil || idx < 0 {
				continue
			}
			keys = append(keys, key)
			if !IsPresent(value) {
				break
			}
			field := strings.TrimPrefix(fieldRaw, "message.")
			if items[idx] == nil {
				items[idx] = map[string]any{}
			}
			items[idx][field] = value
			break
		}
	}
	if len(items) == 0 {
		return "", keys
	}
	max := 0
	for i := range items {
		if i > max {
			max = i
		}
	}
	var messages []any
	for i := 0; i <= max; i++ {
		if fields, ok := items[i]; ok {
			messages = append(messages, fields)
		}
	}
	b, err := json.Marshal(messages)
	if err != nil {
		return "", keys
	}
	return string(b), keys
}

func parseFinite(value any) (float64, bool) {
	switch n := value.(type) {
	case float64:
		if math.IsNaN(n) || math.IsInf(n, 0) {
			return 0, false
		}
		return n, true
	case float32:
		f := float64(n)
		if math.IsNaN(f) || math.IsInf(f, 0) {
			return 0, false
		}
		return f, true
	case int:
		return float64(n), true
	case int64:
		return float64(n), true
	case int32:
		return float64(n), true
	case json.Number:
		f, err := n.Float64()
		if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
			return 0, false
		}
		return f, true
	case string:
		f, err := strconv.ParseFloat(strings.TrimSpace(n), 64)
		if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
			return 0, false
		}
		return f, true
	default:
		return 0, false
	}
}
