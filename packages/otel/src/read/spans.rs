//! Whole spans, with their attributes, events and links.

use std::{collections::HashMap, io::Write};

use anyhow::Result;
use buffa::Message;
use bytes::Bytes;
use connectrpc::{CodecFormat, ConnectError, Encodable};
use duckdb::{Connection, Row, params_from_iter, types::Value as SqlValue};
use serde_json::Value;
use trace_types::{SpanRecord, SpanUsage};
use uuid::Uuid;

use super::{
    During, Which, during, of_project, parsed,
    scores::{latest_scores, why_unscored},
    text_list, timestamp,
};
use crate::{
    lake::Lake,
    pb::{ReadSpansRequest, ReadSpansResponse, Span, TraceScore},
};

/// An answer stops growing at this much text.
const ANSWER_BYTES: i64 = 16 * 1024 * 1024;

/// The columns of a whole span, from `picked s` joined with `bodies b`.
const WHOLE: &str = "s.span_id, s.trace_id, s.parent_span_id, s.name, s.kind, \
    s.start_ns, s.end_ns, s.duration_ns, s.status_code, \
    COALESCE(b.whole_message, s.status_message), s.service_name, b.resource_attrs, b.scope_name, \
    b.scope_version, b.attributes, b.events, b.links, s.received_at_ms, s.span_type, s.project, \
    s.group_key";

/// The whole spans that `which` picks from `spans`, in start order. `scope` is a condition on the
/// project and the time, which both tables have.
fn whole_spans(scope: &str, which: &str) -> String {
    format!(
        "WITH picked AS MATERIALIZED (SELECT * FROM spans WHERE {scope} AND {which})
         SELECT {WHOLE}
         FROM picked s
         JOIN (SELECT * FROM bodies WHERE {scope} AND trace_id IN (SELECT trace_id FROM picked)) b
             USING (project, trace_id, span_id)
         ORDER BY s.start_ns, s.span_id"
    )
}

fn read_record(row: &Row<'_>) -> duckdb::Result<SpanRecord> {
    let json = |at: usize| Ok::<Value, duckdb::Error>(parsed(row.get_ref(at)?.as_str()?));
    let attributes = json(14)?;
    Ok(SpanRecord {
        span_id: row.get(0)?,
        trace_id: row.get(1)?,
        parent_span_id: row.get(2)?,
        name: row.get(3)?,
        kind: row.get(4)?,
        start_time_ns: row.get(5)?,
        end_time_ns: row.get(6)?,
        duration_ns: row.get(7)?,
        status_code: row.get(8)?,
        status_message: row.get(9)?,
        service_name: row.get(10)?,
        resource_attrs: json(11)?,
        scope_name: row.get(12)?,
        scope_version: row.get(13)?,
        usage: attributes.as_object().map(SpanUsage::from_normalized).unwrap_or_default(),
        attributes,
        events: json(15)?,
        links: json(16)?,
        received_at_ms: row.get(17)?,
    })
}

/// Hands over whole spans of any projects, in start order, each with its project and its group.
/// `scope` and `which` are the conditions of [`whole_spans`].
pub fn visit_spans(
    conn: &Connection,
    scope: &str,
    which: &str,
    args: Vec<SqlValue>,
    visit: &mut dyn FnMut(Uuid, String, SpanRecord),
) -> Result<()> {
    let mut stmt = conn.prepare(&whole_spans(scope, which))?;
    let mut rows = stmt.query(params_from_iter(args))?;
    while let Some(row) = rows.next()? {
        visit(row.get(19)?, row.get(20)?, read_record(row)?);
    }
    Ok(())
}

/// A span as an answer carries it. The JSON texts stay as they are stored, beside the message.
struct WholeSpan {
    span: Span,
    resource_attributes: String,
    attributes: String,
    events: String,
    links: String,
}

