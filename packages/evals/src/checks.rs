//! Native Rust implementations of all 12 built-in deterministic checks from
//! `overbae/innermind/checks/scripts/*.py`, plus a Python-header literal parser so
//! user-configured constants in `eval_matrix.source` execute natively with zero
//! Python runtime dependency.

use std::collections::{BTreeSet, HashMap, HashSet};
use std::sync::LazyLock;

use regex::Regex;
use serde_json::{Map, Value};
use trace_types::SpanRecord;

use crate::{
    evidence,
    model::{EvalMatrixRow, EvalRowType, Metric},
};

static FENCE_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?is)^```(?:json)?\s*(.*?)\s*```$").expect("valid fence regex"));

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BuiltinCheck {
    OutputIsValidJson,
    ToolSelection,
    ExactMatch,
    Contains,
    Regex,
    GoalStateMatch,
    JsonRequiredKeys,
    SchemaFieldConformance,
    ToolArgsMatch,
    LlmCallBudget,
    LatencyBudget,
    CostBudget,
}

impl BuiltinCheck {
    pub fn name(self) -> &'static str {
        match self {
            Self::OutputIsValidJson => "output_is_valid_json",
            Self::ToolSelection => "tool_selection",
            Self::ExactMatch => "exact_match",
            Self::Contains => "contains",
            Self::Regex => "regex",
            Self::GoalStateMatch => "goal_state_match",
            Self::JsonRequiredKeys => "json_required_keys",
            Self::SchemaFieldConformance => "schema_field_conformance",
            Self::ToolArgsMatch => "tool_args_match",
            Self::LlmCallBudget => "llm_call_budget",
            Self::LatencyBudget => "latency_budget",
            Self::CostBudget => "cost_budget",
        }
    }

    pub fn from_name(name: &str) -> Option<Self> {
        match name.trim() {
            "output_is_valid_json" => Some(Self::OutputIsValidJson),
            "tool_selection" => Some(Self::ToolSelection),
            "exact_match" => Some(Self::ExactMatch),
            "contains" => Some(Self::Contains),
            "regex" => Some(Self::Regex),
            "goal_state_match" => Some(Self::GoalStateMatch),
            "json_required_keys" => Some(Self::JsonRequiredKeys),
            "schema_field_conformance" => Some(Self::SchemaFieldConformance),
            "tool_args_match" => Some(Self::ToolArgsMatch),
            "llm_call_budget" => Some(Self::LlmCallBudget),
            "latency_budget" => Some(Self::LatencyBudget),
            "cost_budget" => Some(Self::CostBudget),
            _ => None,
        }
    }

    pub fn default_span_type(self) -> &'static str {
        match self {
            Self::LatencyBudget | Self::CostBudget => "llm_call",
            _ => "",
        }
    }

    pub fn default_enabled(self) -> bool {
        matches!(self, Self::OutputIsValidJson | Self::ToolSelection)
    }

    pub const ALL: &'static [BuiltinCheck] = &[
        Self::OutputIsValidJson,
        Self::ToolSelection,
        Self::ExactMatch,
        Self::Contains,
        Self::Regex,
        Self::GoalStateMatch,
        Self::JsonRequiredKeys,
        Self::SchemaFieldConformance,
        Self::ToolArgsMatch,
        Self::LlmCallBudget,
        Self::LatencyBudget,
        Self::CostBudget,
    ];
}

/// Default enabled deterministic catalog rows (mirrors `overbae/innermind/checks/__init__.py`).
pub fn default_catalog_rows(project_id: &str) -> Vec<EvalMatrixRow> {
    BuiltinCheck::ALL
        .iter()
        .filter(|check| check.default_enabled())
        .map(|check| EvalMatrixRow {
            id: None,
            project_id: project_id.to_string(),
            capability_id: None,
            name: check.name().to_string(),
            row_type: EvalRowType::Deterministic,
            source: String::new(),
            span_type: check.default_span_type().to_string(),
            span_name: String::new(),
            enabled: true,
            judge_options: None,
        })
        .collect()
}

/// Resolves a deterministic `EvalMatrixRow` to one of the 12 built-in checks,
/// matching by row name first and falling back to template signature detection
/// for user-renamed copies of catalog checks.
pub fn resolve_builtin_check(row_name: &str, source: &str) -> Option<BuiltinCheck> {
    if let Some(check) = BuiltinCheck::from_name(row_name) {
        return Some(check);
    }
    let constants = parse_header_constants(source);
    if constants.contains_key("GOAL_MARKERS") {
        return Some(BuiltinCheck::GoalStateMatch);
    }
    if constants.contains_key("REQUIRED_KEYS") {
        return Some(BuiltinCheck::JsonRequiredKeys);
    }
    if constants.contains_key("EXPECTED_CALLS") {
        return Some(BuiltinCheck::ToolArgsMatch);
    }
    if constants.contains_key("MAX_LLM_CALLS") {
        return Some(BuiltinCheck::LlmCallBudget);
    }
    if constants.contains_key("MAX_SECONDS") {
        return Some(BuiltinCheck::LatencyBudget);
    }
    if constants.contains_key("MAX_COST") {
        return Some(BuiltinCheck::CostBudget);
    }
    if constants.contains_key("REFERENCE") && constants.contains_key("CASE_INSENSITIVE") {
        return Some(BuiltinCheck::ExactMatch);
    }
    if constants.contains_key("NEEDLE") && constants.contains_key("CASE_INSENSITIVE") {
        return Some(BuiltinCheck::Contains);
    }
    if constants.contains_key("PATTERN") && constants.contains_key("MUST_MATCH") {
        return Some(BuiltinCheck::Regex);
    }
    if constants.contains_key("FIELDS") && source.contains("TYPE_CHECKS") {
        return Some(BuiltinCheck::SchemaFieldConformance);
    }
    if source.contains("output is valid JSON") {
        return Some(BuiltinCheck::OutputIsValidJson);
    }
    if source.contains("no reference tool was called") {
        return Some(BuiltinCheck::ToolSelection);
    }
    None
}

