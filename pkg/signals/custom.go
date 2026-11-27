package signals

import (
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"

	"github.com/overmind/tracing/tracetypes"
)

type SignalError struct{ Kind, Msg string }

func (e *SignalError) Error() string { return e.Msg }

func Validation(msg string) error    { return &SignalError{"validation", msg} }
func AlreadyExists(msg string) error { return &SignalError{"exists", msg} }
func NotFound(msg string) error      { return &SignalError{"notfound", msg} }

type Scope string

const (
	ScopeSpan  Scope = "span"
	ScopeTrace Scope = "trace"
)

type MatchMode string

const (
	MatchAll MatchMode = "all"
	MatchAny MatchMode = "any"
)

func ParseMatchMode(v string) (MatchMode, bool) {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "all", "and":
		return MatchAll, true
	case "any", "or":
		return MatchAny, true
	default:
		return "", false
	}
}

type Op string

const (
	OpGt          Op = "gt"
	OpGte         Op = "gte"
	OpLt          Op = "lt"
	OpLte         Op = "lte"
	OpEq          Op = "eq"
	OpNeq         Op = "neq"
	OpContains    Op = "contains"
	OpNotContains Op = "not_contains"
	OpRegex       Op = "regex"
	OpExists      Op = "exists"
	OpNotExists   Op = "not_exists"
)

func (o Op) numericOrdering() bool {
	return o == OpGt || o == OpGte || o == OpLt || o == OpLte
}
func (o Op) stringOnly() bool { return o == OpContains || o == OpNotContains || o == OpRegex }
func (o Op) symbol() string {
	switch o {
	case OpGt:
		return ">"
	case OpGte:
		return ">="
	case OpLt:
		return "<"
	case OpLte:
		return "<="
	case OpEq:
		return "="
	case OpNeq:
		return "!="
	case OpContains:
		return "contains"
	case OpNotContains:
		return "not contains"
	case OpRegex:
		return "matches"
	case OpExists:
		return "exists"
	default:
		return "does not exist"
	}
}

type Filters struct {
	ServiceName, SpanType, SpanNameContains, ModelContains string
}

func (f Filters) matches(span *tracetypes.SpanRecord) bool {
	if s := strings.TrimSpace(f.ServiceName); s != "" && !strings.EqualFold(span.ServiceName, s) {
		return false
	}
	if s := strings.TrimSpace(f.SpanType); s != "" && !strings.EqualFold(attrStr(span, tracetypes.OvermindSpanType), s) {
		return false
	}
	if s := strings.TrimSpace(f.SpanNameContains); s != "" && !strings.Contains(strings.ToLower(span.Name), strings.ToLower(s)) {
		return false
	}
	if s := strings.TrimSpace(f.ModelContains); s != "" {
		model := spanModel(span)
		if model == "" || !strings.Contains(strings.ToLower(model), strings.ToLower(s)) {
			return false
		}
	}
	return true
}

type Condition struct {
	Field string
	Op    Op
	Value string
}

type SignalSpec struct {
	Scope      Scope
	Filters    Filters
	MatchMode  MatchMode
	Conditions []Condition
}

type SignalDef struct {
	SignalType, Title, Description, Remedy string
	Severity                               Severity
	Enabled                                bool
	Spec                                   SignalSpec
	CreatedAtNs, UpdatedAtNs               int64
}

func (d SignalDef) ToCatalogItem() CatalogItem {
	spec := d.Spec
	return CatalogItem{
		SignalType: d.SignalType, Title: d.Title, Description: d.Description, Category: "custom",
		Severity: d.Severity, DefaultEnabled: d.Enabled, DefaultParams: map[string]any{}, Remedy: d.Remedy,
		IsCustom: true, Spec: &spec,
	}
}

type SampleMatch struct {
	TraceID, ServiceName, Summary, Why string
	EvidenceCount                      int
	OccurredAtNs                       int64
}

type TestResult struct {
	MatchedGroups, ScannedGroups int
	Samples                      []SampleMatch
}