fn read_whole(row: &Row<'_>) -> duckdb::Result<WholeSpan> {
    Ok(WholeSpan {
        span: Span {
            span_id: row.get(0)?,
            trace_id: row.get(1)?,
            parent_span_id: row.get(2)?,
            name: row.get(3)?,
            kind: row.get(4)?,
            start_time_ns: row.get(5)?,
            end_time_ns: row.get(6)?,
            duration_ns: row.get(7)?,
            status_code: row.get(8)?,
            status_message: row.get(9)?,
            service_name: row.get(10)?,
            scope_name: row.get(12)?,
            scope_version: row.get(13)?,
            received_at: Some(timestamp(row.get(17)?)).into(),
            span_type: row.get(18)?,
            ..Default::default()
        },
        resource_attributes: row.get(11)?,
        attributes: row.get(14)?,
        events: row.get(15)?,
        links: row.get(16)?,
    })
}

impl WholeSpan {
    fn write_json(&self, out: &mut Vec<u8>) -> serde_json::Result<()> {
        serde_json::to_writer(&mut *out, &self.span)?;
        // In place of the closing brace. The span has an ID, so there are fields before these.
        out.pop();
        for (name, text) in [
            ("resourceAttributes", &self.resource_attributes),
            ("attributes", &self.attributes),
            ("events", &self.events),
            ("links", &self.links),
        ] {
            write!(out, ",\"{name}\":{text}").map_err(serde_json::Error::io)?;
        }
        out.push(b'}');
        Ok(())
    }

    fn message(&self) -> Span {
        Span {
            resource_attributes: Some(parsed(&self.resource_attributes)).into(),
            attributes: Some(parsed(&self.attributes)).into(),
            events: Some(parsed(&self.events)).into(),
            links: Some(parsed(&self.links)).into(),
            ..self.span.clone()
        }
    }
}

/// The answer to `ReadSpans`. In JSON it carries the stored texts without parsing them.
pub struct SpansAnswer {
    spans: Vec<WholeSpan>,
    pub(crate) scores: Vec<TraceScore>,
    /// How many of the IDs, from the first one on, this covers.
    ids_read: i32,
    text_bytes: usize,
    /// Why the first trace has no score, when it has none.
    pub(crate) why_unscored: String,
}

impl SpansAnswer {
    pub(crate) fn is_empty(&self) -> bool {
        self.spans.is_empty()
    }

    fn json(&self, rest: &ReadSpansResponse) -> serde_json::Result<Vec<u8>> {
        let mut out = Vec::with_capacity(self.text_bytes + 1_024 * (1 + self.spans.len()));
        serde_json::to_writer(&mut out, rest)?;
        if self.spans.is_empty() {
            return Ok(out);
        }
        // In place of the closing brace. `ids_read` is at least 1, so there is a field before.
        out.pop();
        for (at, span) in self.spans.iter().enumerate() {
            out.extend_from_slice(if at == 0 { b",\"spans\":[" } else { b"," });
            span.write_json(&mut out)?;
        }
        out.extend_from_slice(b"]}");
        Ok(out)
    }
}

impl Encodable<ReadSpansResponse> for SpansAnswer {
    fn encode(&self, codec: CodecFormat) -> Result<Bytes, ConnectError> {
        let mut answer = ReadSpansResponse {
            scores: self.scores.clone(),
            ids_read: self.ids_read,
            ..Default::default()
        };
        if codec == CodecFormat::Json {
            return self
                .json(&answer)
                .map(Bytes::from)
                .map_err(|error| ConnectError::internal(error.to_string()));
        }
        answer.spans = self.spans.iter().map(WholeSpan::message).collect();
        Ok(answer.encode_to_bytes())
    }
}

/// What is known of the spans of one ID before they are read.
struct Size {
    during: During,
    text_bytes: i64,
    why_unscored: String,
}

type Sizes = HashMap<String, Size>;

fn read_sizes(conn: &Connection, sql: &str, args: Vec<SqlValue>) -> Result<Sizes> {
    let mut stmt = conn.prepare(sql)?;
    let sizes = stmt.query_map(params_from_iter(args), |row| {
        let during = During { first_ns: row.get(1)?, last_ns: row.get(2)? };
        Ok((row.get(0)?, Size { during, text_bytes: row.get(3)?, why_unscored: row.get(4)? }))
    })?;
    Ok(sizes.collect::<duckdb::Result<_>>()?)
}