/// Evaluates one deterministic `EvalMatrixRow` against `span` and its `trace` spans.
pub fn evaluate_deterministic(row: &EvalMatrixRow, span: &SpanRecord, trace: &[SpanRecord]) -> Metric {
    let Some(check) = resolve_builtin_check(&row.name, &row.source) else {
        return Metric::abstained(
            &row.name,
            "custom python deterministic script not supported in rust runtime",
        );
    };
    let constants = parse_header_constants(&row.source);
    let outcome = match check {
        BuiltinCheck::OutputIsValidJson => check_output_is_valid_json(span),
        BuiltinCheck::ToolSelection => check_tool_selection(span, trace),
        BuiltinCheck::ExactMatch => check_exact_match(span, &constants),
        BuiltinCheck::Contains => check_contains(span, &constants),
        BuiltinCheck::Regex => check_regex(span, &constants),
        BuiltinCheck::GoalStateMatch => check_goal_state_match(span, &constants),
        BuiltinCheck::JsonRequiredKeys => check_json_required_keys(span, &constants),
        BuiltinCheck::SchemaFieldConformance => check_schema_field_conformance(span, &constants),
        BuiltinCheck::ToolArgsMatch => check_tool_args_match(span, trace, &constants),
        BuiltinCheck::LlmCallBudget => check_llm_call_budget(span, trace, &constants),
        BuiltinCheck::LatencyBudget => check_latency_budget(span, &constants),
        BuiltinCheck::CostBudget => check_cost_budget(span, &constants),
    };

    match outcome {
        CheckOutcome::Abstained(reason) => Metric::abstained(&row.name, reason),
        CheckOutcome::Error(err) => Metric::errored(&row.name, err),
        CheckOutcome::Scored(score, reason) => {
            let clamped = score.clamp(0.0, 1.0);
            let verdict = if (clamped - 1.0).abs() < f64::EPSILON {
                "yes"
            } else if clamped.abs() < f64::EPSILON {
                "no"
            } else {
                ""
            };
            Metric::scored(&row.name, clamped, verdict, reason)
        }
    }
}

enum CheckOutcome {
    Abstained(String),
    Scored(f64, String),
    Error(String),
}

fn bool_outcome(passed: bool, reason: impl Into<String>) -> CheckOutcome {
    CheckOutcome::Scored(if passed { 1.0 } else { 0.0 }, reason.into())
}

fn descendants<'a>(span: &'a SpanRecord, trace: &'a [SpanRecord]) -> Vec<&'a SpanRecord> {
    let mut children_by_parent: HashMap<&str, Vec<&SpanRecord>> = HashMap::new();
    for node in trace {
        if let Some(parent) = node.parent_span_id.as_deref().filter(|p| !p.is_empty()) {
            children_by_parent.entry(parent).or_default().push(node);
        }
    }
    let mut out = Vec::new();
    let mut stack: Vec<&SpanRecord> = children_by_parent
        .get(span.span_id.as_str())
        .cloned()
        .unwrap_or_default();
    let mut visited: HashSet<&str> = HashSet::new();
    visited.insert(span.span_id.as_str());
    while let Some(node) = stack.pop() {
        if !visited.insert(node.span_id.as_str()) {
            continue;
        }
        out.push(node);
        if let Some(kids) = children_by_parent.get(node.span_id.as_str()) {
            stack.extend(kids.iter().copied());
        }
    }
    out
}

fn parse_json_or_fenced(text: &str) -> Result<Value, String> {
    let trimmed = text.trim();
    match serde_json::from_str::<Value>(trimmed) {
        Ok(val) => Ok(val),
        Err(err) => {
            if let Some(caps) = FENCE_RE.captures(trimmed) {
                serde_json::from_str::<Value>(caps[1].trim()).map_err(|e| e.to_string())
            } else {
                Err(err.to_string())
            }
        }
    }
}

fn check_output_is_valid_json(span: &SpanRecord) -> CheckOutcome {
    let output = evidence::read_output(span);
    let mut text = output.trim();
    if !text.starts_with('{') && !text.starts_with('[') {
        let Some(caps) = FENCE_RE.captures(text) else {
            return CheckOutcome::Abstained(String::new());
        };
        let inner = caps.get(1).map(|m| m.as_str().trim()).unwrap_or("");
        if !inner.starts_with('{') && !inner.starts_with('[') {
            return CheckOutcome::Abstained(String::new());
        }
        text = inner;
    }
    match serde_json::from_str::<Value>(text) {
        Ok(_) => bool_outcome(true, "output is valid JSON"),
        Err(err) => bool_outcome(false, format!("output is not valid JSON: {err}")),
    }
}

