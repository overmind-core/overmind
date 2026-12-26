use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use chrono::{DateTime, Utc};
use serde_json::Value;
use sqlx::{PgPool, Row};
use uuid::Uuid;

use crate::{
    auth::verified_key_from_scope,
    crypto::sha256_hex,
    model::{
        ControlPlaneError, PgEvalMatrixRow, PgProjectEvalConfig, PgTraceDay, Project, Result, User,
        VerifiedApiKey,
    },
};

const KEY_CACHE_TTL: Duration = Duration::from_secs(60);

#[derive(Clone)]
pub struct PgControlPlaneStore {
    pool: PgPool,
    keys: Arc<Mutex<HashMap<String, (Instant, VerifiedApiKey)>>>,
}

impl PgControlPlaneStore {
    pub async fn connect(database_url: &str) -> Result<Self> {
        let pool = PgPool::connect(database_url)
            .await
            .map_err(|err| ControlPlaneError::Storage(anyhow::anyhow!("postgres: {err}")))?;
        let keys = Arc::new(Mutex::new(HashMap::new()));
        spawn_key_sweeper(Arc::clone(&keys));
        Ok(Self { pool, keys })
    }

    pub fn pool(&self) -> &PgPool {
        &self.pool
    }

    pub async fn get_user_by_id(&self, id: i64) -> Result<Option<User>> {
        let row =
            sqlx::query("SELECT id, email, is_guest, is_active FROM overbae_user WHERE id = $1")
                .bind(id)
                .fetch_optional(&self.pool)
                .await
                .map_err(storage)?;
        Ok(row.as_ref().and_then(user_from_row))
    }

    pub async fn get_user_by_clerk_id(&self, clerk_user_id: &str) -> Result<Option<User>> {
        let row = sqlx::query(
            "SELECT id, email, is_guest, is_active FROM overbae_user WHERE clerk_user_id = $1",
        )
        .bind(clerk_user_id)
        .fetch_optional(&self.pool)
        .await
        .map_err(storage)?;
        Ok(row.as_ref().and_then(user_from_row))
    }

    pub async fn project_is_active(&self, project_id: Uuid) -> Result<bool> {
        let found: Option<bool> =
            sqlx::query_scalar("SELECT is_active FROM overbae_project WHERE id = $1")
                .bind(project_id)
                .fetch_optional(&self.pool)
                .await
                .map_err(storage)?;
        Ok(found.unwrap_or(false))
    }

    /// Oldest active membership. Django OTLP ingest uses the same order.
    pub async fn first_project_for_user(&self, user_id: i64) -> Result<Option<Uuid>> {
        sqlx::query_scalar(
            "SELECT pm.project_id FROM overbae_projectmembership pm
             JOIN overbae_project p ON p.id = pm.project_id
             WHERE pm.user_id = $1 AND p.is_active = TRUE
             ORDER BY pm.created_at ASC
             LIMIT 1",
        )
        .bind(user_id)
        .fetch_optional(&self.pool)
        .await
        .map_err(storage)
    }

    pub async fn list_active_projects_for_user(&self, user_id: i64) -> Result<Vec<Project>> {
        let rows = sqlx::query(
            "SELECT p.id, p.slug, p.name
             FROM overbae_project p
             JOIN overbae_projectmembership pm ON pm.project_id = p.id
             WHERE pm.user_id = $1 AND p.is_active = TRUE
             ORDER BY pm.created_at ASC",
        )
        .bind(user_id)
        .fetch_all(&self.pool)
        .await
        .map_err(storage)?;
        rows.iter()
            .map(|row| {
                Ok(Project {
                    id: row.try_get("id").map_err(storage)?,
                    slug: row.try_get("slug").map_err(storage)?,
                    name: row.try_get("name").map_err(storage)?,
                })
            })
            .collect()
    }

    async fn memberships(&self, user_id: i64) -> Result<Vec<Uuid>> {
        sqlx::query_scalar(
            "SELECT pm.project_id FROM overbae_projectmembership pm
             JOIN overbae_project p ON p.id = pm.project_id
             WHERE pm.user_id = $1 AND p.is_active = TRUE",
        )
        .bind(user_id)
        .fetch_all(&self.pool)
        .await
        .map_err(storage)
    }

