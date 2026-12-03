use std::path::{Path, PathBuf};

pub const DEFAULT_ALLOCATOR_FLUSH_THRESHOLD: &str = "16MB";
pub const DEFAULT_CHECKPOINT_THRESHOLD: &str = "16MB";

/// DuckDB per-store resource settings loaded from environment variables.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DuckDbConfig {
    pub memory_limit: Option<String>,
    pub max_temp_directory_size: Option<String>,
    pub threads: Option<usize>,
    pub read_pool_size: usize,
    pub allocator_flush_threshold: Option<String>,
    pub checkpoint_threshold: Option<String>,
}

impl DuckDbConfig {
    /// Reads optional DuckDB resource limits from environment variables:
    /// - `memory_env_var` (falling back to `DUCKDB_MEMORY_LIMIT`)
    /// - `DUCKDB_MAX_TEMP_SIZE`
    /// - `DUCKDB_THREADS`
    /// - `DUCKDB_READ_POOL_SIZE` (clamped to `1..=16`, falling back to `default_read_pool`)
    /// - `DUCKDB_ALLOCATOR_FLUSH_THRESHOLD` (default `16MB`, `"off"`/`"none"`/`"0"` disables)
    /// - `DUCKDB_CHECKPOINT_THRESHOLD` (default `16MB`, `"off"`/`"none"`/`"0"` disables)
    pub fn from_env(memory_env_var: &str, default_read_pool: usize) -> Self {
        let memory_limit = std::env::var(memory_env_var)
            .ok()
            .filter(|v| !v.trim().is_empty())
            .or_else(|| {
                std::env::var("DUCKDB_MEMORY_LIMIT")
                    .ok()
                    .filter(|v| !v.trim().is_empty())
            })
            .and_then(|raw| {
                let trimmed = raw.trim().to_string();
                is_valid_memory_limit(&trimmed).then_some(trimmed)
            });

        let max_temp_directory_size = std::env::var("DUCKDB_MAX_TEMP_SIZE")
            .ok()
            .filter(|v| !v.trim().is_empty())
            .and_then(|raw| {
                let trimmed = raw.trim().to_string();
                is_valid_memory_limit(&trimmed).then_some(trimmed)
            });

        let threads = std::env::var("DUCKDB_THREADS")
            .ok()
            .and_then(|v| v.trim().parse::<usize>().ok())
            .filter(|&n| n >= 1)
            .map(|n| n.clamp(1, 64));

        let read_pool_size = std::env::var("DUCKDB_READ_POOL_SIZE")
            .ok()
            .and_then(|v| v.trim().parse::<usize>().ok())
            .map(|n| n.clamp(1, 16))
            .unwrap_or(default_read_pool.clamp(1, 16));

        let allocator_flush_threshold = parse_optional_threshold_env(
            "DUCKDB_ALLOCATOR_FLUSH_THRESHOLD",
            DEFAULT_ALLOCATOR_FLUSH_THRESHOLD,
        );
        let checkpoint_threshold = parse_optional_threshold_env(
            "DUCKDB_CHECKPOINT_THRESHOLD",
            DEFAULT_CHECKPOINT_THRESHOLD,
        );

        Self {
            memory_limit,
            max_temp_directory_size,
            threads,
            read_pool_size,
            allocator_flush_threshold,
            checkpoint_threshold,
        }
    }
}

fn parse_optional_threshold_env(env_var: &str, default_val: &str) -> Option<String> {
    match std::env::var(env_var) {
        Ok(raw) => {
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                return Some(default_val.to_string());
            }
            let lower = trimmed.to_ascii_lowercase();
            if matches!(lower.as_str(), "0" | "off" | "none" | "false") {
                return None;
            }
            if is_valid_memory_limit(trimmed) {
                Some(trimmed.to_string())
            } else {
                Some(default_val.to_string())
            }
        }
        Err(_) => Some(default_val.to_string()),
    }
}

/// Returns the `<db_path>.tmp` spill directory path for a file-backed DuckDB database.
pub fn temp_dir_for_db(db_path: &Path) -> PathBuf {
    let mut tmp_os = db_path.as_os_str().to_os_string();
    tmp_os.push(".tmp");
    PathBuf::from(tmp_os)
}

/// Escapes a string for safe interpolation inside single-quoted SQL literals (`'` -> `''`).
pub fn escape_sql_string(val: &str) -> String {
    val.replace('\'', "''")
}

/// Removes an orphaned `<db_path>.tmp` spill directory left behind by a prior crash
/// before opening DuckDB. Safe on startup because only a single process owns the DB.
pub fn cleanup_stale_temp_dir(db_path: &Path) -> bool {
    let tmp_path = temp_dir_for_db(db_path);
    if tmp_path.is_dir() {
        std::fs::remove_dir_all(&tmp_path).is_ok()
    } else if tmp_path.exists() {
        std::fs::remove_file(&tmp_path).is_ok()
    } else {
        false
    }
}

/// Validates a DuckDB memory limit string against `^\d+(KB|MB|GB|KiB|MiB|GiB)$`
/// so it is safe to interpolate into `SET memory_limit = '<val>'`.
pub fn is_valid_memory_limit(val: &str) -> bool {
    const UNITS: &[&str] = &["KiB", "MiB", "GiB", "KB", "MB", "GB"];
    let Some(digits) = UNITS.iter().find_map(|unit| val.strip_suffix(unit)) else {
        return false;
    };
    !digits.is_empty()
        && digits.len() <= 10
        && digits.bytes().all(|b| b.is_ascii_digit())
        && digits.parse::<u64>().is_ok_and(|n| n > 0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_memory_limit_strings() {
        for valid in ["160MB", "48MB", "1GB", "512KB", "128MiB", "2GiB", "64KiB"] {
            assert!(is_valid_memory_limit(valid), "should accept {valid}");
        }
        for invalid in [
            "",
            "0MB",
            "MB",
            "160 MB",
            "-16MB",
            "160TB",
            "160MB; DROP TABLE spans;",
            "160MB'",
            "abcMB",
        ] {
            assert!(!is_valid_memory_limit(invalid), "should reject {invalid}");
        }
    }

    #[test]
    fn cleans_up_stale_temp_directory() {
        let base =
            std::env::temp_dir().join(format!("duckdb-cleanup-test-{}.duckdb", std::process::id()));
        let mut tmp_os = base.as_os_str().to_os_string();
        tmp_os.push(".tmp");
        let tmp_dir = PathBuf::from(tmp_os);
        let _ = std::fs::remove_dir_all(&tmp_dir);
        std::fs::create_dir_all(&tmp_dir).unwrap();
        std::fs::write(tmp_dir.join("duckdb_temp_storage_0.tmp"), b"stale").unwrap();

        assert!(cleanup_stale_temp_dir(&base));
        assert!(!tmp_dir.exists());
        assert!(!cleanup_stale_temp_dir(&base));
    }

    #[test]
    fn builds_temp_dir_and_escapes_sql_strings() {
        let p = Path::new("/data/projects/01ABC.duckdb");
        assert_eq!(temp_dir_for_db(p), PathBuf::from("/data/projects/01ABC.duckdb.tmp"));
        assert_eq!(escape_sql_string("/tmp/o'reilly/a'b.tmp"), "/tmp/o''reilly/a''b.tmp");
    }
}