fn check_tool_selection(span: &SpanRecord, trace: &[SpanRecord]) -> CheckOutcome {
    let expected: BTreeSet<String> = evidence::read_reference(span).into_iter().collect();
    let called: BTreeSet<String> = descendants(span, trace)
        .into_iter()
        .filter(|node| evidence::is_tool(node))
        .map(evidence::tool_name)
        .collect();
    if expected.is_empty() || called.is_empty() {
        return CheckOutcome::Abstained(String::new());
    }
    let hits = called.intersection(&expected).count();
    if hits == 0 {
        return CheckOutcome::Scored(0.0, "no reference tool was called".to_string());
    }
    let precision = hits as f64 / called.len() as f64;
    let recall = hits as f64 / expected.len() as f64;
    let f1 = 2.0 * precision * recall / (precision + recall);
    let f1_rounded = (f1 * 100.0).round() / 100.0;
    let mut reason = format!("F1 {}", trim_float(f1_rounded));
    let missing: Vec<&str> = expected.difference(&called).map(String::as_str).collect();
    let extra: Vec<&str> = called.difference(&expected).map(String::as_str).collect();
    if !missing.is_empty() {
        reason.push_str("; not called: ");
        reason.push_str(&missing.join(", "));
    }
    if !extra.is_empty() {
        reason.push_str("; not in reference: ");
        reason.push_str(&extra.join(", "));
    }
    CheckOutcome::Scored(f1, reason)
}

fn check_exact_match(span: &SpanRecord, constants: &HashMap<String, Value>) -> CheckOutcome {
    let reference = constants
        .get("REFERENCE")
        .and_then(Value::as_str)
        .unwrap_or("");
    let case_insensitive = constants
        .get("CASE_INSENSITIVE")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let output = evidence::read_output(span);
    if reference.is_empty() || output.is_empty() {
        return CheckOutcome::Abstained(String::new());
    }
    let (got, want) = if case_insensitive {
        (output.to_lowercase(), reference.trim().to_lowercase())
    } else {
        (output, reference.trim().to_string())
    };
    if got == want {
        bool_outcome(true, "exact match")
    } else {
        bool_outcome(false, "output differs from the reference")
    }
}

fn check_contains(span: &SpanRecord, constants: &HashMap<String, Value>) -> CheckOutcome {
    let needle = constants
        .get("NEEDLE")
        .and_then(Value::as_str)
        .unwrap_or("");
    let case_insensitive = constants
        .get("CASE_INSENSITIVE")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let output = evidence::read_output(span);
    if needle.is_empty() || output.is_empty() {
        return CheckOutcome::Abstained(String::new());
    }
    let found = if case_insensitive {
        output.to_lowercase().contains(&needle.to_lowercase())
    } else {
        output.contains(needle)
    };
    if found {
        bool_outcome(true, "substring present")
    } else {
        bool_outcome(false, "substring missing")
    }
}

fn check_regex(span: &SpanRecord, constants: &HashMap<String, Value>) -> CheckOutcome {
    let pattern = constants
        .get("PATTERN")
        .and_then(Value::as_str)
        .unwrap_or("");
    let must_match = constants
        .get("MUST_MATCH")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let output = evidence::read_output(span);
    if pattern.is_empty() || output.is_empty() {
        return CheckOutcome::Abstained(String::new());
    }
    let re = match Regex::new(pattern) {
        Ok(r) => r,
        Err(err) => return CheckOutcome::Error(format!("invalid regex {pattern:?}: {err}")),
    };
    let found = re.is_match(&output);
    if found == must_match {
        bool_outcome(true, if found { "pattern matched" } else { "pattern absent" })
    } else {
        bool_outcome(
            false,
            if must_match {
                "pattern absent"
            } else {
                "pattern matched"
            },
        )
    }
}

fn check_goal_state_match(span: &SpanRecord, constants: &HashMap<String, Value>) -> CheckOutcome {
    let markers: Vec<String> = constants
        .get("GOAL_MARKERS")
        .and_then(Value::as_array)
        .map(|arr| arr.iter().map(scalar_to_string).collect())
        .unwrap_or_default();
    let output = evidence::read_output(span).to_lowercase();
    if markers.is_empty() || output.is_empty() {
        return CheckOutcome::Abstained(String::new());
    }
    let missing: Vec<&str> = markers
        .iter()
        .filter(|m| !output.contains(&m.to_lowercase()))
        .map(String::as_str)
        .collect();
    let found = markers.len() - missing.len();
    let mut reason = format!("{found}/{} goal markers present", markers.len());
    if !missing.is_empty() {
        reason.push_str("; missing: ");
        reason.push_str(&missing.join(", "));
        return bool_outcome(false, reason);
    }
    bool_outcome(true, reason)
}

fn records_carry(items: &[Value], key: &str) -> bool {
    let records: Vec<&Map<String, Value>> = items.iter().filter_map(Value::as_object).collect();
    !records.is_empty() && records.iter().all(|rec| rec.contains_key(key))
}

fn has_key(parsed: &Value, key: &str) -> bool {
    match parsed {
        Value::Array(items) => records_carry(items, key),
        Value::Object(map) => {
            if map.contains_key(key) {
                return true;
            }
            for val in map.values() {
                if let Some(obj) = val.as_object()
                    && obj.contains_key(key)
                {
                    return true;
                }
                if let Some(arr) = val.as_array()
                    && records_carry(arr, key)
                {
                    return true;
                }
            }
            false
        }
        _ => false,
    }
}

