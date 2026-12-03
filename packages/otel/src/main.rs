use anyhow::Context;
use otel::{Store, router};

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt::init();

    let db_path = std::env::var("OTEL_DB_PATH").unwrap_or_else(|_| "otel.duckdb".into());
    let addr = std::env::var("OTEL_LISTEN_ADDR").unwrap_or_else(|_| "0.0.0.0:4318".into());

    let store = Store::open(&db_path).with_context(|| format!("opening {db_path}"))?;
    let listener = tokio::net::TcpListener::bind(&addr)
        .await
        .with_context(|| format!("binding {addr}"))?;
    tracing::info!(%addr, db = %db_path, "otel collector listening");
    axum::serve(listener, router(store)).await?;
    Ok(())
}
