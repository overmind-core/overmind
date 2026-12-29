//! Totals of a project's spans over time, by service and by model.

use std::collections::BTreeMap;

use anyhow::Result;
use duckdb::params_from_iter;
use uuid::Uuid;

use super::Which;
use crate::{
    lake::Lake,
    pb::{
        GetTelemetryMetricsRequest, GetTelemetryMetricsResponse, ModelMetricSummary,
        ServiceMetricSummary, TelemetryBucket,
    },
};

/// Durations are counted in classes, this many for each doubling of the time. A class counts with
/// the mean of its durations, so a percentile is less than 5 percent off, and exact for few spans.
const CLASSES: i32 = 16;
/// Lengths of buckets that people use. A chart has about 40 of them.
const BUCKET_SECONDS: [i64; 19] = [
    1, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1_800, 3_600, 7_200, 14_400, 21_600, 43_200, 86_400,
    172_800, 604_800,
];

/// The spans that a chart is about.
pub(crate) struct Chart {
    which: Which,
    bucket_seconds: i64,
}

impl Chart {
    fn bucket_ns(&self) -> i64 {
        self.bucket_seconds.saturating_mul(1_000_000_000)
    }
}

/// The spans of one bucket, service, model and class of durations.
struct Cell {
    class: i32,
    spans: i64,
    errors: i64,
    duration_ns: f64,
    input_tokens: i64,
    output_tokens: i64,
    total_tokens: i64,
    cost: Option<f64>,
}

#[derive(Default)]
struct Totals {
    spans: i64,
    errors: i64,
    input_tokens: i64,
    output_tokens: i64,
    total_tokens: i64,
    cost: Option<f64>,
    /// The number of spans in each class of durations, and the sum of these.
    durations: BTreeMap<i32, (i64, f64)>,
}

impl Totals {
    fn add(&mut self, cell: &Cell) {
        self.spans += cell.spans;
        self.errors += cell.errors;
        self.input_tokens += cell.input_tokens;
        self.output_tokens += cell.output_tokens;
        self.total_tokens += cell.total_tokens;
        if let Some(cost) = cell.cost {
            *self.cost.get_or_insert_default() += cost;
        }
        let (spans, ns) = self.durations.entry(cell.class).or_default();
        *spans += cell.spans;
        *ns += cell.duration_ns;
    }

    fn error_rate(&self) -> f64 {
        if self.spans == 0 { 0.0 } else { self.errors as f64 / self.spans as f64 }
    }

    fn average_ms(&self) -> f64 {
        let ns: f64 = self.durations.values().map(|(_, ns)| ns).sum();
        if self.spans == 0 { 0.0 } else { ns / self.spans as f64 / 1e6 }
    }

    /// The duration that this share of the spans does not exceed.
    fn percentile_ms(&self, share: f64) -> f64 {
        let wanted = (share * self.spans as f64).ceil() as i64;
        let mut passed = 0;
        for (spans, ns) in self.durations.values() {
            passed += spans;
            if passed >= wanted {
                return ns / *spans as f64 / 1e6;
            }
        }
        0.0
    }
}

/// How many traces have a span in each bucket and in each service, and how many there are.
pub(crate) struct TraceCounts(Vec<(Option<i64>, Option<String>, i64)>);

impl TraceCounts {
    pub(crate) fn fill(self, metrics: &mut GetTelemetryMetricsResponse) {
        for count in self.0 {
            let place = match &count {
                (Some(start), ..) => metrics
                    .buckets
                    .iter_mut()
                    .find(|bucket| bucket.bucket_start_ns == *start)
                    .map(|bucket| &mut bucket.trace_count),
                (None, Some(name), _) => metrics
                    .by_service
                    .iter_mut()
                    .find(|service| service.service_name == *name)
                    .map(|service| &mut service.trace_count),
                (None, None, _) => Some(&mut metrics.total_traces),
            };
            if let Some(place) = place {
                *place = count.2;
            }
        }
    }
}

impl Lake {
    pub(crate) fn chart(&self, project: Uuid, request: &GetTelemetryMetricsRequest) -> Result<Chart> {
        let mut which = Which::of(project);
        which.number("start_ns >=", request.start_time_ns);
        which.number("start_ns <=", request.end_time_ns);
        which.services(&request.service_names);
        if !request.models.is_empty() {
            which.list("model IN (SELECT unnest(?))", &request.models);
        }
        let mut bucket_seconds = request.bucket_seconds;
        if bucket_seconds <= 0 {
            let wanted = self.covered_ns(project, request)? as f64 / 1e9 / 40.0;
            bucket_seconds = match BUCKET_SECONDS.into_iter().find(|it| *it as f64 >= wanted) {
                _ if wanted <= 0.0 => 60,
                Some(seconds) => seconds,
                None => wanted.ceil() as i64,
            };
        }
        Ok(Chart { which, bucket_seconds })
    }