fn check_json_required_keys(span: &SpanRecord, constants: &HashMap<String, Value>) -> CheckOutcome {
    let required: Vec<String> = constants
        .get("REQUIRED_KEYS")
        .and_then(Value::as_array)
        .map(|arr| arr.iter().map(scalar_to_string).collect())
        .unwrap_or_default();
    let output = evidence::read_output(span);
    if required.is_empty() || output.is_empty() {
        return CheckOutcome::Abstained(String::new());
    }
    let parsed = match parse_json_or_fenced(&output) {
        Ok(val) => val,
        Err(_) => return bool_outcome(false, "output is not valid JSON"),
    };
    let is_empty_rejection = match &parsed {
        Value::Null => true,
        Value::Object(m) => m.is_empty(),
        Value::Array(a) => a.is_empty(),
        _ => false,
    };
    if is_empty_rejection {
        return CheckOutcome::Abstained(String::new());
    }
    let missing: Vec<&str> = required
        .iter()
        .filter(|k| !has_key(&parsed, k))
        .map(String::as_str)
        .collect();
    if !missing.is_empty() {
        return bool_outcome(false, format!("missing keys: {}", missing.join(", ")));
    }
    bool_outcome(true, "all required keys present")
}

fn values_of<'a>(parsed: &'a Value, name: &str) -> Vec<&'a Value> {
    match parsed {
        Value::Array(items) => {
            let records: Vec<&Map<String, Value>> =
                items.iter().filter_map(Value::as_object).collect();
            if !records.is_empty() && records.iter().all(|rec| rec.contains_key(name)) {
                return records.into_iter().map(|rec| &rec[name]).collect();
            }
            Vec::new()
        }
        Value::Object(map) => {
            if let Some(val) = map.get(name) {
                return vec![val];
            }
            for val in map.values() {
                if let Some(obj) = val.as_object()
                    && let Some(inner) = obj.get(name)
                {
                    return vec![inner];
                }
                if val.is_array() {
                    let nested = values_of(val, name);
                    if !nested.is_empty() {
                        return nested;
                    }
                }
            }
            Vec::new()
        }
        _ => Vec::new(),
    }
}

fn field_violation(value: &Value, rules: &Map<String, Value>) -> Option<String> {
    if value.is_null() {
        return if rules
            .get("nullable")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            None
        } else {
            Some("null but not nullable".to_string())
        };
    }

    if let Some(expected_type) = rules.get("type").and_then(Value::as_str) {
        let ok = match expected_type {
            "number" => value.is_number(),
            "integer" => value.is_i64() || value.is_u64(),
            "string" => value.is_string(),
            "boolean" => value.is_boolean(),
            "array" => value.is_array(),
            "object" => value.is_object(),
            _ => true,
        };
        if !ok {
            return Some(format!("expected {expected_type}"));
        }
    }

    if let Some(enum_arr) = rules.get("enum").and_then(Value::as_array)
        && !enum_arr.is_empty()
        && let Some(s) = value.as_str()
    {
        let allowed: BTreeSet<String> = enum_arr
            .iter()
            .map(|item| scalar_to_string(item).trim().to_lowercase())
            .collect();
        if !allowed.contains(&s.trim().to_lowercase()) {
            let formatted: Vec<String> = allowed.iter().map(|a| format!("'{a}'")).collect();
            return Some(format!("'{s}' not in [{}]", formatted.join(", ")));
        }
    }

    if let Some(num) = value.as_f64() {
        if let Some(low) = rules.get("min").and_then(Value::as_f64)
            && num < low
        {
            return Some(format!("{num} below minimum {low}"));
        }
        if let Some(high) = rules.get("max").and_then(Value::as_f64)
            && num > high
        {
            return Some(format!("{num} above maximum {high}"));
        }
    }

    if let Some(pattern) = rules.get("pattern").and_then(Value::as_str)
        && !pattern.is_empty()
        && let Some(s) = value.as_str()
        && let Ok(re) = Regex::new(pattern)
        && !re.is_match(s)
    {
        return Some(format!("'{s}' does not match '{pattern}'"));
    }

    None
}

fn check_schema_field_conformance(
    span: &SpanRecord,
    constants: &HashMap<String, Value>,
) -> CheckOutcome {
    let Some(fields) = constants.get("FIELDS").and_then(Value::as_object) else {
        return CheckOutcome::Abstained(String::new());
    };
    let output = evidence::read_output(span);
    if fields.is_empty() || output.is_empty() {
        return CheckOutcome::Abstained(String::new());
    }
    let parsed = match parse_json_or_fenced(&output) {
        Ok(val) => val,
        Err(_) => return CheckOutcome::Scored(0.0, "output is not valid JSON".to_string()),
    };

    let mut checked = 0usize;
    let mut failures = Vec::new();
    for (name, rules_val) in fields {
        let Some(rules) = rules_val.as_object() else {
            continue;
        };
        let values = values_of(&parsed, name);
        if values.is_empty() {
            continue;
        }
        checked += 1;
        if let Some(reason) = values.iter().find_map(|v| field_violation(v, rules)) {
            failures.push(format!("{name}: {reason}"));
        }
    }
    if checked == 0 {
        return CheckOutcome::Abstained(String::new());
    }
    let passed = checked - failures.len();
    let mut reason = format!("{passed}/{checked} present fields conform");
    if !failures.is_empty() {
        reason.push_str("; ");
        reason.push_str(&failures.join("; "));
    }
    CheckOutcome::Scored(passed as f64 / checked as f64, reason)
}