    /// SHA-256 of the raw `ovr_` key against `overbae_apitoken`.
    /// A hit returns the in-memory key. A miss reads Postgres and stores the result.
    /// `Ok(None)` is an unknown hash. Inactive, expired, empty or IP-blocked keys are unauthorized.
    /// Keys with an IP allow-list are not cached, so a later address is checked again.
    pub async fn verify_api_key(
        &self,
        raw_key: &str,
        client_ip: Option<&str>,
    ) -> Result<Option<VerifiedApiKey>> {
        let digest = sha256_hex(raw_key);
        if let Some(cached) = self.cached_key(&digest) {
            return Ok(Some(cached));
        }
        let row = sqlx::query(
            "SELECT t.id, t.user_id, t.project_id, t.scope, t.allowed_ips, t.is_active,
                    t.expires_at, u.is_active AS user_active, u.is_guest
             FROM overbae_apitoken t
             JOIN overbae_user u ON u.id = t.user_id
             WHERE t.token_hash = $1",
        )
        .bind(&digest)
        .fetch_optional(&self.pool)
        .await
        .map_err(storage)?;
        let Some(row) = row else {
            return Ok(None);
        };
        let networks = string_list(&row.try_get::<Value, _>("allowed_ips").map_err(storage)?);
        if !crate::auth::ip_allowed(&networks, client_ip) {
            return Err(ControlPlaneError::Unauthorized(
                "The API key is not valid for this address.".into(),
            ));
        }
        let active: bool = row.try_get("is_active").map_err(storage)?;
        let user_active: bool = row.try_get("user_active").map_err(storage)?;
        let expires_at: Option<DateTime<Utc>> = row.try_get("expires_at").map_err(storage)?;
        if !active {
            return Err(ControlPlaneError::Unauthorized(
                "API key is inactive.".into(),
            ));
        }
        if !user_active {
            return Err(ControlPlaneError::Unauthorized(
                "User inactive or deleted.".into(),
            ));
        }
        if expires_at.is_some_and(|at| at < Utc::now()) {
            return Err(ControlPlaneError::Unauthorized(
                "API key has expired.".into(),
            ));
        }
        let key_id: Uuid = row.try_get("id").map_err(storage)?;
        let user_id: i64 = row.try_get("user_id").map_err(storage)?;
        let project_fk: Option<Uuid> = row.try_get("project_id").map_err(storage)?;
        let scope: Value = row.try_get("scope").map_err(storage)?;
        let is_guest: bool = row.try_get("is_guest").map_err(storage)?;
        let memberships = self.memberships(user_id).await?;
        let verified =
            verified_key_from_scope(key_id, user_id, is_guest, project_fk, &scope, &memberships)?;
        if verified.project_ids.is_empty() {
            return Err(ControlPlaneError::Unauthorized(
                "The API key has no accessible project.".into(),
            ));
        }
        let _ = sqlx::query(
            "UPDATE overbae_apitoken SET last_used_at = NOW()
             WHERE id = $1
               AND (last_used_at IS NULL OR last_used_at <= NOW() - INTERVAL '1 minute')",
        )
        .bind(key_id)
        .execute(&self.pool)
        .await;
        if networks.is_empty() {
            self.keys
                .lock()
                .unwrap_or_else(|err| err.into_inner())
                .insert(digest, (Instant::now(), verified.clone()));
        }
        Ok(Some(verified))
    }

