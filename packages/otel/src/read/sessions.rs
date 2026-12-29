//! Sessions: the traces that share one conversation ID. The loader keeps a row for each.

use anyhow::Result;
use duckdb::{Row, params_from_iter};
use uuid::Uuid;

use super::{Which, line};
use crate::{
    lake::Lake,
    pb::{ListSessionsRequest, Session, SessionOrder, Usage},
};

/// The sessions that a request asks for, and their order.
pub(crate) struct SessionList {
    which: Which,
    order: &'static str,
    ascending: bool,
}

impl SessionList {
    pub(crate) fn new(project: Uuid, request: &ListSessionsRequest) -> Self {
        let mut which = Which::of(project);
        which.text("conversation = ?", &request.conversation_id);
        which.text("contains(lower(conversation), lower(?))", &request.conversation_id_contains);
        which.text("contains(capabilities, ?)", &line(&request.capability_id));
        let order = match request.order_by.as_known() {
            Some(SessionOrder::SESSION_ORDER_STARTED) => "first_ns",
            Some(SessionOrder::SESSION_ORDER_CONVERSATION_ID) => "conversation",
            Some(SessionOrder::SESSION_ORDER_TRACES) => "traces",
            Some(SessionOrder::SESSION_ORDER_SPANS) => "spans",
            Some(SessionOrder::SESSION_ORDER_SCORE) => "score",
            Some(SessionOrder::SESSION_ORDER_TOTAL_TOKENS) => "total_tokens",
            Some(SessionOrder::SESSION_ORDER_TOTAL_COST) => "cost",
            Some(SessionOrder::SESSION_ORDER_MODEL) => "model",
            Some(SessionOrder::SESSION_ORDER_DURATION) => "ended_ns - first_ns",
            _ => "ended_ns",
        };
        Self { which, order, ascending: request.ascending }
    }
}

fn read_session(row: &Row<'_>) -> duckdb::Result<Session> {
    let usage = Usage {
        total_tokens: row.get("total_tokens")?,
        total_cost: row.get("cost")?,
        cache_read_tokens: row.get("cache_read_tokens")?,
        model: row.get("model")?,
        ..Default::default()
    };
    Ok(Session {
        conversation_id: row.get("conversation")?,
        capability_id: row.get::<_, Option<String>>("capability_id")?.unwrap_or_default(),
        trace_count: row.get("traces")?,
        span_count: row.get("spans")?,
        start_time_ns: row.get("first_ns")?,
        end_time_ns: row.get("ended_ns")?,
        score: row.get("score")?,
        usage: Some(usage).into(),
        ..Default::default()
    })
}

impl Lake {
    pub(crate) fn session_count(&self, list: &SessionList) -> Result<i64> {
        let sql = format!("SELECT count(*) FROM sessions WHERE {}", list.which.sql);
        let conn = self.reader()?;
        Ok(conn.query_row(&sql, params_from_iter(&list.which.args), |row| row.get(0))?)
    }

    /// One page of the list. Its keys come first, for the reason that `trace_page` has.
    pub(crate) fn session_page(
        &self,
        list: &SessionList,
        offset: i64,
        limit: i64,
    ) -> Result<Vec<Session>> {
        let which = &list.which;
        let direction = if list.ascending { "ASC" } else { "DESC" };
        let order = format!("ORDER BY {} {direction} NULLS LAST, conversation", list.order);
        let reader = self.reader()?;
        let conn = reader.unchecked_transaction()?;
        let keys: Vec<(i64, String)> = conn
            .prepare(&format!(
                "SELECT ended_ns, conversation FROM sessions WHERE {} {order}
                 LIMIT {limit} OFFSET {offset}",
                which.sql
            ))?
            .query_map(params_from_iter(&which.args), |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect::<duckdb::Result<_>>()?;
        if keys.is_empty() {
            return Ok(Vec::new());
        }
        let ends: Vec<String> = keys.iter().map(|(ended_ns, _)| ended_ns.to_string()).collect();
        let mut page = which.clone();
        page.and(&format!("ended_ns IN ({})", ends.join(", ")));
        page.list("conversation IN (SELECT unnest(?))", keys.iter().map(|(_, id)| id));
        let sessions = conn
            .prepare(&format!("SELECT * FROM sessions WHERE {} {order}", page.sql))?
            .query_map(params_from_iter(&page.args), read_session)?
            .collect::<duckdb::Result<_>>()?;
        Ok(sessions)
    }
}