fn arguments_of(node: &SpanRecord) -> Map<String, Value> {
    let mut args = Map::new();
    if let Some(attrs) = node.attributes.as_object() {
        for (k, v) in attrs {
            if let Some(rest) = k.strip_prefix(evidence::ARG_PREFIX) {
                args.insert(rest.to_string(), v.clone());
            }
        }
    }
    if !args.is_empty() {
        return args;
    }
    let input = evidence::read_input(node);
    match serde_json::from_str::<Value>(&input) {
        Ok(Value::Object(map)) => map,
        _ => Map::new(),
    }
}

fn json_values_equal(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(na), Value::Number(nb)) => {
            na.as_f64().zip(nb.as_f64()).is_some_and(|(x, y)| x == y)
        }
        (Value::Array(aa), Value::Array(ab)) => {
            aa.len() == ab.len()
                && aa
                    .iter()
                    .zip(ab.iter())
                    .all(|(x, y)| json_values_equal(x, y))
        }
        (Value::Object(ma), Value::Object(mb)) => {
            ma.len() == mb.len()
                && ma
                    .iter()
                    .all(|(k, va)| mb.get(k).is_some_and(|vb| json_values_equal(va, vb)))
        }
        _ => a == b,
    }
}

fn args_match(actual: &Map<String, Value>, expected: &Map<String, Value>, mode: &str) -> bool {
    match mode {
        "subset" => expected
            .iter()
            .all(|(k, v)| actual.get(k).is_some_and(|av| json_values_equal(av, v))),
        "superset" => actual
            .iter()
            .all(|(k, v)| expected.get(k).is_some_and(|ev| json_values_equal(ev, v))),
        _ => {
            actual.len() == expected.len()
                && expected
                    .iter()
                    .all(|(k, v)| actual.get(k).is_some_and(|av| json_values_equal(av, v)))
        }
    }
}

fn check_tool_args_match(
    span: &SpanRecord,
    trace: &[SpanRecord],
    constants: &HashMap<String, Value>,
) -> CheckOutcome {
    let Some(expected_calls) = constants.get("EXPECTED_CALLS").and_then(Value::as_array) else {
        return CheckOutcome::Abstained(String::new());
    };
    let mode = constants
        .get("MODE")
        .and_then(Value::as_str)
        .unwrap_or("subset");
    let calls: Vec<(String, Map<String, Value>)> = descendants(span, trace)
        .into_iter()
        .filter(|node| evidence::is_tool(node))
        .map(|node| (evidence::tool_name(node), arguments_of(node)))
        .collect();
    if expected_calls.is_empty() || calls.is_empty() {
        return CheckOutcome::Abstained(String::new());
    }
    let empty_map = Map::new();
    let mut unmatched = Vec::new();
    for expected in expected_calls {
        let Some(exp_obj) = expected.as_object() else {
            continue;
        };
        let exp_name = exp_obj.get("name").and_then(Value::as_str).unwrap_or("");
        let exp_args = exp_obj
            .get("arguments")
            .and_then(Value::as_object)
            .unwrap_or(&empty_map);
        let ok = calls
            .iter()
            .any(|(called, actual)| called == exp_name && args_match(actual, exp_args, mode));
        if !ok {
            unmatched.push(exp_name.to_string());
        }
    }
    let total = expected_calls.len();
    let matched = total - unmatched.len();
    let mut reason = format!("{matched}/{total} expected calls matched");
    if !unmatched.is_empty() {
        reason.push_str("; unmatched: ");
        reason.push_str(&unmatched.join(", "));
    }
    CheckOutcome::Scored(matched as f64 / total as f64, reason)
}

fn check_llm_call_budget(
    span: &SpanRecord,
    trace: &[SpanRecord],
    constants: &HashMap<String, Value>,
) -> CheckOutcome {
    let Some(max_calls) = constants.get("MAX_LLM_CALLS").and_then(Value::as_u64) else {
        return CheckOutcome::Abstained(String::new());
    };
    let mut count = u64::from(evidence::is_llm(span));
    for node in descendants(span, trace) {
        count += u64::from(evidence::is_llm(node));
    }
    if count == 0 {
        return CheckOutcome::Abstained(String::new());
    }
    bool_outcome(
        count <= max_calls,
        format!("{count} llm calls, budget {max_calls}"),
    )
}

fn check_latency_budget(span: &SpanRecord, constants: &HashMap<String, Value>) -> CheckOutcome {
    let Some(max_seconds) = constants.get("MAX_SECONDS").and_then(Value::as_f64) else {
        return CheckOutcome::Abstained(String::new());
    };
    let dur = evidence::seconds(span);
    if dur <= 0.0 {
        return CheckOutcome::Abstained(String::new());
    }
    let rounded = (dur * 1000.0).round() / 1000.0;
    bool_outcome(
        dur <= max_seconds,
        format!("{}s, budget {}s", trim_float(rounded), trim_float(max_seconds)),
    )
}

fn check_cost_budget(span: &SpanRecord, constants: &HashMap<String, Value>) -> CheckOutcome {
    let Some(max_cost) = constants.get("MAX_COST").and_then(Value::as_f64) else {
        return CheckOutcome::Abstained(String::new());
    };
    let Some(cost) = evidence::cost(span) else {
        return CheckOutcome::Abstained(String::new());
    };
    bool_outcome(
        cost <= max_cost,
        format!("${}, budget ${}", trim_float(cost), trim_float(max_cost)),
    )
}

