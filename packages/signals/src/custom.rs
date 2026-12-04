use std::collections::BTreeMap;
use std::fmt;

use regex::{Regex, RegexBuilder};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use trace_types::{
    SpanRecord, UsageTotals,
    semconv::{ERROR_TYPE, GEN_AI_TOOL_NAME, OVERMIND_SPAN_TYPE},
};

use crate::{
    model::{RecommendedAction, SignalCatalogItem, SignalSeverity, clip_and_redact},
    rules::{
        RuleContext, RuleHit, attr, attr_str, build_details, group_wall_clock_ms, is_builtin,
        is_error_span, is_llm_span, is_tool_span, round2, span_input_text, span_input_tokens,
        span_model, span_output_text, span_output_tokens, tool_name_for_span, value_as_f64,
        value_as_non_empty_text,
    },
};

const MAX_SLUG_LEN: usize = 64;
const MAX_TITLE_LEN: usize = 120;
const MAX_CONDITIONS: usize = 20;
const REGEX_SIZE_LIMIT: usize = 1 << 20;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CustomSignalError {
    Validation(String),
    AlreadyExists(String),
    NotFound(String),
}

impl fmt::Display for CustomSignalError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Validation(msg) | Self::AlreadyExists(msg) | Self::NotFound(msg) => {
                f.write_str(msg)
            }
        }
    }
}

impl std::error::Error for CustomSignalError {}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum CustomSignalScope {
    Span,
    Trace,
}

