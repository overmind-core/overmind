use serde_json::{Value, json};
use sqlx::Row;
use uuid::Uuid;

use crate::{
    crypto::sha256_hex,
    model::{ControlPlaneError, Result},
    store::PgControlPlaneStore,
};

pub struct SeededTenant {
    pub user_id: i64,
    pub email: String,
    pub project_id: Uuid,
    pub raw_key: String,
}

/// Inserts a Django user, one project, a membership and an API token. Tests delete the user after.
pub async fn seed_tenant(
    store: &PgControlPlaneStore,
    email: &str,
    account_scoped: bool,
    permissions: &[&str],
) -> Result<SeededTenant> {
    let clerk_user_id = format!("local_{}", Uuid::new_v4().simple());
    let user_id: i64 = sqlx::query_scalar(
        "INSERT INTO overbae_user (
            password, is_superuser, first_name, last_name, is_staff, is_active, date_joined,
            email, email_verified, avatar_url, timezone, sign_on_method, clerk_user_id,
            stripe_customer_id, is_guest
         ) VALUES (
            '!', FALSE, '', '', FALSE, TRUE, NOW(),
            $1, FALSE, '', 'UTC', 'password', $2,
            '', FALSE
         ) RETURNING id",
    )
    .bind(email)
    .bind(&clerk_user_id)
    .fetch_one(store.pool())
    .await
    .map_err(storage)?;

    let project_id = Uuid::new_v4();
    let slug = format!("otel-{}", &project_id.simple().to_string()[..12]);
    sqlx::query(
        "INSERT INTO overbae_project (
            id, name, slug, is_active, settings, created_at, updated_at, integration_type
         ) VALUES ($1, $2, $3, TRUE, '{}'::jsonb, NOW(), NOW(), 'sdk')",
    )
    .bind(project_id)
    .bind(email)
    .bind(&slug)
    .execute(store.pool())
    .await
    .map_err(storage)?;

    sqlx::query(
        "INSERT INTO overbae_projectmembership (id, created_at, updated_at, project_id, user_id)
         VALUES ($1, NOW(), NOW(), $2, $3)",
    )
    .bind(Uuid::new_v4())
    .bind(project_id)
    .bind(user_id)
    .execute(store.pool())
    .await
    .map_err(storage)?;

    let raw_key = format!("ovr_{}", Uuid::new_v4().simple());
    let scope: Value = if account_scoped {
        json!({"scope": "account", "permission": permissions})
    } else {
        json!({"scope": "project", "resourceIds": [project_id.to_string()], "permission": permissions})
    };
    sqlx::query(
        "INSERT INTO overbae_apitoken (
            id, name, description, token_hash, prefix, is_active, allowed_ips, rate_limit,
            created_at, updated_at, user_id, project_id, scope
         ) VALUES (
            $1, 'otel', '', $2, $3, TRUE, '[]'::jsonb, '{}'::jsonb,
            NOW(), NOW(), $4, $5, $6
         )",
    )
    .bind(Uuid::new_v4())
    .bind(sha256_hex(&raw_key))
    .bind(&raw_key[..12])
    .bind(user_id)
    .bind(if account_scoped {
        None::<Uuid>
    } else {
        Some(project_id)
    })
    .bind(&scope)
    .execute(store.pool())
    .await
    .map_err(storage)?;

    Ok(SeededTenant {
        user_id,
        email: email.to_string(),
        project_id,
        raw_key,
    })
}

pub async fn seed_key(
    store: &PgControlPlaneStore,
    user_id: i64,
    project_id: Uuid,
    permissions: &[&str],
) -> Result<String> {
    let raw_key = format!("ovr_{}", Uuid::new_v4().simple());
    let scope = json!({"scope": "project", "resourceIds": [project_id.to_string()], "permission": permissions});
    sqlx::query(
        "INSERT INTO overbae_apitoken (
            id, name, description, token_hash, prefix, is_active, allowed_ips, rate_limit,
            created_at, updated_at, user_id, project_id, scope
         ) VALUES (
            $1, 'otel', '', $2, $3, TRUE, '[]'::jsonb, '{}'::jsonb,
            NOW(), NOW(), $4, $5, $6
         )",
    )
    .bind(Uuid::new_v4())
    .bind(sha256_hex(&raw_key))
    .bind(&raw_key[..12])
    .bind(user_id)
    .bind(project_id)
    .bind(&scope)
    .execute(store.pool())
    .await
    .map_err(storage)?;
    Ok(raw_key)
}

pub async fn delete_user(store: &PgControlPlaneStore, user_id: i64) {
    let _ = sqlx::query("DELETE FROM overbae_apitoken WHERE user_id = $1")
        .bind(user_id)
        .execute(store.pool())
        .await;
    let projects: Vec<Uuid> = sqlx::query(
        "DELETE FROM overbae_projectmembership WHERE user_id = $1 RETURNING project_id",
    )
    .bind(user_id)
    .fetch_all(store.pool())
    .await
    .unwrap_or_default()
    .iter()
    .filter_map(|row| row.try_get("project_id").ok())
    .collect();
    for project_id in projects {
        let _ = sqlx::query("DELETE FROM overbae_project WHERE id = $1")
            .bind(project_id)
            .execute(store.pool())
            .await;
    }
    let _ = sqlx::query("DELETE FROM overbae_user WHERE id = $1")
        .bind(user_id)
        .execute(store.pool())
        .await;
}

fn storage(err: sqlx::Error) -> ControlPlaneError {
    ControlPlaneError::Storage(anyhow::anyhow!(err))
}