fn scalar_to_string(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

fn trim_float(v: f64) -> String {
    let s = format!("{v}");
    if s.contains('.') {
        s.trim_end_matches('0').trim_end_matches('.').to_string()
    } else {
        s
    }
}

/// Parses top-of-file `CONSTANT = <python_literal>` assignments above the first `def `
/// in a Python check script. Supports Python literals (`None`, `True`, `False`, numbers,
/// single/double/raw strings, tuples, lists, dicts, comments, multi-line expressions).
pub fn parse_header_constants(source: &str) -> HashMap<String, Value> {
    let header = if source.starts_with("def ") {
        ""
    } else if let Some(idx) = source.find("\ndef ") {
        &source[..idx]
    } else {
        source
    };

    let mut out = HashMap::new();
    let lines: Vec<&str> = header.lines().collect();
    let mut i = 0;
    while i < lines.len() {
        let trimmed = lines[i].trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            i += 1;
            continue;
        }
        // Skip module docstrings.
        if trimmed.starts_with("\"\"\"") || trimmed.starts_with("'''") {
            let quote = &trimmed[..3];
            if trimmed.len() >= 6 && trimmed[3..].contains(quote) {
                i += 1;
                continue;
            }
            i += 1;
            while i < lines.len() && !lines[i].contains(quote) {
                i += 1;
            }
            i += 1;
            continue;
        }

        if let Some((lhs, rhs)) = trimmed.split_once('=') {
            let name = lhs.trim();
            if is_const_ident(name) && !rhs.starts_with('=') {
                let mut expr = rhs.trim().to_string();
                let mut depth = bracket_balance(&expr);
                while depth > 0 && i + 1 < lines.len() {
                    i += 1;
                    expr.push('\n');
                    expr.push_str(lines[i]);
                    depth = bracket_balance(&expr);
                }
                if let Some(val) = parse_py_literal(&expr) {
                    out.insert(name.to_string(), val);
                }
            }
        }
        i += 1;
    }
    out
}

fn is_const_ident(name: &str) -> bool {
    !name.is_empty()
        && name.as_bytes()[0].is_ascii_uppercase()
        && name
            .bytes()
            .all(|b| b.is_ascii_uppercase() || b == b'_' || b.is_ascii_digit())
}

fn bracket_balance(s: &str) -> i32 {
    let mut depth = 0i32;
    let bytes = s.as_bytes();
    let mut i = 0;
    let mut in_quote: Option<u8> = None;
    while i < bytes.len() {
        let b = bytes[i];
        if let Some(q) = in_quote {
            if b == b'\\' {
                i += 2;
                continue;
            }
            if b == q {
                in_quote = None;
            }
            i += 1;
            continue;
        }
        match b {
            b'#' => {
                while i < bytes.len() && bytes[i] != b'\n' {
                    i += 1;
                }
            }
            b'\'' | b'"' => in_quote = Some(b),
            b'(' | b'[' | b'{' => depth += 1,
            b')' | b']' | b'}' => depth -= 1,
            _ => {}
        }
        i += 1;
    }
    depth
}

struct PyParser<'a> {
    src: &'a [u8],
    pos: usize,
}

impl<'a> PyParser<'a> {
    fn new(input: &'a str) -> Self {
        Self {
            src: input.as_bytes(),
            pos: 0,
        }
    }

    fn skip_ws_and_comments(&mut self) {
        while self.pos < self.src.len() {
            match self.src[self.pos] {
                b' ' | b'\t' | b'\r' | b'\n' => self.pos += 1,
                b'#' => {
                    while self.pos < self.src.len() && self.src[self.pos] != b'\n' {
                        self.pos += 1;
                    }
                }
                _ => break,
            }
        }
    }

    fn peek(&self) -> Option<u8> {
        self.src.get(self.pos).copied()
    }

    fn parse_value(&mut self) -> Option<Value> {
        self.skip_ws_and_comments();
        let b = self.peek()?;
        match b {
            b'[' => self.parse_sequence(b']'),
            b'(' => self.parse_sequence(b')'),
            b'{' => self.parse_dict(),
            b'\'' | b'"' => self.parse_string(false),
            b'r' | b'R' if matches!(self.src.get(self.pos + 1), Some(b'\'' | b'"')) => {
                self.pos += 1;
                self.parse_string(true)
            }
            b'-' | b'+' | b'0'..=b'9' => self.parse_number(),
            _ => self.parse_keyword(),
        }
    }

    fn parse_keyword(&mut self) -> Option<Value> {
        let start = self.pos;
        while self.pos < self.src.len() && self.src[self.pos].is_ascii_alphabetic() {
            self.pos += 1;
        }
        match std::str::from_utf8(&self.src[start..self.pos]).ok()? {
            "None" => Some(Value::Null),
            "True" => Some(Value::Bool(true)),
            "False" => Some(Value::Bool(false)),
            _ => None,
        }
    }

    fn parse_number(&mut self) -> Option<Value> {
        let start = self.pos;
        if matches!(self.peek(), Some(b'-' | b'+')) {
            self.pos += 1;
        }
        let mut is_float = false;
        while let Some(b) = self.peek() {
            match b {
                b'0'..=b'9' | b'_' => self.pos += 1,
                b'.' | b'e' | b'E' => {
                    is_float = true;
                    self.pos += 1;
                    if matches!(b, b'e' | b'E') && matches!(self.peek(), Some(b'-' | b'+')) {
                        self.pos += 1;
                    }
                }
                _ => break,
            }
        }
        let raw = std::str::from_utf8(&self.src[start..self.pos])
            .ok()?
            .replace('_', "");
        if is_float {
            let f = raw.parse::<f64>().ok()?;
            serde_json::Number::from_f64(f).map(Value::Number)
        } else {
            raw.parse::<i64>()
                .ok()
                .map(|n| Value::Number(n.into()))
        }
    }

