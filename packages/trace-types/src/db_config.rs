use std::path::{Path, PathBuf};

/// Held by everything that has a connection to one database file. DuckDB lets a process open a
/// file twice, and the two instances then overwrite each other.
#[derive(Debug)]
pub struct OpenFile;

/// Settings of a per-project database. Its tables only grow, so insertion order is not kept, and
/// freed memory goes back to the system early because many projects share one process.
pub fn settings_sql(db_path: &Path, memory_bytes: Option<u64>) -> String {
    let temp = temp_dir_for_db(db_path)
        .to_string_lossy()
        .replace('\'', "''");
    let memory = memory_bytes.map_or_else(String::new, |bytes| {
        format!("{} SET threads = {QUERY_THREADS};", memory_sql(bytes))
    });
    // DuckDB refuses this setting on other systems.
    let background = if cfg!(target_os = "linux") {
        "SET allocator_background_threads = true;"
    } else {
        ""
    };
    format!(
        "SET preserve_insertion_order = false;
         SET temp_directory = '{temp}';
         SET allocator_flush_threshold = '16MB';
         SET checkpoint_threshold = '16MB';
         {background}
         {memory}"
    )
}

pub fn memory_sql(bytes: u64) -> String {
    format!("SET memory_limit = '{bytes}B';")
}

/// Each thread of a query holds its own buffers, so a small memory limit allows few of them.
const QUERY_THREADS: usize = 2;

/// Where a query of this database spills.
pub fn temp_dir_for_db(db_path: &Path) -> PathBuf {
    let mut tmp_os = db_path.as_os_str().to_os_string();
    tmp_os.push(".tmp");
    PathBuf::from(tmp_os)
}

/// Removes the spill directory that a crash left behind. Only one process owns the database.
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
/// Whether DuckDB stopped at its memory limit.
pub fn is_out_of_memory(error: &impl std::fmt::Display) -> bool {
    format!("{error:#}").contains("Out of Memory Error")
}