func spanFieldKind(field string) (string, bool) {
	if rest, ok := strings.CutPrefix(field, "attr:"); ok {
		if strings.TrimSpace(rest) == "" {
			return "", false
		}
		return "dynamic", true
	}
	switch field {
	case "duration_ms", "input_tokens", "output_tokens", "total_tokens", "cost_usd", "status_code":
		return "numeric", true
	case "span_name", "span_type", "model", "service_name", "input", "output", "status_message", "error_type", "tool_name":
		return "text", true
	default:
		return "", false
	}
}

func traceFieldKind(field string) bool {
	switch field {
	case "trace_duration_ms", "trace_cost_usd", "trace_total_tokens", "trace_input_tokens", "trace_output_tokens", "span_count", "llm_call_count", "tool_call_count", "error_span_count", "max_tool_repeats":
		return true
	default:
		return false
	}
}

func ValidateSlug(slug string) error {
	trimmed := strings.TrimSpace(slug)
	if trimmed == "" {
		return Validation("signal_type must not be empty")
	}
	if len(trimmed) > 64 {
		return Validation("signal_type must be at most 64 characters")
	}
	b := trimmed[0]
	if !((b >= 'a' && b <= 'z') || (b >= '0' && b <= '9')) {
		return Validation("signal_type must match [a-z0-9][a-z0-9_-]*")
	}
	for i := 0; i < len(trimmed); i++ {
		c := trimmed[i]
		if !((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-') {
			return Validation("signal_type must match [a-z0-9][a-z0-9_-]*")
		}
	}
	if IsBuiltin(trimmed) {
		return Validation(fmt.Sprintf("signal_type `%s` is reserved by a built-in signal", trimmed))
	}
	return nil
}

func ValidateSpec(spec *SignalSpec) error {
	if len(spec.Conditions) == 0 {
		return Validation("at least one condition is required")
	}
	if len(spec.Conditions) > 20 {
		return Validation("at most 20 conditions are allowed")
	}
	for i, cond := range spec.Conditions {
		field := strings.TrimSpace(cond.Field)
		if field == "" {
			return Validation(fmt.Sprintf("condition #%d has an empty field", i+1))
		}
		var kind string
		switch spec.Scope {
		case ScopeSpan:
			k, ok := spanFieldKind(field)
			if !ok {
				if traceFieldKind(field) {
					return Validation(fmt.Sprintf("field `%s` is only valid for trace scope", field))
				}
				if strings.HasPrefix(field, "attr:") {
					return Validation("attribute field `attr:` requires a non-empty attribute key")
				}
				return Validation(fmt.Sprintf("unknown span field `%s`", field))
			}
			kind = k
		case ScopeTrace:
			if !traceFieldKind(field) {
				if _, ok := spanFieldKind(field); ok {
					return Validation(fmt.Sprintf("field `%s` is only valid for span scope", field))
				}
				return Validation(fmt.Sprintf("unknown trace field `%s`", field))
			}
			kind = "numeric"
		default:
			return Validation("unknown scope")
		}
		switch kind {
		case "numeric":
			if cond.Op.stringOnly() {
				return Validation(fmt.Sprintf("operator `%s` is not valid for numeric field `%s`", cond.Op, field))
			}
			if cond.Op != OpExists && cond.Op != OpNotExists {
				if _, err := parseFinite(cond.Value, field, cond.Op); err != nil {
					return err
				}
			}
		case "text":
			if cond.Op.numericOrdering() {
				return Validation(fmt.Sprintf("numeric operator `%s` is not valid for text field `%s`", cond.Op, field))
			}
			if err := checkTextOp(field, cond); err != nil {
				return err
			}
		case "dynamic":
			if err := checkDynamic(field, cond); err != nil {
				return err
			}
		}
	}
	return nil
}

func checkTextOp(field string, cond Condition) error {
	switch cond.Op {
	case OpRegex:
		if cond.Value == "" {
			return Validation(fmt.Sprintf("regex condition on `%s` requires a non-empty pattern", field))
		}
		if _, err := regexp.Compile(cond.Value); err != nil {
			return Validation(fmt.Sprintf("invalid regex `%s`: %s", cond.Value, err))
		}
	case OpContains, OpNotContains:
		if cond.Value == "" {
			return Validation(fmt.Sprintf("condition `%s %s` requires a non-empty value", field, cond.Op))
		}
	case OpEq, OpNeq:
		if strings.TrimSpace(cond.Value) == "" {
			return Validation(fmt.Sprintf("condition `%s %s` requires a non-empty value", field, cond.Op))
		}
	}
	return nil
}

func checkDynamic(field string, cond Condition) error {
	if cond.Op.numericOrdering() {
		_, err := parseFinite(cond.Value, field, cond.Op)
		return err
	}
	return checkTextOp(field, cond)
}

func parseFinite(value, field string, op Op) (float64, error) {
	n, err := strconvParse(strings.TrimSpace(value))
	if err != nil || math.IsNaN(n) || math.IsInf(n, 0) {
		if err != nil {
			return 0, Validation(fmt.Sprintf("condition `%s %s` requires a numeric value, got `%s`", field, op, value))
		}
		return 0, Validation(fmt.Sprintf("condition `%s %s` requires a finite numeric value", field, op))
	}
	return n, nil
}

func strconvParse(s string) (float64, error) {
	return parseFloat(s)
}

func parseFloat(s string) (float64, error) {
	n, err := strconv.ParseFloat(s, 64)
	if err != nil || math.IsNaN(n) || math.IsInf(n, 0) {
		return 0, fmt.Errorf("bad")
	}
	return n, nil
}

func ValidateSignal(def *SignalDef) error {
	if err := ValidateSlug(def.SignalType); err != nil {
		return err
	}
	title := strings.TrimSpace(def.Title)
	if title == "" {
		return Validation("title must not be empty")
	}
	if len(title) > 120 {
		return Validation("title must be at most 120 characters")
	}
	return ValidateSpec(&def.Spec)
}

type compiledCond struct {
	field, raw string
	op         Op
	num        *float64
	re         *regexp.Regexp
}

type CompiledSignal struct {
	Def   SignalDef
	conds []compiledCond
}

func Compile(def SignalDef) (*CompiledSignal, error) {
	if err := ValidateSpec(&def.Spec); err != nil {
		return nil, err
	}
	var conds []compiledCond
	for _, c := range def.Spec.Conditions {
		cc := compiledCond{field: strings.TrimSpace(c.Field), raw: c.Value, op: c.Op}
		if n, err := parseFloat(strings.TrimSpace(c.Value)); err == nil {
			cc.num = &n
		}
		if c.Op == OpRegex {
			re, err := regexp.Compile(c.Value)
			if err != nil {
				return nil, Validation(err.Error())
			}
			cc.re = re
		}
		conds = append(conds, cc)
	}
	return &CompiledSignal{Def: def, conds: conds}, nil
}

func (c *CompiledSignal) Evaluate(ctx *RuleContext) *RuleHit {
	var filtered []*tracetypes.SpanRecord
	for _, s := range ctx.Spans {
		if c.Def.Spec.Filters.matches(s) {
			filtered = append(filtered, s)
		}
	}
	if len(filtered) == 0 {
		return nil
	}
	if c.Def.Spec.Scope == ScopeTrace {
		return c.evalTrace(ctx, filtered)
	}
	var off []offend
	for _, span := range filtered {
		if reason, ok := c.match(func(field string) fieldVal { return readSpanField(span, field) }); ok {
			off = append(off, offend{span, &reason})
		}
	}
	if len(off) == 0 {
		return nil
	}
	return &RuleHit{c.Def.Title, buildDetails(ctx, off, "custom span match", map[string]any{}, map[string]any{}, []Action{{"inspect_trace", c.Def.Remedy}})}
}

func (c *CompiledSignal) evalTrace(ctx *RuleContext, filtered []*tracetypes.SpanRecord) *RuleHit {
	m := traceMetrics(filtered)
	reason, ok := c.match(func(field string) fieldVal { return m.read(field) })
	if !ok {
		return nil
	}
	var off []offend
	for _, span := range filtered {
		r := reason
		off = append(off, offend{span, &r})
	}
	return &RuleHit{c.Def.Title + ": " + reason, buildDetails(ctx, off, "custom trace match", map[string]any{}, map[string]any{}, []Action{{"inspect_trace", c.Def.Remedy}})}
}

type fieldVal struct {
	missing bool
	num     *float64
	text    *string
	dyn     any
	hasDyn  bool
}

func (c *CompiledSignal) match(get func(string) fieldVal) (string, bool) {
	var reasons []string
	for _, cond := range c.conds {
		outcome, ok := evalCond(cond, get(cond.field))
		if c.Def.Spec.MatchMode == MatchAll && !ok {
			return "", false
		}
		if ok {
			reasons = append(reasons, outcome)
		}
	}
	if len(reasons) == 0 {
		return "", false
	}
	return strings.Join(reasons, "; "), true
}

func evalCond(cond compiledCond, val fieldVal) (string, bool) {
	switch cond.op {
	case OpExists:
		if val.missing {
			return "", false
		}
		return cond.field + " exists", true
	case OpNotExists:
		if val.missing {
			return cond.field + " is missing", true
		}
		return "", false
	}
	if val.missing {
		return "", false
	}
	if val.num != nil {
		return evalNum(cond, *val.num)
	}
	if val.text != nil {
		return evalText(cond, *val.text)
	}
	if val.hasDyn {
		if cond.op.numericOrdering() {
			n, ok := tracetypes.AsF64(val.dyn)
			if !ok {
				return "", false
			}
			return evalNum(cond, n)
		}
		if (cond.op == OpEq || cond.op == OpNeq) && cond.num != nil {
			if n, ok := tracetypes.AsF64(val.dyn); ok {
				return evalNum(cond, n)
			}
		}
		text := ""
		if s, ok := val.dyn.(string); ok {
			text = s
		} else {
			text = tracetypes.JSONText(val.dyn)
		}
		return evalText(cond, text)
	}
	return "", false
}

func evalNum(cond compiledCond, actual float64) (string, bool) {
	if cond.num == nil {
		return "", false
	}
	target := *cond.num
	ok := false
	switch cond.op {
	case OpGt:
		ok = actual > target
	case OpGte:
		ok = actual >= target
	case OpLt:
		ok = actual < target
	case OpLte:
		ok = actual <= target
	case OpEq:
		ok = math.Abs(actual-target) < 1e-9
	case OpNeq:
		ok = math.Abs(actual-target) >= 1e-9
	}
	if !ok {
		return "", false
	}
	return fmt.Sprintf("%s=%g %s %g", cond.field, actual, cond.op.symbol(), target), true
}

func evalText(cond compiledCond, actual string) (string, bool) {
	ok := false
	switch cond.op {
	case OpEq:
		ok = strings.EqualFold(strings.TrimSpace(actual), strings.TrimSpace(cond.raw))
	case OpNeq:
		ok = !strings.EqualFold(strings.TrimSpace(actual), strings.TrimSpace(cond.raw))
	case OpContains:
		ok = strings.Contains(strings.ToLower(actual), strings.ToLower(cond.raw))
	case OpNotContains:
		ok = !strings.Contains(strings.ToLower(actual), strings.ToLower(cond.raw))
	case OpRegex:
		ok = cond.re != nil && cond.re.MatchString(actual)
	}
	if !ok {
		return "", false
	}
	return cond.field + " matched", true
}

func readSpanField(span *tracetypes.SpanRecord, field string) fieldVal {
	if rest, ok := strings.CutPrefix(field, "attr:"); ok {
		v, exists := attr(span, rest)
		if !exists || v == nil {
			return fieldVal{missing: true}
		}
		return fieldVal{dyn: v, hasDyn: true}
	}
	switch field {
	case "duration_ms":
		n := round2(float64(span.DurationNs) / 1e6)
		return fieldVal{num: &n}
	case "input_tokens":
		if n, ok := spanInputTokens(span); ok {
			f := float64(n)
			return fieldVal{num: &f}
		}
	case "output_tokens":
		if n, ok := spanOutputTokens(span); ok {
			f := float64(n)
			return fieldVal{num: &f}
		}
	case "total_tokens":
		if span.Usage.TotalTokens != nil {
			f := float64(*span.Usage.TotalTokens)
			return fieldVal{num: &f}
		}
	case "cost_usd":
		if span.Usage.Cost != nil {
			f := *span.Usage.Cost
			return fieldVal{num: &f}
		}
	case "status_code":
		f := float64(span.StatusCode)
		return fieldVal{num: &f}
	case "span_name":
		s := span.Name
		return fieldVal{text: &s}
	case "span_type":
		if s := attrStr(span, tracetypes.OvermindSpanType); s != "" {
			return fieldVal{text: &s}
		}
	case "model":
		if s := spanModel(span); s != "" {
			return fieldVal{text: &s}
		}
	case "service_name":
		if strings.TrimSpace(span.ServiceName) != "" {
			s := span.ServiceName
			return fieldVal{text: &s}
		}
	case "input":
		if s, ok := spanInput(span); ok {
			return fieldVal{text: &s}
		}
	case "output":
		if s, ok := spanOutput(span); ok {
			return fieldVal{text: &s}
		}
	case "status_message":
		if strings.TrimSpace(span.StatusMessage) != "" {
			s := span.StatusMessage
			return fieldVal{text: &s}
		}
	case "error_type":
		if v, ok := attr(span, tracetypes.ErrorType); ok {
			if s, ok := nonEmptyText(v); ok {
				return fieldVal{text: &s}
			}
		}
	case "tool_name":
		if s := attrStr(span, tracetypes.GenAIToolName); s != "" {
			return fieldVal{text: &s}
		}
	}
	return fieldVal{missing: true}
}

type metrics struct {
	dur, cost, total, inTok, outTok *float64
	spans, llm, tool, errs, maxTool float64
}

func traceMetrics(spans []*tracetypes.SpanRecord) metrics {
	totals := (tracetypes.UsageTotals{}).Sum(spans)
	var inSum, outSum *int64
	var llm, tool, errs int
	by := map[string]int{}
	for _, span := range spans {
		if n, ok := spanInputTokens(span); ok {
			v := int64(0)
			if inSum != nil {
				v = *inSum
			}
			v += n
			inSum = &v
		}
		if n, ok := spanOutputTokens(span); ok {
			v := int64(0)
			if outSum != nil {
				v = *outSum
			}
			v += n
			outSum = &v
		}
		if isLLMSpan(span) {
			llm++
		}
		if isToolSpan(span) {
			tool++
		}
		if isErrorSpan(span) {
			errs++
		}
		if name := toolName(span); name != "" {
			by[name]++
		}
	}
	maxTool := 0
	for _, n := range by {
		if n > maxTool {
			maxTool = n
		}
	}
	m := metrics{spans: float64(len(spans)), llm: float64(llm), tool: float64(tool), errs: float64(errs), maxTool: float64(maxTool)}
	if d, ok := groupWallMs(spans); ok {
		m.dur = &d
	}
	m.cost = totals.TotalCost
	if totals.TotalTokens != nil {
		f := float64(*totals.TotalTokens)
		m.total = &f
	}
	if inSum != nil {
		f := float64(*inSum)
		m.inTok = &f
	}
	if outSum != nil {
		f := float64(*outSum)
		m.outTok = &f
	}
	return m
}

func (m metrics) read(field string) fieldVal {
	pick := func(p *float64) fieldVal {
		if p == nil {
			return fieldVal{missing: true}
		}
		return fieldVal{num: p}
	}
	switch field {
	case "trace_duration_ms":
		return pick(m.dur)
	case "trace_cost_usd":
		return pick(m.cost)
	case "trace_total_tokens":
		return pick(m.total)
	case "trace_input_tokens":
		return pick(m.inTok)
	case "trace_output_tokens":
		return pick(m.outTok)
	case "span_count":
		return fieldVal{num: &m.spans}
	case "llm_call_count":
		return fieldVal{num: &m.llm}
	case "tool_call_count":
		return fieldVal{num: &m.tool}
	case "error_span_count":
		return fieldVal{num: &m.errs}
	case "max_tool_repeats":
		return fieldVal{num: &m.maxTool}
	default:
		return fieldVal{missing: true}
	}
}