    fn parse_string(&mut self, raw: bool) -> Option<Value> {
        let quote = self.peek()?;
        let triple = self.src.get(self.pos..self.pos + 3) == Some(&[quote, quote, quote]);
        self.pos += if triple { 3 } else { 1 };
        let mut bytes = Vec::new();
        while self.pos < self.src.len() {
            if triple {
                if self.src.get(self.pos..self.pos + 3) == Some(&[quote, quote, quote]) {
                    self.pos += 3;
                    return String::from_utf8(bytes).ok().map(Value::String);
                }
            } else if self.src[self.pos] == quote {
                self.pos += 1;
                return String::from_utf8(bytes).ok().map(Value::String);
            }
            if !raw && self.src[self.pos] == b'\\' && self.pos + 1 < self.src.len() {
                self.pos += 1;
                match self.src[self.pos] {
                    b'n' => bytes.push(b'\n'),
                    b'r' => bytes.push(b'\r'),
                    b't' => bytes.push(b'\t'),
                    b'\\' => bytes.push(b'\\'),
                    b'\'' => bytes.push(b'\''),
                    b'"' => bytes.push(b'"'),
                    other => {
                        bytes.push(b'\\');
                        bytes.push(other);
                    }
                }
                self.pos += 1;
            } else {
                bytes.push(self.src[self.pos]);
                self.pos += 1;
            }
        }
        None
    }

    fn parse_sequence(&mut self, close: u8) -> Option<Value> {
        self.pos += 1; // opening '[' or '('
        let mut items = Vec::new();
        loop {
            self.skip_ws_and_comments();
            if self.peek() == Some(close) {
                self.pos += 1;
                return Some(Value::Array(items));
            }
            items.push(self.parse_value()?);
            self.skip_ws_and_comments();
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b) if b == close => {
                    self.pos += 1;
                    return Some(Value::Array(items));
                }
                _ => return None,
            }
        }
    }

    fn parse_dict(&mut self) -> Option<Value> {
        self.pos += 1; // '{'
        let mut map = Map::new();
        loop {
            self.skip_ws_and_comments();
            if self.peek() == Some(b'}') {
                self.pos += 1;
                return Some(Value::Object(map));
            }
            let key = match self.parse_value()? {
                Value::String(s) => s,
                other => other.to_string(),
            };
            self.skip_ws_and_comments();
            if self.peek() != Some(b':') {
                return None;
            }
            self.pos += 1;
            let val = self.parse_value()?;
            map.insert(key, val);
            self.skip_ws_and_comments();
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b'}') => {
                    self.pos += 1;
                    return Some(Value::Object(map));
                }
                _ => return None,
            }
        }
    }
}