    /// Loads enabled `eval_matrix` rows and live capability descriptions for a project.
    pub async fn load_project_eval_config(&self, project_id: Uuid) -> Result<PgProjectEvalConfig> {
        let total_rows: i64 =
            sqlx::query_scalar("SELECT COUNT(*) FROM eval_matrix WHERE project_id = $1")
                .bind(project_id)
                .fetch_one(&self.pool)
                .await
                .map_err(storage)?;

        let matrix_rows = sqlx::query(
            "SELECT id, project_id, capability_id, name, type, source, span_type, span_name, enabled
             FROM eval_matrix
             WHERE project_id = $1 AND enabled = TRUE
             ORDER BY name ASC",
        )
        .bind(project_id)
        .fetch_all(&self.pool)
        .await
        .map_err(storage)?;

        let mut enabled_rows = Vec::with_capacity(matrix_rows.len());
        for row in matrix_rows {
            enabled_rows.push(PgEvalMatrixRow {
                id: row.try_get("id").map_err(storage)?,
                project_id: row.try_get("project_id").map_err(storage)?,
                capability_id: row.try_get("capability_id").map_err(storage)?,
                name: row.try_get("name").map_err(storage)?,
                row_type: row.try_get("type").map_err(storage)?,
                source: row.try_get("source").map_err(storage)?,
                span_type: row.try_get("span_type").map_err(storage)?,
                span_name: row.try_get("span_name").map_err(storage)?,
                enabled: row.try_get("enabled").map_err(storage)?,
            });
        }

        let cap_rows = sqlx::query(
            "SELECT id, description
             FROM overbae_capability
             WHERE project_id = $1 AND status <> 'deleted' AND description <> ''",
        )
        .bind(project_id)
        .fetch_all(&self.pool)
        .await
        .map_err(storage)?;

        let mut capability_descriptions = HashMap::with_capacity(cap_rows.len());
        for row in cap_rows {
            let id: Uuid = row.try_get("id").map_err(storage)?;
            let description: String = row.try_get("description").map_err(storage)?;
            capability_descriptions.insert(id, description);
        }

        Ok(PgProjectEvalConfig {
            enabled_rows,
            has_any_rows: total_rows > 0,
            capability_descriptions,
        })
    }

    /// Live matrix rows have no options column; the yes/partial/no scale is the default.
    pub async fn can_spend(&self, project_id: Uuid) -> Result<bool> {
        let stripe = std::env::var("STRIPE_SECRET_KEY")
            .ok()
            .map(|v| !v.trim().is_empty())
            .unwrap_or(false);
        if !stripe {
            return Ok(true);
        }
        let owner: Option<i64> =
            sqlx::query_scalar("SELECT owner_id FROM overbae_project WHERE id = $1")
                .bind(project_id)
                .fetch_optional(&self.pool)
                .await
                .map_err(storage)?;
        let Some(owner) = owner else {
            return Ok(false);
        };
        let balance: Option<f64> = sqlx::query_scalar(
            "SELECT COALESCE(SUM(amount), 0)::float8 FROM overbae_billingtelemetry WHERE user_id = $1",
        )
        .bind(owner)
        .fetch_optional(&self.pool)
        .await
        .map_err(storage)?;
        Ok(balance.is_some_and(|value| value > 0.0))
    }