fn trace_sizes(conn: &Connection, project: Uuid, request: &ReadSpansRequest) -> Result<Sizes> {
    // The ID comes from the request, so that the query does not read those of all traces.
    let sql = format!(
        "SELECT id, first_ns, last_ns, bytes, {}
         FROM (SELECT unnest(?::VARCHAR[]) AS id)
         JOIN (SELECT * FROM traces WHERE {}) ON trace_key = md5_number_lower(id)",
        why_unscored(),
        of_project(project)
    );
    read_sizes(conn, &sql, vec![text_list(&request.trace_ids)])
}

fn span_sizes(conn: &Connection, project: Uuid, request: &ReadSpansRequest) -> Result<Sizes> {
    let mut which = Which::of(project);
    which.list("span_id IN (SELECT unnest(?::VARCHAR[]))", &request.span_ids);
    let sql = format!(
        "SELECT span_id, min(start_ns), max(start_ns), sum(bytes)::BIGINT, ''
         FROM spans WHERE {} GROUP BY span_id",
        which.sql
    );
    read_sizes(conn, &sql, which.args)
}

impl Lake {
    /// The whole spans of the traces or the spans that `request` names, in the order of the IDs,
    /// until they hold `ANSWER_BYTES` of text. The first ID always counts, however large it is.
    pub(crate) fn read_spans(&self, project: Uuid, request: &ReadSpansRequest) -> Result<SpansAnswer> {
        let by_trace = !request.trace_ids.is_empty();
        let ids = if by_trace { &request.trace_ids } else { &request.span_ids };
        let reader = self.reader()?;
        // One snapshot for all statements.
        let conn = reader.unchecked_transaction()?;
        let sizes = if by_trace {
            trace_sizes(&conn, project, request)?
        } else {
            span_sizes(&conn, project, request)?
        };

        let (mut text_bytes, mut ids_read) = (0, 0);
        let mut time: Option<During> = None;
        for id in ids {
            if let Some(size) = sizes.get(id) {
                if ids_read > 0 && text_bytes + size.text_bytes > ANSWER_BYTES {
                    break;
                }
                text_bytes += size.text_bytes;
                time = Some(time.map_or(size.during, |time| time.with(size.during)));
            }
            ids_read += 1;
        }
        let ids = &ids[..ids_read];
        let mut answer = SpansAnswer {
            spans: Vec::new(),
            scores: Vec::new(),
            ids_read: ids_read as i32,
            text_bytes: text_bytes as usize,
            why_unscored: ids
                .first()
                .and_then(|id| sizes.get(id))
                .map_or_else(String::new, |size| size.why_unscored.clone()),
        };
        let Some(time) = time else {
            return Ok(answer);
        };

        let which = if by_trace {
            "trace_key IN (SELECT md5_number_lower(unnest(?::VARCHAR[])))"
        } else {
            "span_id IN (SELECT unnest(?::VARCHAR[]))"
        };
        let sql = whole_spans(&format!("{} AND {}", of_project(project), time.condition()), which);
        let mut found: HashMap<String, Vec<WholeSpan>> = HashMap::new();
        let mut stmt = conn.prepare(&sql)?;
        for whole in stmt.query_map([text_list(ids)], read_whole)? {
            let whole = whole?;
            let id = if by_trace { &whole.span.trace_id } else { &whole.span.span_id };
            found.entry(id.clone()).or_default().push(whole);
        }
        answer.spans = ids.iter().filter_map(|id| found.remove(id)).flatten().collect();
        if by_trace {
            answer.scores = latest_scores(&conn, project, time, ids, "")?;
        }
        Ok(answer)
    }

    /// The first `limit` spans of a trace, in start order.
    pub fn trace_spans(&self, project: Uuid, trace_id: &str, limit: usize) -> Result<Vec<SpanRecord>> {
        let conn = self.reader()?;
        let mut spans = Vec::new();
        if let Some(during) = during(&conn, project, &[trace_id.into()])? {
            let scope = format!("{} AND {}", of_project(project), during.condition());
            let which = format!("trace_id = ? ORDER BY start_ns, span_id LIMIT {limit}");
            let args = vec![trace_id.to_string().into()];
            visit_spans(&conn, &scope, &which, args, &mut |_, _, span| spans.push(span))?;
        }
        Ok(spans)
    }
}