impl CustomSignalScope {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Span => "span",
            Self::Trace => "trace",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "span" => Some(Self::Span),
            "trace" => Some(Self::Trace),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum MatchMode {
    All,
    Any,
}

impl MatchMode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::All => "all",
            Self::Any => "any",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "all" | "and" => Some(Self::All),
            "any" | "or" => Some(Self::Any),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ConditionOp {
    Gt,
    Gte,
    Lt,
    Lte,
    Eq,
    Neq,
    Contains,
    NotContains,
    Regex,
    Exists,
    NotExists,
}

impl ConditionOp {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Gt => "gt",
            Self::Gte => "gte",
            Self::Lt => "lt",
            Self::Lte => "lte",
            Self::Eq => "eq",
            Self::Neq => "neq",
            Self::Contains => "contains",
            Self::NotContains => "not_contains",
            Self::Regex => "regex",
            Self::Exists => "exists",
            Self::NotExists => "not_exists",
        }
    }

    pub fn symbol(self) -> &'static str {
        match self {
            Self::Gt => ">",
            Self::Gte => ">=",
            Self::Lt => "<",
            Self::Lte => "<=",
            Self::Eq => "=",
            Self::Neq => "!=",
            Self::Contains => "contains",
            Self::NotContains => "not contains",
            Self::Regex => "matches",
            Self::Exists => "exists",
            Self::NotExists => "does not exist",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "gt" => Some(Self::Gt),
            "gte" => Some(Self::Gte),
            "lt" => Some(Self::Lt),
            "lte" => Some(Self::Lte),
            "eq" => Some(Self::Eq),
            "neq" => Some(Self::Neq),
            "contains" => Some(Self::Contains),
            "not_contains" => Some(Self::NotContains),
            "regex" => Some(Self::Regex),
            "exists" => Some(Self::Exists),
            "not_exists" => Some(Self::NotExists),
            _ => None,
        }
    }

    fn is_numeric_ordering(self) -> bool {
        matches!(self, Self::Gt | Self::Gte | Self::Lt | Self::Lte)
    }

    fn is_string_only(self) -> bool {
        matches!(self, Self::Contains | Self::NotContains | Self::Regex)
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct CustomSignalFilters {
    #[serde(default)]
    pub service_name: String,
    #[serde(default)]
    pub span_type: String,
    #[serde(default)]
    pub span_name_contains: String,
    #[serde(default)]
    pub model_contains: String,
}

impl CustomSignalFilters {
    pub fn is_empty(&self) -> bool {
        self.service_name.trim().is_empty()
            && self.span_type.trim().is_empty()
            && self.span_name_contains.trim().is_empty()
            && self.model_contains.trim().is_empty()
    }

    pub fn matches_span(&self, span: &SpanRecord) -> bool {
        let svc = self.service_name.trim();
        if !svc.is_empty() && !span.service_name.eq_ignore_ascii_case(svc) {
            return false;
        }
        let st = self.span_type.trim();
        if !st.is_empty()
            && !attr_str(span, OVERMIND_SPAN_TYPE)
                .is_some_and(|v| v.eq_ignore_ascii_case(st))
        {
            return false;
        }
        let name_needle = self.span_name_contains.trim();
        if !name_needle.is_empty()
            && !span
                .name
                .to_ascii_lowercase()
                .contains(&name_needle.to_ascii_lowercase())
        {
            return false;
        }
        let model_needle = self.model_contains.trim();
        if !model_needle.is_empty() {
            let Some(model) = span_model(span) else {
                return false;
            };
            if !model
                .to_ascii_lowercase()
                .contains(&model_needle.to_ascii_lowercase())
            {
                return false;
            }
        }
        true
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CustomCondition {
    pub field: String,
    pub op: ConditionOp,
    #[serde(default)]
    pub value: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CustomSignalSpec {
    pub scope: CustomSignalScope,
    #[serde(default)]
    pub filters: CustomSignalFilters,
    pub match_mode: MatchMode,
    pub conditions: Vec<CustomCondition>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CustomSignalDef {
    pub signal_type: String,
    pub title: String,
    pub description: String,
    pub severity: SignalSeverity,
    pub remedy: String,
    pub enabled: bool,
    pub spec: CustomSignalSpec,
    pub created_at_ns: i64,
    pub updated_at_ns: i64,
}

impl CustomSignalDef {
    pub fn to_catalog_item(&self) -> SignalCatalogItem {
        SignalCatalogItem {
            signal_type: self.signal_type.clone(),
            title: self.title.clone(),
            description: self.description.clone(),
            category: "custom".into(),
            severity: self.severity,
            default_enabled: self.enabled,
            default_params: json!({}),
            remedy: self.remedy.clone(),
            is_custom: true,
            spec: Some(self.spec.clone()),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CustomSignalSampleMatch {
    pub trace_id: String,
    pub service_name: String,
    pub summary: String,
    pub why: String,
    pub evidence_count: usize,
    pub occurred_at_ns: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CustomSignalTestResult {
    pub matched_groups: usize,
    pub scanned_groups: usize,
    pub samples: Vec<CustomSignalSampleMatch>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum FieldKind {
    Numeric,
    Text,
    Dynamic,
}

fn span_field_kind(field: &str) -> Option<FieldKind> {
    if let Some(attr_key) = field.strip_prefix("attr:") {
        return (!attr_key.trim().is_empty()).then_some(FieldKind::Dynamic);
    }
    match field {
        "duration_ms" | "input_tokens" | "output_tokens" | "total_tokens" | "cost_usd"
        | "status_code" => Some(FieldKind::Numeric),
        "span_name" | "span_type" | "model" | "service_name" | "input" | "output"
        | "status_message" | "error_type" | "tool_name" => Some(FieldKind::Text),
        _ => None,
    }
}

fn trace_field_kind(field: &str) -> Option<FieldKind> {
    match field {
        "trace_duration_ms"
        | "trace_cost_usd"
        | "trace_total_tokens"
        | "trace_input_tokens"
        | "trace_output_tokens"
        | "span_count"
        | "llm_call_count"
        | "tool_call_count"
        | "error_span_count"
        | "max_tool_repeats" => Some(FieldKind::Numeric),
        _ => None,
    }
}

fn compile_regex(pattern: &str) -> Result<Regex, CustomSignalError> {
    RegexBuilder::new(pattern)
        .size_limit(REGEX_SIZE_LIMIT)
        .dfa_size_limit(REGEX_SIZE_LIMIT)
        .build()
        .map_err(|err| CustomSignalError::Validation(format!("invalid regex `{pattern}`: {err}")))
}

fn parse_finite_f64(value: &str, field: &str, op: ConditionOp) -> Result<f64, CustomSignalError> {
    let trimmed = value.trim();
    let num = trimmed.parse::<f64>().map_err(|_| {
        CustomSignalError::Validation(format!(
            "condition `{field} {}` requires a numeric value, got `{value}`",
            op.as_str()
        ))
    })?;
    if !num.is_finite() {
        return Err(CustomSignalError::Validation(format!(
            "condition `{field} {}` requires a finite numeric value",
            op.as_str()
        )));
    }
    Ok(num)
}

pub fn validate_signal_slug(slug: &str) -> Result<(), CustomSignalError> {
    let trimmed = slug.trim();
    if trimmed.is_empty() {
        return Err(CustomSignalError::Validation(
            "signal_type must not be empty".into(),
        ));
    }
    if trimmed.len() > MAX_SLUG_LEN {
        return Err(CustomSignalError::Validation(format!(
            "signal_type must be at most {MAX_SLUG_LEN} characters"
        )));
    }
    let bytes = trimmed.as_bytes();
    let valid_first = bytes[0].is_ascii_lowercase() || bytes[0].is_ascii_digit();
    let valid_rest = bytes.iter().all(|b| {
        b.is_ascii_lowercase() || b.is_ascii_digit() || *b == b'_' || *b == b'-'
    });
    if !valid_first || !valid_rest {
        return Err(CustomSignalError::Validation(
            "signal_type must match [a-z0-9][a-z0-9_-]*".into(),
        ));
    }
    if is_builtin(trimmed) {
        return Err(CustomSignalError::Validation(format!(
            "signal_type `{trimmed}` is reserved by a built-in signal"
        )));
    }
    Ok(())
}

pub fn validate_custom_spec(spec: &CustomSignalSpec) -> Result<(), CustomSignalError> {
    if spec.conditions.is_empty() {
        return Err(CustomSignalError::Validation(
            "at least one condition is required".into(),
        ));
    }
    if spec.conditions.len() > MAX_CONDITIONS {
        return Err(CustomSignalError::Validation(format!(
            "at most {MAX_CONDITIONS} conditions are allowed"
        )));
    }

    for (idx, cond) in spec.conditions.iter().enumerate() {
        let field = cond.field.trim();
        if field.is_empty() {
            return Err(CustomSignalError::Validation(format!(
                "condition #{} has an empty field",
                idx + 1
            )));
        }
        let kind = match spec.scope {
            CustomSignalScope::Span => match span_field_kind(field) {
                Some(k) => k,
                None => {
                    if trace_field_kind(field).is_some() {
                        return Err(CustomSignalError::Validation(format!(
                            "field `{field}` is only valid for trace scope"
                        )));
                    }
                    if field.starts_with("attr:") {
                        return Err(CustomSignalError::Validation(
                            "attribute field `attr:` requires a non-empty attribute key".into(),
                        ));
                    }
                    return Err(CustomSignalError::Validation(format!(
                        "unknown span field `{field}`"
                    )));
                }
            },
            CustomSignalScope::Trace => match trace_field_kind(field) {
                Some(k) => k,
                None => {
                    if span_field_kind(field).is_some() {
                        return Err(CustomSignalError::Validation(format!(
                            "field `{field}` is only valid for span scope"
                        )));
                    }
                    return Err(CustomSignalError::Validation(format!(
                        "unknown trace field `{field}`"
                    )));
                }
            },
        };

        match kind {
            FieldKind::Numeric => {
                if cond.op.is_string_only() {
                    return Err(CustomSignalError::Validation(format!(
                        "operator `{}` is not valid for numeric field `{field}`",
                        cond.op.as_str()
                    )));
                }
                if !matches!(cond.op, ConditionOp::Exists | ConditionOp::NotExists) {
                    parse_finite_f64(&cond.value, field, cond.op)?;
                }
            }
            FieldKind::Text => {
                if cond.op.is_numeric_ordering() {
                    return Err(CustomSignalError::Validation(format!(
                        "numeric operator `{}` is not valid for text field `{field}`",
                        cond.op.as_str()
                    )));
                }
                match cond.op {
                    ConditionOp::Regex => {
                        if cond.value.is_empty() {
                            return Err(CustomSignalError::Validation(format!(
                                "regex condition on `{field}` requires a non-empty pattern"
                            )));
                        }
                        compile_regex(&cond.value)?;
                    }
                    ConditionOp::Contains | ConditionOp::NotContains => {
                        if cond.value.is_empty() {
                            return Err(CustomSignalError::Validation(format!(
                                "condition `{field} {}` requires a non-empty value",
                                cond.op.as_str()
                            )));
                        }
                    }
                    ConditionOp::Eq | ConditionOp::Neq => {
                        if cond.value.trim().is_empty() {
                            return Err(CustomSignalError::Validation(format!(
                                "condition `{field} {}` requires a non-empty value",
                                cond.op.as_str()
                            )));
                        }
                    }
                    ConditionOp::Exists | ConditionOp::NotExists => {}
                    _ => {}
                }
            }
            FieldKind::Dynamic => match cond.op {
                ConditionOp::Gt | ConditionOp::Gte | ConditionOp::Lt | ConditionOp::Lte => {
                    parse_finite_f64(&cond.value, field, cond.op)?;
                }
                ConditionOp::Regex => {
                    if cond.value.is_empty() {
                        return Err(CustomSignalError::Validation(format!(
                            "regex condition on `{field}` requires a non-empty pattern"
                        )));
                    }
                    compile_regex(&cond.value)?;
                }
                ConditionOp::Contains | ConditionOp::NotContains => {
                    if cond.value.is_empty() {
                        return Err(CustomSignalError::Validation(format!(
                            "condition `{field} {}` requires a non-empty value",
                            cond.op.as_str()
                        )));
                    }
                }
                ConditionOp::Eq | ConditionOp::Neq => {
                    if cond.value.trim().is_empty() {
                        return Err(CustomSignalError::Validation(format!(
                            "condition `{field} {}` requires a non-empty value",
                            cond.op.as_str()
                        )));
                    }
                }
                ConditionOp::Exists | ConditionOp::NotExists => {}
            },
        }
    }

    Ok(())
}

pub fn validate_custom_signal(def: &CustomSignalDef) -> Result<(), CustomSignalError> {
    validate_signal_slug(&def.signal_type)?;
    let title = def.title.trim();
    if title.is_empty() {
        return Err(CustomSignalError::Validation(
            "title must not be empty".into(),
        ));
    }
    if title.len() > MAX_TITLE_LEN {
        return Err(CustomSignalError::Validation(format!(
            "title must be at most {MAX_TITLE_LEN} characters"
        )));
    }
    validate_custom_spec(&def.spec)
}

enum FieldValue {
    Missing,
    Number(f64),
    Text(String),
    Dynamic(Value),
}

struct CompiledCondition {
    field: String,
    op: ConditionOp,
    raw_value: String,
    num_value: Option<f64>,
    regex: Option<Regex>,
}

pub struct CompiledCustomSignal {
    pub def: CustomSignalDef,
    conditions: Vec<CompiledCondition>,
}

impl CompiledCustomSignal {
    pub fn compile(def: CustomSignalDef) -> Result<Self, CustomSignalError> {
        validate_custom_spec(&def.spec)?;
        let mut conditions = Vec::with_capacity(def.spec.conditions.len());
        for cond in &def.spec.conditions {
            let num_value = cond.value.trim().parse::<f64>().ok().filter(|n| n.is_finite());
            let regex = if cond.op == ConditionOp::Regex {
                Some(compile_regex(&cond.value)?)
            } else {
                None
            };
            conditions.push(CompiledCondition {
                field: cond.field.trim().to_string(),
                op: cond.op,
                raw_value: cond.value.clone(),
                num_value,
                regex,
            });
        }
        Ok(Self { def, conditions })
    }

    pub fn evaluate(&self, ctx: &RuleContext<'_>) -> Option<RuleHit> {
        let filtered: Vec<&SpanRecord> = ctx
            .spans
            .iter()
            .copied()
            .filter(|s| self.def.spec.filters.matches_span(s))
            .collect();
        if filtered.is_empty() {
            return None;
        }

        match self.def.spec.scope {
            CustomSignalScope::Span => self.evaluate_span_scope(ctx, &filtered),
            CustomSignalScope::Trace => self.evaluate_trace_scope(ctx, &filtered),
        }
    }

    fn evaluate_span_scope(
        &self,
        ctx: &RuleContext<'_>,
        filtered: &[&SpanRecord],
    ) -> Option<RuleHit> {
        let mut offending: Vec<(&SpanRecord, Option<String>)> = Vec::new();
        for span in filtered {
            if let Some(reason) = self.match_conditions(|field| read_span_field(span, field)) {
                offending.push((*span, Some(reason)));
            }
        }
        if offending.is_empty() {
            return None;
        }

        let count = offending.len();
        let first_span = offending[0].0;
        let first_reason = offending[0].1.as_deref().unwrap_or("matched");
        let message = if count == 1 {
            format!(
                "{}: {} ({})",
                self.def.title,
                first_span.name,
                clip_and_redact(first_reason, 110)
            )
        } else {
            format!(
                "{}: {count} spans matched (first: {})",
                self.def.title, first_span.name
            )
        };
        let why = format!(
            "Custom signal `{}` matched {count} of {} evaluated span(s) ({} conditions).",
            self.def.title,
            filtered.len(),
            self.def.spec.match_mode.as_str()
        );
        let details = build_details(
            ctx,
            &offending,
            why,
            spec_parameters(&self.def.spec),
            json!({
                "matched_span_count": count,
                "evaluated_span_count": filtered.len(),
            }),
            vec![RecommendedAction {
                kind: "inspect_trace".into(),
                label: if self.def.remedy.trim().is_empty() {
                    "Inspect matching spans in trace view".into()
                } else {
                    self.def.remedy.clone()
                },
            }],
        );
        Some(RuleHit { message, details })
    }

    fn evaluate_trace_scope(
        &self,
        ctx: &RuleContext<'_>,
        filtered: &[&SpanRecord],
    ) -> Option<RuleHit> {
        let metrics = TraceMetrics::compute(filtered);
        let reason = self.match_conditions(|field| metrics.read(field))?;

        let mut ranked = filtered.to_vec();
        rank_trace_evidence(&mut ranked, &self.conditions);
        let offending: Vec<(&SpanRecord, Option<String>)> = ranked
            .into_iter()
            .enumerate()
            .map(|(idx, span)| {
                let span_reason = if idx == 0 {
                    Some(reason.clone())
                } else {
                    Some(format!(
                        "{} ({:.1} ms)",
                        span.name,
                        round2(span.duration_ns as f64 / 1_000_000.0)
                    ))
                };
                (span, span_reason)
            })
            .collect();

        let message = format!(
            "{}: {}",
            self.def.title,
            clip_and_redact(&reason, 120)
        );
        let why = format!(
            "Custom trace signal `{}` matched in {}: {reason}.",
            self.def.title, ctx.group_key
        );

        let mut measurements = Map::new();
        for cond in &self.conditions {
            if let FieldValue::Number(n) = metrics.read(&cond.field) {
                measurements.insert(cond.field.clone(), json!(round4(n)));
            }
        }
        measurements.insert("evaluated_span_count".into(), json!(filtered.len()));

        let details = build_details(
            ctx,
            &offending,
            why,
            spec_parameters(&self.def.spec),
            Value::Object(measurements),
            vec![RecommendedAction {
                kind: "inspect_trace".into(),
                label: if self.def.remedy.trim().is_empty() {
                    "Inspect trace metrics and spans".into()
                } else {
                    self.def.remedy.clone()
                },
            }],
        );
        Some(RuleHit { message, details })
    }

    fn match_conditions(&self, getter: impl Fn(&str) -> FieldValue) -> Option<String> {
        let mut matched_reasons = Vec::new();
        for cond in &self.conditions {
            let val = getter(&cond.field);
            let outcome = eval_condition(cond, val);
            match (self.def.spec.match_mode, outcome) {
                (MatchMode::All, None) => return None,
                (MatchMode::All, Some(r)) => matched_reasons.push(r),
                (MatchMode::Any, Some(r)) => matched_reasons.push(r),
                (MatchMode::Any, None) => {}
            }
        }
        if matched_reasons.is_empty() {
            None
        } else {
            Some(matched_reasons.join("; "))
        }
    }
}

pub fn evaluate_custom_signal(
    def: &CustomSignalDef,
    ctx: &RuleContext<'_>,
) -> Result<Option<RuleHit>, CustomSignalError> {
    let compiled = CompiledCustomSignal::compile(def.clone())?;
    Ok(compiled.evaluate(ctx))
}

fn read_span_field(span: &SpanRecord, field: &str) -> FieldValue {
    if let Some(attr_key) = field.strip_prefix("attr:") {
        return match attr(span, attr_key) {
            Some(Value::Null) | None => FieldValue::Missing,
            Some(v) => FieldValue::Dynamic(v.clone()),
        };
    }

    match field {
        "duration_ms" => FieldValue::Number(round2(span.duration_ns as f64 / 1_000_000.0)),
        "input_tokens" => span_input_tokens(span)
            .map(|n| FieldValue::Number(n as f64))
            .unwrap_or(FieldValue::Missing),
        "output_tokens" => span_output_tokens(span)
            .map(|n| FieldValue::Number(n as f64))
            .unwrap_or(FieldValue::Missing),
        "total_tokens" => span
            .usage
            .total_tokens
            .map(|n| FieldValue::Number(n as f64))
            .unwrap_or(FieldValue::Missing),
        "cost_usd" => span
            .usage
            .cost
            .map(FieldValue::Number)
            .unwrap_or(FieldValue::Missing),
        "status_code" => FieldValue::Number(span.status_code as f64),
        "span_name" => FieldValue::Text(span.name.clone()),
        "span_type" => attr_str(span, OVERMIND_SPAN_TYPE)
            .map(|s| FieldValue::Text(s.to_string()))
            .unwrap_or(FieldValue::Missing),
        "model" => span_model(span)
            .map(|s| FieldValue::Text(s.to_string()))
            .unwrap_or(FieldValue::Missing),
        "service_name" => {
            if span.service_name.trim().is_empty() {
                FieldValue::Missing
            } else {
                FieldValue::Text(span.service_name.clone())
            }
        }
        "input" => span_input_text(span)
            .map(FieldValue::Text)
            .unwrap_or(FieldValue::Missing),
        "output" => span_output_text(span)
            .map(FieldValue::Text)
            .unwrap_or(FieldValue::Missing),
        "status_message" => {
            if span.status_message.trim().is_empty() {
                FieldValue::Missing
            } else {
                FieldValue::Text(span.status_message.clone())
            }
        }
        "error_type" => attr(span, ERROR_TYPE)
            .and_then(value_as_non_empty_text)
            .map(FieldValue::Text)
            .unwrap_or(FieldValue::Missing),
        "tool_name" => attr_str(span, GEN_AI_TOOL_NAME)
            .map(|s| FieldValue::Text(s.to_string()))
            .unwrap_or(FieldValue::Missing),
        _ => FieldValue::Missing,
    }
}

struct TraceMetrics {
    trace_duration_ms: Option<f64>,
    trace_cost_usd: Option<f64>,
    trace_total_tokens: Option<f64>,
    trace_input_tokens: Option<f64>,
    trace_output_tokens: Option<f64>,
    span_count: f64,
    llm_call_count: f64,
    tool_call_count: f64,
    error_span_count: f64,
    max_tool_repeats: f64,
}

impl TraceMetrics {
    fn compute(spans: &[&SpanRecord]) -> Self {
        let totals = UsageTotals::sum(spans.iter().copied());
        let mut input_sum: Option<i64> = None;
        let mut output_sum: Option<i64> = None;
        let mut llm_calls = 0usize;
        let mut tool_calls = 0usize;
        let mut error_spans = 0usize;
        let mut by_tool: BTreeMap<String, usize> = BTreeMap::new();

        for span in spans {
            if let Some(i) = span_input_tokens(span) {
                input_sum = Some(input_sum.unwrap_or(0) + i);
            }
            if let Some(o) = span_output_tokens(span) {
                output_sum = Some(output_sum.unwrap_or(0) + o);
            }
            if is_llm_span(span) {
                llm_calls += 1;
            }
            if is_tool_span(span) {
                tool_calls += 1;
            }
            if is_error_span(span) {
                error_spans += 1;
            }
            if let Some(tool) = tool_name_for_span(span) {
                *by_tool.entry(tool).or_default() += 1;
            }
        }
        let max_tool_repeats = by_tool.into_values().max().unwrap_or(0);

        Self {
            trace_duration_ms: group_wall_clock_ms(spans),
            trace_cost_usd: totals.total_cost,
            trace_total_tokens: totals.total_tokens.map(|v| v as f64),
            trace_input_tokens: input_sum.map(|v| v as f64),
            trace_output_tokens: output_sum.map(|v| v as f64),
            span_count: spans.len() as f64,
            llm_call_count: llm_calls as f64,
            tool_call_count: tool_calls as f64,
            error_span_count: error_spans as f64,
            max_tool_repeats: max_tool_repeats as f64,
        }
    }

    fn read(&self, field: &str) -> FieldValue {
        match field {
            "trace_duration_ms" => self
                .trace_duration_ms
                .map(FieldValue::Number)
                .unwrap_or(FieldValue::Missing),
            "trace_cost_usd" => self
                .trace_cost_usd
                .map(FieldValue::Number)
                .unwrap_or(FieldValue::Missing),
            "trace_total_tokens" => self
                .trace_total_tokens
                .map(FieldValue::Number)
                .unwrap_or(FieldValue::Missing),
            "trace_input_tokens" => self
                .trace_input_tokens
                .map(FieldValue::Number)
                .unwrap_or(FieldValue::Missing),
            "trace_output_tokens" => self
                .trace_output_tokens
                .map(FieldValue::Number)
                .unwrap_or(FieldValue::Missing),
            "span_count" => FieldValue::Number(self.span_count),
            "llm_call_count" => FieldValue::Number(self.llm_call_count),
            "tool_call_count" => FieldValue::Number(self.tool_call_count),
            "error_span_count" => FieldValue::Number(self.error_span_count),
            "max_tool_repeats" => FieldValue::Number(self.max_tool_repeats),
            _ => FieldValue::Missing,
        }
    }
}

fn eval_condition(cond: &CompiledCondition, val: FieldValue) -> Option<String> {
    match cond.op {
        ConditionOp::Exists => match val {
            FieldValue::Missing => None,
            _ => Some(format!("{} exists", cond.field)),
        },
        ConditionOp::NotExists => match val {
            FieldValue::Missing => Some(format!("{} is missing", cond.field)),
            _ => None,
        },
        _ => match val {
            FieldValue::Missing => None,
            FieldValue::Number(n) => eval_numeric(cond, n),
            FieldValue::Text(s) => eval_text(cond, &s),
            FieldValue::Dynamic(v) => {
                if cond.op.is_numeric_ordering() {
                    let n = value_as_f64(&v)?;
                    return eval_numeric(cond, n);
                }
                if matches!(cond.op, ConditionOp::Eq | ConditionOp::Neq)
                    && let (Some(n), Some(_)) = (value_as_f64(&v), cond.num_value)
                {
                    return eval_numeric(cond, n);
                }
                let text = match &v {
                    Value::String(s) => s.clone(),
                    other => other.to_string(),
                };
                eval_text(cond, &text)
            }
        },
    }
}

fn eval_numeric(cond: &CompiledCondition, actual: f64) -> Option<String> {
    let target = cond.num_value?;
    let matched = match cond.op {
        ConditionOp::Gt => actual > target,
        ConditionOp::Gte => actual >= target,
        ConditionOp::Lt => actual < target,
        ConditionOp::Lte => actual <= target,
        ConditionOp::Eq => (actual - target).abs() < 1e-9,
        ConditionOp::Neq => (actual - target).abs() >= 1e-9,
        _ => false,
    };
    matched.then(|| {
        format!(
            "{}={} {} {}",
            cond.field,
            format_num(actual),
            cond.op.symbol(),
            format_num(target)
        )
    })
}

fn eval_text(cond: &CompiledCondition, actual: &str) -> Option<String> {
    let matched = match cond.op {
        ConditionOp::Eq => actual.trim().eq_ignore_ascii_case(cond.raw_value.trim()),
        ConditionOp::Neq => !actual.trim().eq_ignore_ascii_case(cond.raw_value.trim()),
        ConditionOp::Contains => actual
            .to_ascii_lowercase()
            .contains(&cond.raw_value.to_ascii_lowercase()),
        ConditionOp::NotContains => !actual
            .to_ascii_lowercase()
            .contains(&cond.raw_value.to_ascii_lowercase()),
        ConditionOp::Regex => cond.regex.as_ref().is_some_and(|re| re.is_match(actual)),
        _ => false,
    };
    matched.then(|| {
        let preview = clip_and_redact(actual, 80);
        format!(
            "{} {} `{}` (observed `{}`)",
            cond.field,
            cond.op.symbol(),
            cond.raw_value,
            preview
        )
    })
}

fn rank_trace_evidence(spans: &mut [&SpanRecord], conditions: &[CompiledCondition]) {
    let prefers_errors = conditions.iter().any(|c| c.field == "error_span_count");
    let prefers_tools = conditions
        .iter()
        .any(|c| matches!(c.field.as_str(), "tool_call_count" | "max_tool_repeats"));
    let prefers_cost = conditions.iter().any(|c| c.field == "trace_cost_usd");
    let prefers_tokens = conditions.iter().any(|c| {
        matches!(
            c.field.as_str(),
            "trace_total_tokens" | "trace_input_tokens" | "trace_output_tokens"
        )
    });
    let prefers_llm = conditions.iter().any(|c| c.field == "llm_call_count");

    spans.sort_by(|a, b| {
        if prefers_errors {
            let ord = is_error_span(b).cmp(&is_error_span(a));
            if ord != std::cmp::Ordering::Equal {
                return ord;
            }
        }
        if prefers_tools {
            let ord = is_tool_span(b).cmp(&is_tool_span(a));
            if ord != std::cmp::Ordering::Equal {
                return ord;
            }
        }
        if prefers_cost {
            let ord = b
                .usage
                .cost
                .unwrap_or(-1.0)
                .total_cmp(&a.usage.cost.unwrap_or(-1.0));
            if ord != std::cmp::Ordering::Equal {
                return ord;
            }
        }
        if prefers_tokens {
            let ord = b.usage.total_tokens.cmp(&a.usage.total_tokens);
            if ord != std::cmp::Ordering::Equal {
                return ord;
            }
        }
        if prefers_llm {
            let ord = is_llm_span(b).cmp(&is_llm_span(a));
            if ord != std::cmp::Ordering::Equal {
                return ord;
            }
        }
        b.duration_ns.cmp(&a.duration_ns)
    });
}

fn spec_parameters(spec: &CustomSignalSpec) -> Value {
    let conds: Vec<String> = spec
        .conditions
        .iter()
        .map(|c| match c.op {
            ConditionOp::Exists | ConditionOp::NotExists => {
                format!("{} {}", c.field, c.op.as_str())
            }
            _ => format!("{} {} {}", c.field, c.op.symbol(), c.value),
        })
        .collect();
    let mut map = Map::new();
    map.insert("scope".into(), json!(spec.scope.as_str()));
    map.insert("match_mode".into(), json!(spec.match_mode.as_str()));
    map.insert("conditions".into(), json!(conds.join(", ")));
    if !spec.filters.service_name.trim().is_empty() {
        map.insert("filter_service".into(), json!(spec.filters.service_name));
    }
    if !spec.filters.span_type.trim().is_empty() {
        map.insert("filter_span_type".into(), json!(spec.filters.span_type));
    }
    if !spec.filters.span_name_contains.trim().is_empty() {
        map.insert(
            "filter_span_name".into(),
            json!(spec.filters.span_name_contains),
        );
    }
    if !spec.filters.model_contains.trim().is_empty() {
        map.insert("filter_model".into(), json!(spec.filters.model_contains));
    }
    Value::Object(map)
}

fn round4(val: f64) -> f64 {
    (val * 10_000.0).round() / 10_000.0
}

fn format_num(val: f64) -> String {
    if (val - val.round()).abs() < 1e-9 {
        format!("{}", val.round() as i64)
    } else {
        format!("{:.4}", val)
            .trim_end_matches('0')
            .trim_end_matches('.')
            .to_string()
    }
}
