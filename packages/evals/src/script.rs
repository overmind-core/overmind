//! Runs a check's own Python script in a separate interpreter.
//! The interpreter's code, limits and audit are `overbae/innermind/checks/runner.py`.

use std::{
    io::{BufRead, BufReader, Write},
    process::{Child, ChildStdin, Command, Stdio},
    sync::{LazyLock, Mutex, mpsc},
    time::Duration,
};

use serde_json::{Map, Value, json};
use tokio::sync::Semaphore;
use trace_types::SpanRecord;

use crate::{evidence, model::Metric};

const RUNNER: &str = include_str!("../../../overbae/innermind/checks/runner.py");
const WALL_LIMIT: Duration = Duration::from_secs(15);
const MAX_INTERPRETERS: usize = 2;
/// An interpreter that has grown well past a fresh one is replaced.
const MAX_RESIDENT_KB: u64 = 64 * 1024;
/// Text a neighbouring span carries; its full payload would copy a large trace into every call.
const NEIGHBOUR_TEXT: usize = 4_000;
/// The `nobody` account: it cannot read this process's environment.
#[cfg(unix)]
const UNPRIVILEGED: u32 = 65_534;

static SLOTS: LazyLock<Semaphore> = LazyLock::new(|| Semaphore::new(MAX_INTERPRETERS));
static IDLE: Mutex<Vec<Interpreter>> = Mutex::new(Vec::new());

struct Interpreter {
    child: Child,
    stdin: ChildStdin,
    lines: mpsc::Receiver<String>,
}

impl Interpreter {
    fn start() -> Result<Self, String> {
        let python = std::env::var("EVALS_PYTHON").unwrap_or_else(|_| "python3".into());
        let mut command = Command::new(python);
        command
            .args(["-I", "-c", RUNNER])
            .env_clear()
            .env("PATH", "/usr/local/bin:/usr/bin:/bin")
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .current_dir("/")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        #[cfg(unix)]
        if std::fs::metadata("/proc/self").is_ok_and(|own| {
            use std::os::unix::fs::MetadataExt;
            own.uid() == 0
        }) {
            use std::os::unix::process::CommandExt;
            command.uid(UNPRIVILEGED).gid(UNPRIVILEGED);
        }
        let mut child = command
            .spawn()
            .map_err(|err| format!("script runner could not start: {err}"))?;
        let (Some(stdin), Some(stdout)) = (child.stdin.take(), child.stdout.take()) else {
            return Err("script runner could not start".into());
        };
        let (sender, lines) = mpsc::channel();
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                if sender.send(line).is_err() {
                    break;
                }
            }
        });
        Ok(Self {
            child,
            stdin,
            lines,
        })
    }

    /// After an error the interpreter must not be used again.
    fn ask(&mut self, request: &[u8]) -> Result<Value, String> {
        let sent = self
            .stdin
            .write_all(request)
            .and_then(|()| self.stdin.write_all(b"\n"))
            .and_then(|()| self.stdin.flush());
        if sent.is_err() {
            return Err("script used more memory or CPU than allowed".into());
        }
        let line = self
            .lines
            .recv_timeout(WALL_LIMIT)
            .map_err(|err| match err {
                mpsc::RecvTimeoutError::Timeout => format!(
                    "script ran longer than {}s and was stopped",
                    WALL_LIMIT.as_secs()
                ),
                mpsc::RecvTimeoutError::Disconnected => {
                    "script used more memory or CPU than allowed".into()
                }
            })?;
        serde_json::from_str(&line)
            .map_err(|err| format!("script runner returned invalid JSON: {err}"))
    }

    fn reusable(&self) -> bool {
        let Ok(status) = std::fs::read_to_string(format!("/proc/{}/status", self.child.id()))
        else {
            return true;
        };
        status
            .lines()
            .find_map(|line| line.strip_prefix("VmRSS:"))
            .and_then(|rest| rest.split_whitespace().next()?.parse::<u64>().ok())
            .is_none_or(|resident| resident <= MAX_RESIDENT_KB)
    }
}