    /// The time that a chart is about. Where the request leaves it open, the traces of the project
    /// give it, whatever else the request filters by: so a filter does not change the buckets.
    fn covered_ns(&self, project: Uuid, request: &GetTelemetryMetricsRequest) -> Result<i64> {
        let (start, end) = (request.start_time_ns, request.end_time_ns);
        if let (Some(start), Some(end)) = (start, end) {
            return Ok(end - start);
        }
        let mut which = Which::of(project);
        which.number("last_ns >=", start);
        which.number("first_ns <=", end);
        let (first, last): (Option<i64>, Option<i64>) = self.reader()?.query_row(
            &format!("SELECT min(first_ns), max(last_ns) FROM traces WHERE {}", which.sql),
            [],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        Ok(first.zip(last).map_or(0, |(first, last)| {
            end.unwrap_or(last).min(last) - start.unwrap_or(first).max(first)
        }))
    }

    /// The number of traces is a close estimate, because an exact one reads for seconds.
    pub(crate) fn chart_traces(&self, chart: &Chart) -> Result<TraceCounts> {
        let (which, bucket_ns) = (&chart.which, chart.bucket_ns());
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT bucket, service_name, approx_count_distinct(trace_key)::BIGINT
             FROM (SELECT start_ns // {bucket_ns} * {bucket_ns} AS bucket, * FROM spans WHERE {})
             GROUP BY GROUPING SETS ((), (bucket), (service_name))",
            which.sql
        ))?;
        let counts = stmt
            .query_map(params_from_iter(&which.args), |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?))
            })?
            .collect::<duckdb::Result<_>>()?;
        Ok(TraceCounts(counts))
    }

    /// Everything but the numbers of traces.
    pub(crate) fn chart_totals(&self, chart: &Chart) -> Result<GetTelemetryMetricsResponse> {
        let (which, bucket_ns) = (&chart.which, chart.bucket_ns());
        let mut all = Totals::default();
        let mut buckets: BTreeMap<i64, Totals> = BTreeMap::new();
        let mut services: BTreeMap<String, Totals> = BTreeMap::new();
        let mut models: BTreeMap<String, Totals> = BTreeMap::new();
        let conn = self.reader()?;
        let mut stmt = conn.prepare(&format!(
            "SELECT start_ns // {bucket_ns} * {bucket_ns} AS bucket, service_name, model,
                 (log2(greatest(duration_ns, 1)) * {CLASSES})::INTEGER AS class,
                 count(*), count(*) FILTER (WHERE status_code = 2), sum(duration_ns)::DOUBLE,
                 COALESCE(sum(input_tokens), 0)::BIGINT, COALESCE(sum(output_tokens), 0)::BIGINT,
                 COALESCE(sum(total_tokens), 0)::BIGINT, sum(cost)
             FROM spans WHERE {} GROUP BY ALL",
            which.sql
        ))?;
        let mut rows = stmt.query(params_from_iter(&which.args))?;
        while let Some(row) = rows.next()? {
            let cell = Cell {
                class: row.get(3)?,
                spans: row.get(4)?,
                errors: row.get(5)?,
                duration_ns: row.get(6)?,
                input_tokens: row.get(7)?,
                output_tokens: row.get(8)?,
                total_tokens: row.get(9)?,
                cost: row.get(10)?,
            };
            all.add(&cell);
            buckets.entry(row.get(0)?).or_default().add(&cell);
            services.entry(row.get(1)?).or_default().add(&cell);
            if let Some(model) = row.get(2)? {
                models.entry(model).or_default().add(&cell);
            }
        }

        let mut by_service: Vec<_> = services
            .into_iter()
            .map(|(service_name, totals)| ServiceMetricSummary {
                service_name,
                span_count: totals.spans,
                error_count: totals.errors,
                error_rate: totals.error_rate(),
                p50_duration_ms: totals.percentile_ms(0.5),
                p95_duration_ms: totals.percentile_ms(0.95),
                total_tokens: totals.total_tokens,
                cost_usd: totals.cost,
                ..Default::default()
            })
            .collect();
        by_service.sort_by_key(|service| -service.span_count);
        let mut by_model: Vec<_> = models
            .into_iter()
            .map(|(model, totals)| ModelMetricSummary {
                model,
                call_count: totals.spans,
                error_count: totals.errors,
                p50_duration_ms: totals.percentile_ms(0.5),
                p95_duration_ms: totals.percentile_ms(0.95),
                input_tokens: totals.input_tokens,
                output_tokens: totals.output_tokens,
                cost_usd: totals.cost,
                ..Default::default()
            })
            .collect();
        by_model.sort_by_key(|model| -model.call_count);
        let buckets = buckets
            .into_iter()
            .map(|(bucket_start_ns, totals)| TelemetryBucket {
                bucket_start_ns,
                span_count: totals.spans,
                error_count: totals.errors,
                p50_duration_ms: totals.percentile_ms(0.5),
                p95_duration_ms: totals.percentile_ms(0.95),
                p99_duration_ms: totals.percentile_ms(0.99),
                input_tokens: totals.input_tokens,
                output_tokens: totals.output_tokens,
                cost_usd: totals.cost,
                ..Default::default()
            })
            .collect();
        Ok(GetTelemetryMetricsResponse {
            total_spans: all.spans,
            error_spans: all.errors,
            error_rate: all.error_rate(),
            p50_duration_ms: all.percentile_ms(0.5),
            p95_duration_ms: all.percentile_ms(0.95),
            p99_duration_ms: all.percentile_ms(0.99),
            avg_duration_ms: all.average_ms(),
            total_input_tokens: all.input_tokens,
            total_output_tokens: all.output_tokens,
            total_tokens: all.total_tokens,
            total_cost_usd: all.cost,
            bucket_seconds: chart.bucket_seconds,
            buckets,
            by_service,
            by_model,
            ..Default::default()
        })
    }
}
