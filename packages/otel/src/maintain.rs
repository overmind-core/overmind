//! Keeping the telemetry store in few files.
//!
//! Every load makes a file in each table. Many small ones make a query slow, and to write all rows
//! again every minute would cost more than to load them. So files of about the same size become one
//! of the next size, and a row is written again four times until its file is large.

use anyhow::{Context, Result};
use duckdb::Connection;

use crate::lake::Lake;

/// This many files of about the same size become one.
pub const FILES_TOGETHER: usize = 8;
/// From this size on a file waits for `tidy`.
const LARGE_FILE_BYTES: u64 = 32 << 20;
const SMALLEST_FILE_BYTES: u64 = 64 << 10;
/// Whole spans go together while the memory holds the text of all of them several times. The size
/// on the disk says little: the calls of an agent repeat its history, which takes no room there.
const TEXT_SHARE: u64 = 64;
/// This many new files of whole spans are looked at. The older ones are large.
const NEW_FILES: usize = 100;
/// The share of deleted rows with which a file is written again.
const DELETED_SHARE: f64 = 0.2;
/// A file that the list no longer names stays for some days, so that a backup of Postgres from
/// these days finds every file that it names.
const BACKUP_DAYS: u32 = 7;
const TABLES: [&str; 7] =
    ["spans", "bodies", "traces", "sessions", "scores", "logs", "metric_points"];

impl Lake {
    /// Puts small files together where there are enough of them. The writer does it between two
    /// loads, which delete rows from the same files: those of the traces that grow. DuckLake's own
    /// merge leaves out every file that has a deleted row.
    pub fn merge_small_files(&self) -> Result<()> {
        let conn = self.writer();
        let mut done = Ok(());
        for table in TABLES {
            let files = if table == "bodies" {
                files_to_merge(text_in_new_files(&conn)?, self.memory_bytes / TEXT_SHARE)
            } else {
                files_to_merge(small_files(&conn, table)?, LARGE_FILE_BYTES)
            };
            if files.is_empty() {
                continue;
            }
            let files = files.join(", ");
            let merged = conn.execute_batch(&format!(
                "BEGIN;
                 INSERT INTO lake.{table} SELECT * FROM lake.{table} WHERE filename IN ({files});
                 DELETE FROM lake.{table} WHERE filename IN ({files});
                 COMMIT"
            ));
            // The other tables do not wait for one that fails.
            if let Err(error) = merged {
                let _ = conn.execute_batch("ROLLBACK");
                done = Err(error).with_context(|| format!("merging files of {table}"));
            }
        }
        done
    }

    /// Writes files again that lost many of their rows. The writer does this too between two loads.
    pub fn drop_deleted_rows(&self) -> Result<()> {
        let conn = self.writer();
        for table in TABLES {
            conn.execute_batch(&format!(
                "CALL ducklake_rewrite_data_files('lake', '{table}',
                     delete_threshold => {DELETED_SHARE})"
            ))?;
        }
        Ok(())
    }

    /// Forgets the earlier states of the store that no query can still be reading, and removes the
    /// files that only they named.
    pub fn clean_up(&self) -> Result<()> {
        self.reader()?.execute_batch(&format!(
            "CALL ducklake_expire_snapshots('lake', older_than => now() - INTERVAL 10 MINUTE);
             CALL ducklake_cleanup_old_files('lake',
                 older_than => now() - INTERVAL {BACKUP_DAYS} DAY);"
        ))?;
        Ok(())
    }

    /// Fills up the files that are not small, and removes those that a failed commit left behind.
    /// Any process does it beside the loads: these files seldom change, and when a load changes
    /// one first, the merge fails and is done another time. Large files of whole spans would not
    /// fit in the memory together.
    pub fn tidy(&self) -> Result<()> {
        let conn = self.reader()?;
        for table in TABLES.into_iter().filter(|table| *table != "bodies") {
            conn.execute_batch(&format!(
                "CALL ducklake_merge_adjacent_files('lake', '{table}',
                     min_file_size => {LARGE_FILE_BYTES})"
            ))?;
        }
        conn.execute_batch(&format!(
            "CALL ducklake_delete_orphaned_files('lake',
                 older_than => now() - INTERVAL {BACKUP_DAYS} DAY)"
        ))?;
        Ok(())
    }
}

/// The names of the small files of a table, quoted, with their sizes.
fn small_files(conn: &Connection, table: &str) -> Result<Vec<(String, u64)>> {
    let mut stmt = conn.prepare(&format!(
        "SELECT '''' || data_file || '''', data_file_size_bytes
         FROM ducklake_list_files('lake', '{table}')
         WHERE data_file_size_bytes < {LARGE_FILE_BYTES}"
    ))?;
    let files = stmt.query_map([], |row| Ok((row.get(0)?, row.get(1)?)))?;
    Ok(files.collect::<duckdb::Result<_>>()?)
}

/// The names of the newest files of whole spans, quoted, with the size of the text in them. A name
/// starts with the time at which the file was made.
fn text_in_new_files(conn: &Connection) -> Result<Vec<(String, u64)>> {
    let newest = format!(
        "SELECT '''' || data_file || '''' FROM ducklake_list_files('lake', 'bodies')
         ORDER BY data_file DESC LIMIT {NEW_FILES}"
    );
    let names = conn
        .prepare(&newest)?
        .query_map([], |row| row.get(0))?
        .collect::<duckdb::Result<Vec<String>>>()?;
    if names.is_empty() {
        return Ok(Vec::new());
    }
    let mut stmt = conn.prepare(&format!(
        "SELECT '''' || file_name || '''', sum(total_uncompressed_size)::UBIGINT
         FROM parquet_metadata([{}]) GROUP BY file_name",
        names.join(", ")
    ))?;
    let files = stmt.query_map([], |row| Ok((row.get(0)?, row.get(1)?)))?;
    Ok(files.collect::<duckdb::Result<_>>()?)
}

/// The files of the largest size of which there are enough, with all smaller ones. From `large` on
/// a file stays as it is.
fn files_to_merge(mut files: Vec<(String, u64)>, large: u64) -> Vec<String> {
    let mut size = large;
    loop {
        let from = if size > SMALLEST_FILE_BYTES { size / 8 } else { 0 };
        files.retain(|(_, bytes)| *bytes < size);
        if files.iter().filter(|(_, bytes)| *bytes >= from).count() >= FILES_TOGETHER {
            let mut room = FILES_TOGETHER as u64 * size;
            files.retain(|(_, bytes)| {
                let fits = *bytes <= room;
                room -= if fits { *bytes } else { 0 };
                fits
            });
            return files.into_iter().map(|(name, _)| name).collect();
        }
        if from == 0 {
            return Vec::new();
        }
        size = from;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn files_of_one_size_go_together_with_all_smaller_ones() {
        let merged = |sizes: &[u64]| {
            let files = sizes.iter().map(|size| (size.to_string(), size << 10)).collect();
            files_to_merge(files, LARGE_FILE_BYTES).len()
        };
        assert_eq!(merged(&[5; 7]), 0);
        assert_eq!(merged(&[5; 8]), 8);
        // One large and two medium files stay, however many small ones come.
        assert_eq!(merged(&[&[20_000, 600, 600][..], &[5; 9]].concat()), 9);
        assert_eq!(merged(&[&[600; 8][..], &[5; 3]].concat()), 11);
        assert_eq!(merged(&[&[20_000][..], &[600; 7], &[70; 7], &[5; 7]].concat()), 0);
        // Many that waited go in several rounds.
        assert_eq!(merged(&[4_000; 20]), 8);
    }
}