impl Drop for Interpreter {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn idle() -> std::sync::MutexGuard<'static, Vec<Interpreter>> {
    IDLE.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn ask(request: &[u8]) -> Result<Value, String> {
    let mut waiting = idle().pop();
    if let Some(found) = &mut waiting
        && !matches!(found.child.try_wait(), Ok(None))
    {
        waiting = None;
    }
    let mut interpreter = match waiting {
        Some(found) => found,
        None => Interpreter::start()?,
    };
    let answer = interpreter.ask(request)?;
    if interpreter.reusable() {
        idle().push(interpreter);
    }
    Ok(answer)
}

/// Never fails: a script's failure is the metric, because it fails the same way on a retry.
pub async fn evaluate(name: &str, source: &str, span: &SpanRecord, trace: &[&SpanRecord]) -> Metric {
    let Ok(_slot) = SLOTS.acquire().await else {
        return Metric::errored(name, "script runner is closed");
    };
    // Only a running script holds a copy of its trace.
    let request = payload(source, span, trace).to_string().into_bytes();
    match tokio::task::spawn_blocking(move || ask(&request)).await {
        Ok(Ok(answer)) => metric(name, &answer),
        Ok(Err(reason)) => Metric::errored(name, reason),
        Err(_) => Metric::errored(name, "script runner failed"),
    }
}

fn metric(name: &str, answer: &Value) -> Metric {
    let reason = answer["explanation"].as_str().unwrap_or_default();
    match (answer["outcome"].as_str(), answer["score"].as_f64()) {
        (Some("scored"), Some(score)) => Metric::checked(name, score, reason),
        (Some("abstained"), _) => Metric::abstained(name, reason),
        _ => Metric::errored(
            name,
            if reason.is_empty() {
                "script error"
            } else {
                reason
            },
        ),
    }
}

fn payload(source: &str, span: &SpanRecord, trace: &[&SpanRecord]) -> Value {
    let mut spans = vec![view(span)];
    spans.extend(
        trace
            .iter()
            .filter(|item| item.span_id != span.span_id)
            .map(|item| clip(view(item))),
    );
    json!({ "source": source, "span_id": span.span_id, "spans": spans })
}

/// The fields a script may read, named by `SPAN_FIELDS` in the runner.
fn view(span: &SpanRecord) -> Value {
    let expected = evidence::read_expected(span);
    json!({
        "span_id": span.span_id,
        "parent_id": span.parent_span_id.as_deref().filter(|id| !id.is_empty()),
        "trace_id": span.trace_id,
        "span_type": evidence::classify_span_type(span),
        "name": span.name,
        "tool": if evidence::is_tool(span) { evidence::tool_name(span) } else { String::new() },
        "status": evidence::status(span),
        "input": evidence::read_input(span),
        "output": evidence::read_output(span),
        "expected": if expected.is_empty() { Value::Null } else { Value::String(expected) },
        "duration_s": evidence::seconds(span),
        "usage": evidence::usage_attributes(span),
        "attributes": span.attributes,
    })
}

fn clip(value: Value) -> Value {
    match value {
        Value::String(text) if text.chars().count() > NEIGHBOUR_TEXT => {
            let chars: Vec<char> = text.chars().collect();
            let keep = NEIGHBOUR_TEXT / 2;
            let head: String = chars[..keep].iter().collect();
            let tail: String = chars[chars.len() - keep..].iter().collect();
            Value::String(format!("{head} …[clipped]… {tail}"))
        }
        Value::Array(items) => Value::Array(items.into_iter().map(clip).collect()),
        Value::Object(fields) => Value::Object(
            fields
                .into_iter()
                .map(|(key, item)| (key, clip(item)))
                .collect::<Map<_, _>>(),
        ),
        other => other,
    }
}
