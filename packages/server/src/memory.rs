//! How much memory this process may use.

use std::time::Duration;

use anyhow::{Context, Result};
use serde_json::Value;

const MIB: u64 = 1024 * 1024;

/// The smallest limit that applies. A Fargate task sees the memory of the whole host and no
/// cgroup limit, so there the task's own metadata has to answer.
pub async fn process_limit() -> Result<u64> {
    let task = match std::env::var("ECS_CONTAINER_METADATA_URI_V4") {
        Ok(uri) => Some(
            task_limit(&uri)
                .await
                .context("reading the memory limit of this ECS task")?,
        ),
        Err(_) => None,
    };
    let cgroup = [
        "/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes",
    ]
    .iter()
    .find_map(|path| std::fs::read_to_string(path).ok()?.trim().parse().ok());
    let machine = std::fs::read_to_string("/proc/meminfo")
        .ok()
        .and_then(|text| machine_bytes(&text));
    [task, cgroup, machine]
        .into_iter()
        .flatten()
        .min()
        .context("this system reports no memory size")
}

async fn task_limit(uri: &str) -> Result<u64> {
    let task: Value = reqwest::Client::new()
        .get(format!("{uri}/task"))
        .timeout(Duration::from_secs(5))
        .send()
        .await?
        .error_for_status()?
        .json()
        .await?;
    task_bytes(&task).context("the task has no memory limit")
}

fn task_bytes(task: &Value) -> Option<u64> {
    Some(task.get("Limits")?.get("Memory")?.as_u64()? * MIB)
}

fn machine_bytes(meminfo: &str) -> Option<u64> {
    let line = meminfo.lines().find_map(|l| l.strip_prefix("MemTotal:"))?;
    let kib: u64 = line.trim().strip_suffix("kB")?.trim().parse().ok()?;
    Some(kib * 1024)
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn reads_the_task_limit_and_the_machine_size() {
        let task = json!({ "Limits": { "CPU": 2, "Memory": 4096 }, "Containers": [] });
        assert_eq!(task_bytes(&task), Some(4096 * MIB));
        assert_eq!(task_bytes(&json!({ "Limits": {} })), None);
        assert_eq!(
            machine_bytes("MemTotal:       32470848 kB\nMemFree:  1 kB\n"),
            Some(32_470_848 * 1024)
        );
    }
}