fn parse_py_literal(input: &str) -> Option<Value> {
    let mut parser = PyParser::new(input);
    let val = parser.parse_value()?;
    parser.skip_ws_and_comments();
    if parser.pos == parser.src.len() {
        Some(val)
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;
    use trace_types::SpanUsage;

    use super::*;

    fn span_with(
        id: &str,
        parent: Option<&str>,
        name: &str,
        attrs: Value,
        duration_ns: i64,
        usage: SpanUsage,
    ) -> SpanRecord {
        SpanRecord {
            span_id: id.into(),
            trace_id: "t1".into(),
            parent_span_id: parent.map(ToString::to_string),
            name: name.into(),
            kind: 1,
            start_time_ns: 0,
            end_time_ns: duration_ns,
            duration_ns,
            status_code: 1,
            status_message: String::new(),
            service_name: "svc".into(),
            resource_attrs: json!({}),
            scope_name: String::new(),
            scope_version: String::new(),
            attributes: attrs,
            events: json!([]),
            links: json!([]),
            usage,
            received_at_ms: 1_000,
        }
    }

    fn row(name: &str, source: &str) -> EvalMatrixRow {
        EvalMatrixRow {
            id: None,
            project_id: "p1".into(),
            capability_id: None,
            name: name.into(),
            row_type: EvalRowType::Deterministic,
            source: source.into(),
            span_type: String::new(),
            span_name: String::new(),
            enabled: true,
            judge_options: None,
        }
    }

    #[test]
    fn output_is_valid_json_handles_plain_fenced_and_invalid() {
        let r = row("output_is_valid_json", "");
        let plain = span_with("s1", None, "a", json!({"overmind.output": "hello"}), 0, SpanUsage::default());
        assert_eq!(evaluate_deterministic(&r, &plain, &[]).verdict, "abstain");

        let valid = span_with(
            "s2",
            None,
            "a",
            json!({"overmind.output": "```json\n{\"ok\": true}\n```"}),
            0,
            SpanUsage::default(),
        );
        assert_eq!(evaluate_deterministic(&r, &valid, &[]).score, Some(1.0));

        let broken = span_with(
            "s3",
            None,
            "a",
            json!({"overmind.output": "{\"ok\": }"}),
            0,
            SpanUsage::default(),
        );
        let m = evaluate_deterministic(&r, &broken, &[]);
        assert_eq!(m.score, Some(0.0));
        assert!(m.reason.contains("output is not valid JSON"));
    }

    #[test]
    fn tool_selection_computes_f1_over_descendants() {
        let root = span_with(
            "r",
            None,
            "agent",
            json!({"overmind.reference_trajectory": ["search", "book"]}),
            0,
            SpanUsage::default(),
        );
        let t1 = span_with(
            "t1",
            Some("r"),
            "search",
            json!({"overmind.span.type": "tool_call"}),
            0,
            SpanUsage::default(),
        );
        let t2 = span_with(
            "t2",
            Some("r"),
            "cancel",
            json!({"overmind.span.type": "tool_call"}),
            0,
            SpanUsage::default(),
        );
        let r = row("tool_selection", "");
        let m = evaluate_deterministic(&r, &root, &[root.clone(), t1, t2]);
        assert!((m.score.unwrap() - 0.5).abs() < 1e-9);
        assert!(m.reason.contains("not called: book"));
        assert!(m.reason.contains("not in reference: cancel"));
    }

    #[test]
    fn exact_contains_regex_and_goal_state_match() {
        let s = span_with(
            "s1",
            None,
            "llm",
            json!({"overmind.output": "Order #42 confirmed for Lisbon"}),
            0,
            SpanUsage::default(),
        );
        let exact = evaluate_deterministic(
            &row("exact_match", "REFERENCE = 'order #42 confirmed for lisbon'\nCASE_INSENSITIVE = True\ndef evaluate(span): pass"),
            &s,
            &[],
        );
        assert_eq!(exact.score, Some(1.0));

        let contains = evaluate_deterministic(
            &row("contains", "NEEDLE = 'Lisbon'\nCASE_INSENSITIVE = False\ndef evaluate(span): pass"),
            &s,
            &[],
        );
        assert_eq!(contains.score, Some(1.0));

        let regex_gate = evaluate_deterministic(
            &row("regex", "PATTERN = r'error|panic'\nMUST_MATCH = False\ndef evaluate(span): pass"),
            &s,
            &[],
        );
        assert_eq!(regex_gate.score, Some(1.0));
        assert_eq!(regex_gate.reason, "pattern absent");

        let goals = evaluate_deterministic(
            &row("goal_state_match", "GOAL_MARKERS = ('confirmed', 'lisbon', 'receipt')\ndef evaluate(span): pass"),
            &s,
            &[],
        );
        assert_eq!(goals.score, Some(0.0));
        assert!(goals.reason.contains("2/3 goal markers present; missing: receipt"));
    }

    #[test]
    fn json_required_keys_and_schema_field_conformance() {
        let s = span_with(
            "s1",
            None,
            "llm",
            json!({"overmind.output": r#"{"result": {"status": "OPEN", "total": -5}}"#}),
            0,
            SpanUsage::default(),
        );
        let keys = evaluate_deterministic(
            &row("json_required_keys", "REQUIRED_KEYS = ('status', 'total')\ndef evaluate(span): pass"),
            &s,
            &[],
        );
        assert_eq!(keys.score, Some(1.0));

        let schema = evaluate_deterministic(
            &row(
                "schema_field_conformance",
                "FIELDS = {'status': {'enum': ['open', 'closed']}, 'total': {'type': 'number', 'min': 0}}\ndef evaluate(span): pass",
            ),
            &s,
            &[],
        );
        assert_eq!(schema.score, Some(0.5));
        assert!(schema.reason.contains("1/2 present fields conform"));
        assert!(schema.reason.contains("total: -5 below minimum 0"));
    }

    #[test]
    fn tool_args_and_budgets() {
        let root = span_with(
            "r",
            None,
            "workflow",
            json!({"overmind.span.type": "workflow"}),
            0,
            SpanUsage::default(),
        );
        let llm = span_with(
            "l1",
            Some("r"),
            "chat",
            json!({"overmind.span.type": "llm_call"}),
            1_500_000_000,
            SpanUsage {
                cost: Some(0.02),
                ..SpanUsage::default()
            },
        );
        let tool = span_with(
            "t1",
            Some("r"),
            "search_flights",
            json!({
                "overmind.span.type": "tool_call",
                "overmind.arg.destination": "LIS",
                "overmind.arg.adults": 2
            }),
            0,
            SpanUsage::default(),
        );
        let trace = vec![root.clone(), llm.clone(), tool];

        let args = evaluate_deterministic(
            &row(
                "tool_args_match",
                "EXPECTED_CALLS = ({'name': 'search_flights', 'arguments': {'destination': 'LIS'}},)\nMODE = 'subset'\ndef evaluate(span): pass",
            ),
            &root,
            &trace,
        );
        assert_eq!(args.score, Some(1.0));

        let calls = evaluate_deterministic(
            &row("llm_call_budget", "MAX_LLM_CALLS = 1\ndef evaluate(span): pass"),
            &root,
            &trace,
        );
        assert_eq!(calls.score, Some(1.0));

        let latency = evaluate_deterministic(
            &row("latency_budget", "MAX_SECONDS = 1.0\ndef evaluate(span): pass"),
            &llm,
            &trace,
        );
        assert_eq!(latency.score, Some(0.0));
        assert_eq!(latency.reason, "1.5s, budget 1s");

        let cost = evaluate_deterministic(
            &row("cost_budget", "MAX_COST = 0.05\ndef evaluate(span): pass"),
            &llm,
            &trace,
        );
        assert_eq!(cost.score, Some(1.0));
    }
}