    pub async fn record_scoring_charge(
        &self,
        project_id: Uuid,
        usd: f64,
        kind: &str,
        cause_id: &str,
        model: &str,
        provider_ref: &str,
        prompt_tokens: Option<i64>,
        completion_tokens: Option<i64>,
    ) -> Result<()> {
        if usd <= 0.0 {
            return Ok(());
        }
        let owner: Option<i64> =
            sqlx::query_scalar("SELECT owner_id FROM overbae_project WHERE id = $1")
                .bind(project_id)
                .fetch_optional(&self.pool)
                .await
                .map_err(storage)?;
        let Some(owner) = owner else {
            return Ok(());
        };
        let key = format!("scoring:{kind}:{cause_id}:{provider_ref}");
        // The name the backend's meter uses: the daily check finds a provider's charges by it.
        let resource = format!("openrouter {model}");
        let quantity = prompt_tokens.unwrap_or(0) + completion_tokens.unwrap_or(0);
        sqlx::query(
            "INSERT INTO overbae_billingtelemetry (
                id, user_id, project_id, amount, timestamp, service, cause_kind, cause_id,
                resource, quantity, unit, unit_usd, provider_ref, idempotency_key, metadata
             ) VALUES (
                $1, $2, $3, $4::numeric, NOW(), 'scoring', $5, $6, $7, $8::numeric, 'token',
                $9::numeric, $10, $11, '{}'::jsonb
             )
             ON CONFLICT (idempotency_key) DO NOTHING",
        )
        .bind(Uuid::new_v4())
        .bind(owner)
        .bind(project_id)
        .bind(-usd)
        .bind(kind)
        .bind(cause_id)
        .bind(resource)
        .bind(quantity as f64)
        .bind(if quantity > 0 {
            usd / quantity as f64
        } else {
            usd
        })
        .bind(provider_ref)
        .bind(key)
        .execute(&self.pool)
        .await
        .map_err(storage)?;
        Ok(())
    }

    /// Replaces a project's trace counts per day, which the backend's usage reports read.
    pub async fn record_trace_days(&self, project_id: Uuid, days: &[PgTraceDay]) -> Result<()> {
        let column = |read: fn(&PgTraceDay) -> i64| days.iter().map(read).collect::<Vec<i64>>();
        let numbers = column(|day| day.day);
        let mut tx = self.pool.begin().await.map_err(storage)?;
        sqlx::query(
            "DELETE FROM overbae_traceday
             WHERE project_id = $1 AND NOT (day - DATE '1970-01-01')::bigint = ANY($2)",
        )
        .bind(project_id)
        .bind(&numbers)
        .execute(&mut *tx)
        .await
        .map_err(storage)?;
        sqlx::query(
            "INSERT INTO overbae_traceday (
                 project_id, day, spans, traces, first_received_at, last_received_at
             )
             SELECT $1, DATE '1970-01-01' + day::int, spans, traces,
                    to_timestamp(first_ms / 1000.0), to_timestamp(last_ms / 1000.0)
             FROM UNNEST($2::bigint[], $3::bigint[], $4::bigint[], $5::bigint[], $6::bigint[])
                 AS counted(day, spans, traces, first_ms, last_ms)
             ON CONFLICT (project_id, day) DO UPDATE SET
                 spans = EXCLUDED.spans,
                 traces = EXCLUDED.traces,
                 first_received_at = EXCLUDED.first_received_at,
                 last_received_at = EXCLUDED.last_received_at
             WHERE (overbae_traceday.spans, overbae_traceday.traces)
                 IS DISTINCT FROM (EXCLUDED.spans, EXCLUDED.traces)",
        )
        .bind(project_id)
        .bind(&numbers)
        .bind(column(|day| day.spans))
        .bind(column(|day| day.traces))
        .bind(column(|day| day.first_received_at_ms))
        .bind(column(|day| day.last_received_at_ms))
        .execute(&mut *tx)
        .await
        .map_err(storage)?;
        tx.commit().await.map_err(storage)
    }

    pub async fn projects_without_trace_days(&self) -> Result<Vec<Uuid>> {
        sqlx::query_scalar(
            "SELECT p.id FROM overbae_project p
             WHERE NOT EXISTS (SELECT 1 FROM overbae_traceday d WHERE d.project_id = p.id)
             ORDER BY p.created_at",
        )
        .fetch_all(&self.pool)
        .await
        .map_err(storage)
    }

    /// Lists all active project IDs (used by CLI batch runners).
    pub async fn list_active_project_ids(&self) -> Result<Vec<Uuid>> {
        sqlx::query_scalar(
            "SELECT id FROM overbae_project WHERE is_active = TRUE ORDER BY created_at ASC",
        )
        .fetch_all(&self.pool)
        .await
        .map_err(storage)
    }

    fn cached_key(&self, digest: &str) -> Option<VerifiedApiKey> {
        let mut guard = self.keys.lock().unwrap_or_else(|err| err.into_inner());
        let fresh = match guard.get(digest) {
            Some((seen, key)) if seen.elapsed() < KEY_CACHE_TTL => Some(key.clone()),
            Some(_) => None,
            None => return None,
        };
        if fresh.is_none() {
            guard.remove(digest);
        }
        fresh
    }
}

fn spawn_key_sweeper(keys: Arc<Mutex<HashMap<String, (Instant, VerifiedApiKey)>>>) {
    tokio::spawn(async move {
        let mut tick = tokio::time::interval(KEY_CACHE_TTL);
        loop {
            tick.tick().await;
            keys.lock()
                .unwrap_or_else(|err| err.into_inner())
                .retain(|_, (seen, _)| seen.elapsed() < KEY_CACHE_TTL);
        }
    });
}

fn user_from_row(row: &sqlx::postgres::PgRow) -> Option<User> {
    let active: bool = row.try_get("is_active").ok()?;
    if !active {
        return None;
    }
    Some(User {
        id: row.try_get("id").ok()?,
        email: row.try_get("email").ok()?,
        is_guest: row.try_get("is_guest").ok()?,
    })
}

fn string_list(value: &Value) -> Vec<String> {
    value
        .as_array()
        .map(|items| {
            items
                .iter()
                .filter_map(|item| item.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

fn storage(err: sqlx::Error) -> ControlPlaneError {
    ControlPlaneError::Storage(anyhow::anyhow!(err))
}
