import argparse
import base64
import fcntl
import hashlib
import json
import os
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from queue import Empty
from uuid import UUID, uuid4

from jupyter_client import KernelManager

MAX_OUTPUT = 16 * 1024 * 1024
MAX_FILE = 10 * 1024 * 1024
MAX_INPUT = 256 * 1024 * 1024
MAX_REQUEST = 1024 * 1024
TAIL_BYTES = 512 * 1024
TAIL_CHARS = 12000
MAX_JOBS = 4
MAX_JOB_SECONDS = 14400
KERNEL_UID = 10001
CONTEXT_FILES = (
    "skills",
    "briefing.json",
    "input.json",
    "native.json",
    "presentation.json",
    "task.json",
    "context.json",
    "workflow.json",
    "runtime.json",
    "contract.json",
    "consumers.json",
    "GUIDE.md",
    "platform.json",
    "taxonomy.json",
    "research.json",
)


def save(path, value):
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w") as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def seal(root):
    root = Path(root).resolve()
    work = root / "work"
    work.mkdir(parents=True, exist_ok=True)
    context = root / "context"
    context.mkdir(exist_ok=True)
    if not (work / "data").exists():
        (root / "inputs").mkdir(exist_ok=True)
    for name in ("data", *CONTEXT_FILES):
        source = work / name
        target = root / "inputs" if name == "data" else context / name
        if source.exists() and not source.is_symlink():
            source.rename(target)
        if target.exists() and not source.exists() and not source.is_symlink():
            source.symlink_to(target, target_is_directory=name == "data")
    for directory in (root / "inputs", context):
        if directory.exists():
            for path in [*directory.rglob("*"), directory]:
                if path.is_symlink():
                    raise ValueError("Staged sources must not contain symlinks")
                path.chmod(0o755 if path.is_dir() else 0o444)


def relative_parts(path):
    if not isinstance(path, str) or "\0" in path:
        raise ValueError("File paths must be relative")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("File paths must be relative without empty or parent components")
    return parts


@contextmanager
def parent_descriptor(root, path, *, create=False):
    parts = relative_parts(path)
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, 0o755, dir_fd=descriptor)
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor, parts[-1]
    finally:
        os.close(descriptor)


def regular_bytes(descriptor, *, limit):
    before = os.fstat(descriptor)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ValueError("Transfers require a regular file without hard links")
    if before.st_size > limit:
        raise ValueError("File exceeds the transfer limit")
    with os.fdopen(os.dup(descriptor), "rb") as stream:
        data = stream.read(limit + 1)
    after = os.fstat(descriptor)
    if len(data) > limit:
        raise ValueError("File exceeds the transfer limit")
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
        after.st_size,
        after.st_mtime_ns,
        after.st_ctime_ns,
    ):
        raise ValueError("File changed during transfer")
    return data


def stage_input(root, payload):
    root = Path(root).resolve()
    relative_parts(payload["path"])
    digest = payload["sha256"]
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise ValueError("Input checksum is invalid")
    directory = root / "inputs"
    directory.mkdir(exist_ok=True)
    transfer = "transfer-" + str(UUID(payload["transfer"]))
    with parent_descriptor(root / ".session", transfer) as (private, name):
        lock = os.open("stage.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=private)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=private)
            try:
                data = regular_bytes(descriptor, limit=MAX_INPUT)
                if len(data) != payload["bytes"] or hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError("Input checksum or size changed")
                os.fchmod(descriptor, 0o444)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            with parent_descriptor(directory, payload["path"], create=True) as (parent, leaf):
                try:
                    existing = os.open(
                        leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
                    )
                except FileNotFoundError:
                    # Only this root-owned publisher writes inputs; the lock makes rename exclusive.
                    os.rename(name, leaf, src_dir_fd=private, dst_dir_fd=parent)
                else:
                    try:
                        if regular_bytes(existing, limit=MAX_INPUT) != data:
                            raise ValueError("Input identity conflict")
                    finally:
                        os.close(existing)
                    os.unlink(name, dir_fd=private)
                os.fsync(parent)
        finally:
            os.close(lock)
    return {"path": payload["path"], "sha256": digest, "bytes": len(data)}


def output_file(root, path):
    with parent_descriptor(Path(root) / "work", path) as (parent, name):
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            data = regular_bytes(descriptor, limit=MAX_FILE)
        finally:
            os.close(descriptor)
    return {
        "base64": base64.b64encode(data).decode(),
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def file_request(root, payload):
    root = Path(root).resolve()
    if payload["operation"] == "log":
        execution = str(UUID(payload["execution"]))
        runs = root / ".session" / "runs"
        record = json.loads((runs / f"{execution}.json").read_text())
        if record["state"] in {"accepted", "running"}:
            raise ValueError("Execution output is not terminal")
        suffix = "log" if record.get("command") is not None else "jsonl"
        with parent_descriptor(runs, f"{execution}.{suffix}") as (parent, name):
            try:
                descriptor = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
                )
            except FileNotFoundError:
                data = b""
            else:
                try:
                    data = regular_bytes(descriptor, limit=MAX_OUTPUT)
                finally:
                    os.close(descriptor)
        return {
            "base64": base64.b64encode(data).decode(),
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    if os.geteuid() == 0:
        os.setgroups([])
        os.setgid(KERNEL_UID)
        os.setuid(KERNEL_UID)
    if payload["operation"] == "output":
        return output_file(root, payload["path"])
    path = (root / "work" / payload["path"]).resolve()
    if not any(path.is_relative_to(root / area) for area in ("work", "inputs", "context")):
        raise ValueError(
            f"Path is outside the working directory {root / 'work'}. Give a path relative to "
            "it, such as report.md; task data is under data/."
        )
    if payload["operation"] == "write":
        if not path.is_relative_to(root / "work"):
            raise ValueError("Source and context files are read-only")
        data = payload["text"].encode()
        if len(data) > 10 * 1024 * 1024:
            raise ValueError("File exceeds the transfer limit")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return {
            "path": payload["path"],
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    with path.open("rb") as stream:
        data = stream.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise ValueError("File exceeds the transfer limit")
    return {"base64": base64.b64encode(data).decode()}


NETWORK_CREDENTIALS = ("HF_TOKEN",)


def kernel_environment(work):
    environment = {
        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
        "HOME": str(work),
        "IPYTHONDIR": str(work / ".ipython"),
        "JUPYTER_RUNTIME_DIR": str(work / ".jupyter"),
        "MPLBACKEND": "Agg",
        "TIKTOKEN_CACHE_DIR": "/opt/overmind-runtime/tokenizers",
        "PYTHONNOUSERSITE": "1",
        "LANG": "C.UTF-8",
    }
    # The platform sets OVERMIND_NETWORK only on a sandbox the user approved for internet access.
    if os.environ.get("OVERMIND_NETWORK") != "1":
        return environment | {"PIP_NO_INDEX": "1", "HF_HUB_OFFLINE": "1"}
    return environment | {
        name: os.environ[name] for name in NETWORK_CREDENTIALS if os.environ.get(name)
    }


class WorkspaceKernelManager(KernelManager):
    def write_connection_file(self, **kwargs):
        super().write_connection_file(**kwargs)
        # The provisioner rewrites this file immediately before launching the lower-privilege kernel.
        if os.geteuid() == 0:
            os.chown(self.connection_file, 0, KERNEL_UID)
            Path(self.connection_file).chmod(0o640)


def drawn_tail(path):
    """Recent output as a terminal shows it: a redrawn line appears as last drawn."""
    size = path.stat().st_size if path.exists() else 0
    if not size:
        return "", False
    with path.open("rb") as stream:
        stream.seek(max(0, size - TAIL_BYTES))
        text = stream.read().decode(errors="replace")
    cut = size > TAIL_BYTES
    text = "\n".join(
        ([write for write in line.split("\r") if write] or [""])[-1] for line in text.split("\n")
    )
    if cut or len(text) > TAIL_CHARS:
        text = text[-TAIL_CHARS:]
        text = text[text.find("\n") + 1 :]
        cut = True
    return text, cut


class Session:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.work = self.root / "work"
        self.private = self.root / ".session"
        self.private.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.private.chmod(0o700)
        self.work.mkdir(exist_ok=True)
        self.runs = self.private / "runs"
        self.runs.mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.manager = None
        self.client = None
        self.active = None
        self.jobs = {}
        self.meta_path = self.private / "kernel.json"
        self.meta = json.loads(self.meta_path.read_text()) if self.meta_path.exists() else {}
        # A new supervisor cannot infer the state of an orphaned Python namespace.
        self.fenced = bool(self.meta)
        for path in self.runs.glob("*.json"):
            record = json.loads(path.read_text())
            if record["state"] in {"accepted", "running"}:
                record.update(state="unknown", reason="supervisor_restarted")
                save(path, record)
        if os.geteuid() == 0:
            os.chown(self.work, KERNEL_UID, KERNEL_UID)
        if not self.fenced:
            self.start_kernel()

    def start_kernel(self):
        generation = str(uuid4())
        directory = self.root / "kernel"
        directory.mkdir(exist_ok=True, mode=0o755)
        connection = directory / f"{generation}.json"
        manager = WorkspaceKernelManager(connection_file=str(connection))
        manager.kernel_spec.argv = [
            sys.executable,
            "-m",
            "ipykernel_launcher",
            "-f",
            "{connection_file}",
            # The connection flags belong to IPython. Scripts in the workspace own their argument parser.
            "--IPKernelApp.exec_lines=__import__('sys').argv[:] = ['workspace.py']",
        ]
        manager.write_connection_file()
        options = (
            {"user": KERNEL_UID, "group": KERNEL_UID, "extra_groups": []}
            if os.geteuid() == 0
            else {}
        )
        with (self.private / f"kernel-{generation}.log").open("a") as log:
            manager.start_kernel(
                cwd=str(self.work),
                env=kernel_environment(self.work),
                stdout=log,
                stderr=log,
                start_new_session=True,
                **options,
            )
        self.manager = manager
        self.meta = {
            "generation": generation,
            "pid": manager.provisioner.pid,
            "connection_file": str(connection),
        }
        save(self.meta_path, self.meta)
        client = manager.blocking_client()
        client.start_channels()
        client.wait_for_ready(timeout=30)
        self.client = client
        self.fenced = False

    def health(self):
        return {
            "supervisor_pid": os.getpid(),
            "generation": self.meta.get("generation"),
            "pid": self.meta.get("pid"),
            # A running terminal job holds the workspace open exactly as a running program does.
            "active": self.active or next(iter(self.jobs), None),
            "fenced": self.fenced,
            "alive": bool(self.manager and self.manager.is_alive()),
        }

    def record(self, execution):
        return self.runs / f"{UUID(execution)}.json"

    def status(self, execution, offset=0):
        if type(offset) is not int or offset < 0:
            raise ValueError("Invalid output offset")
        record = json.loads(self.record(execution).read_text())
        record.pop("code", None)
        terminal = record.pop("command", None) is not None
        output = self.runs / f"{execution}.{'log' if terminal else 'jsonl'}"
        text = output.read_text() if output.exists() else ""
        record.update(
            output=text[offset : offset + 32000],
            offset=offset,
            next_offset=offset + 32000 if len(text) > offset + 32000 else None,
            total_output_chars=len(text),
        )
        if terminal:
            record["tail"], record["tail_truncated"] = drawn_tail(output)
        return record

    def submit(self, execution, code, timeout=120):
        execution = str(UUID(execution))
        if not isinstance(code, str) or not 1 <= len(code) <= 100000:
            raise ValueError("Code must contain 1–100000 characters")
        if type(timeout) is not int or not 1 <= timeout <= 1200:
            raise ValueError("Execution timeout must be 1–1200 seconds")
        digest = hashlib.sha256(json.dumps([code, timeout]).encode()).hexdigest()
        with self.lock:
            path = self.record(execution)
            if path.exists():
                record = json.loads(path.read_text())
                if record["request_sha256"] != digest:
                    raise ValueError("Execution identity conflicts with a different request")
                return self.status(execution)
            if self.fenced or not self.manager.is_alive():
                raise ValueError("Kernel state is unknown or lost; reset before executing")
            if self.active:
                raise ValueError("Another execution is active; inspect its receipt")
            record = {
                "execution": execution,
                "request_sha256": digest,
                "code": code,
                "generation": self.meta["generation"],
                "state": "accepted",
                "timeout": timeout,
                "accepted_at": time.time(),
            }
            save(path, record)
            self.active = execution
            threading.Thread(target=self.execute, args=(record,), daemon=True).start()
            return self.status(execution)

    def start(self, execution, command, timeout=900):
        execution = str(UUID(execution))
        if not isinstance(command, str) or not 1 <= len(command) <= 8000:
            raise ValueError("Command must contain 1–8000 characters")
        if type(timeout) is not int or not 1 <= timeout <= MAX_JOB_SECONDS:
            raise ValueError(f"Terminal timeout must be 1–{MAX_JOB_SECONDS} seconds")
        digest = hashlib.sha256(json.dumps([command, timeout]).encode()).hexdigest()
        with self.lock:
            path = self.record(execution)
            if path.exists():
                if json.loads(path.read_text())["request_sha256"] != digest:
                    raise ValueError("Execution identity conflicts with a different request")
                return self.status(execution)
            if len(self.jobs) >= MAX_JOBS:
                raise ValueError(
                    f"{MAX_JOBS} terminal jobs are running; wait for one or interrupt it"
                )
            record = {
                "execution": execution,
                "request_sha256": digest,
                "command": command,
                "state": "running",
                "timeout": timeout,
                "accepted_at": time.time(),
                "started_at": time.time(),
            }
            options = (
                {"user": KERNEL_UID, "group": KERNEL_UID, "extra_groups": []}
                if os.geteuid() == 0
                else {}
            )
            with path.with_suffix(".log").open("ab") as log:
                process = subprocess.Popen(
                    ["bash", "-c", command],
                    cwd=str(self.work),
                    env=kernel_environment(self.work) | {"PYTHONUNBUFFERED": "1"},
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    **options,
                )
            save(path, record)
            self.jobs[execution] = process
            threading.Thread(target=self.follow, args=(record, process), daemon=True).start()
            return self.status(execution)

    def follow(self, record, process):
        path = self.record(record["execution"])
        interruption, log = path.with_suffix(".interrupt"), path.with_suffix(".log")
        deadline = time.monotonic() + record["timeout"]
        kill_at = None
        reason = None
        while process.poll() is None:
            if kill_at is None:
                reason = (
                    "interrupted"
                    if interruption.exists()
                    else "timed_out"
                    if time.monotonic() > deadline
                    else "output_limit_exceeded"
                    if log.stat().st_size > MAX_OUTPUT
                    else None
                )
                if reason:
                    # The job leads its own process group: its children stop with it.
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGINT)
                    kill_at = time.monotonic() + 10
            elif time.monotonic() > kill_at:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            time.sleep(0.2)
        record.update(
            state="completed",
            exit_code=process.returncode,
            timed_out=reason == "timed_out",
            finished_at=time.time(),
            **({"reason": reason} if reason else {}),
        )
        save(path, record)
        with self.lock:
            self.jobs.pop(record["execution"], None)

    def execute(self, record):
        path = self.record(record["execution"])
        interruption = path.with_suffix(".interrupt")
        reply = None
        try:
            with self.lock:
                if interruption.exists():
                    raise RuntimeError("interrupted_before_dispatch")
                record.update(state="running", started_at=time.time())
                save(path, record)
                message = self.client.execute(record["code"], allow_stdin=False, stop_on_error=True)
                record["message_id"] = message
                save(path, record)
            deadline = time.monotonic() + record["timeout"]
            interrupt_deadline = None
            manual_deadline = None
            interrupted = False
            timed_out = False
            executing = False
            size = 0
            idle = False
            with path.with_suffix(".jsonl").open("a") as output:
                while not (idle and reply is not None):
                    if not self.manager.is_alive():
                        raise RuntimeError("kernel_lost")
                    if manual_deadline is None and interruption.exists():
                        manual_deadline = json.loads(interruption.read_text())["deadline"]
                        interrupt_deadline = (
                            manual_deadline
                            if interrupt_deadline is None
                            else min(interrupt_deadline, manual_deadline)
                        )
                    if not timed_out and time.monotonic() > deadline:
                        timed_out = True
                        interrupt_deadline = min(
                            interrupt_deadline or float("inf"), time.monotonic() + 10
                        )
                    try:
                        event = self.client.get_iopub_msg(timeout=0.1)
                        if event.get("parent_header", {}).get("msg_id") == message:
                            kind, content = event["msg_type"], event["content"]
                            if kind == "execute_input":
                                executing = True
                            if kind == "status" and content["execution_state"] == "idle":
                                idle = True
                            if kind in {
                                "stream",
                                "error",
                                "execute_result",
                                "display_data",
                                "update_display_data",
                            }:
                                line = (
                                    json.dumps({"type": kind, "content": content}, default=str)
                                    + "\n"
                                )
                                size += len(line.encode())
                                if size > MAX_OUTPUT:
                                    raise RuntimeError("execution_output_limit_exceeded")
                                output.write(line)
                                output.flush()
                                os.fsync(output.fileno())
                    except Empty:
                        pass
                    try:
                        event = self.client.get_shell_msg(timeout=0.01)
                        if event.get("parent_header", {}).get("msg_id") == message:
                            reply = event["content"]
                    except Empty:
                        pass
                    if idle and reply is not None:
                        break
                    if interrupt_deadline is not None:
                        if time.monotonic() >= interrupt_deadline:
                            raise RuntimeError("interrupt_not_acknowledged")
                        # execute_input belongs to this request; busy precedes signal readiness.
                        if executing and not idle and reply is None and not interrupted:
                            self.manager.interrupt_kernel()
                            interrupted = True
            record.update(
                state="completed",
                exit_code=0 if reply["status"] == "ok" else 1,
                error=reply.get("ename"),
                timed_out=timed_out,
            )
        except Exception as exc:
            self.fenced = True
            record.update(state="unknown", reason=str(exc))
            if reply is not None:
                record["reply"] = reply
            if self.manager and self.manager.is_alive():
                self.manager.interrupt_kernel()
        finally:
            record["finished_at"] = time.time()
            save(path, record)
            with self.lock:
                self.active = None

    def interrupt(self, execution):
        execution = str(UUID(execution))
        with self.lock:
            if self.active == execution or execution in self.jobs:
                path = self.record(execution).with_suffix(".interrupt")
                if not path.exists():
                    save(path, {"requested_at": time.time(), "deadline": time.monotonic() + 10})
            return self.status(execution)

    def reset(self):
        with self.lock:
            if self.active:
                raise ValueError("Interrupt and settle the active execution before reset")
            if self.client:
                self.client.stop_channels()
            if self.manager:
                self.manager.shutdown_kernel(now=True)
            elif self.meta:
                pid = self.meta["pid"]
                if sys.platform == "linux":
                    process = Path(f"/proc/{pid}/cmdline")
                    command = (
                        process.read_bytes().replace(b"\0", b" ").decode()
                        if process.exists()
                        else ""
                    )
                else:
                    command = subprocess.run(
                        ["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True
                    ).stdout
                if command:
                    if (
                        self.meta["connection_file"] not in command
                        or "ipykernel_launcher" not in command
                    ):
                        raise ValueError("Orphan process identity cannot be established")
                    os.killpg(pid, signal.SIGKILL)
            self.start_kernel()
            return self.health()

    def handle(self, request):
        operation = request["operation"]
        if operation == "health":
            return self.health()
        if operation == "submit":
            return self.submit(request["execution"], request["code"], request.get("timeout", 120))
        if operation == "start":
            return self.start(request["execution"], request["command"], request.get("timeout", 900))
        if operation == "status":
            return self.status(request["execution"], request.get("offset", 0))
        if operation == "interrupt":
            return self.interrupt(request["execution"])
        if operation == "reset":
            return self.reset()
        if operation == "close":
            if self.active or self.jobs:
                raise ValueError("Execution is still active")
            if self.manager:
                self.manager.shutdown_kernel(now=True)
                self.client.stop_channels()
            self.meta_path.unlink(missing_ok=True)
            self.fenced = True
            return {"closed": True}
        raise ValueError("Unknown session operation")


def request(root, payload):
    encoded = json.dumps(payload, ensure_ascii=False).encode() + b"\n"
    if len(encoded) > MAX_REQUEST:
        raise ValueError("Session request exceeds the transfer limit")
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(45)
        client.connect(str(Path(root) / ".session/socket"))
        client.sendall(encoded)
        with client.makefile("rb") as stream:
            line = stream.readline(MAX_REQUEST + 1)
            if not line or not line.endswith(b"\n") or len(line) > MAX_REQUEST:
                raise ConnectionError("Supervisor disconnected before acknowledging the request")
            result = json.loads(line)
    if "transport_error" in result:
        raise ValueError(result["transport_error"])
    return result


def serve(root):
    root = Path(root).resolve()
    private = root / ".session"
    private.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = (private / "server.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    session = Session(root)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                line = self.rfile.readline(MAX_REQUEST + 1)
                if not line.endswith(b"\n") or len(line) > MAX_REQUEST:
                    raise ValueError("Session request exceeds the transfer limit")
                payload = json.loads(line)
                result = session.handle(payload)
            except Exception as exc:
                result = {"transport_error": str(exc)}
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(json.dumps(result).encode() + b"\n")

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    address = private / "socket"
    address.unlink(missing_ok=True)
    with Server(str(address), Handler) as server:
        address.chmod(0o600)
        server.serve_forever()


def ensure(root):
    try:
        return request(root, {"operation": "health"})
    except (OSError, ValueError):
        pass
    private = Path(root) / ".session"
    private.mkdir(parents=True, exist_ok=True, mode=0o700)
    seal(root)
    with (private / "server.log").open("a") as log:
        subprocess.Popen(
            [sys.executable, "-m", "agent_runtime.session", "--root", str(root), "serve"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        try:
            return request(root, {"operation": "health"})
        except (OSError, ValueError):
            time.sleep(0.1)
    raise RuntimeError("Session startup failed; inspect supervisor log")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("operation", choices=["serve", "ensure", "request", "file", "stage"])
    args = parser.parse_args()
    if args.operation == "serve":
        serve(args.root)
    elif args.operation in {"file", "stage", "request"}:
        try:
            data = sys.stdin.buffer.read(64 * 1024 * 1024 + 1)
            if len(data) > 64 * 1024 * 1024:
                raise ValueError("Workspace request exceeds the transfer limit")
            handler = {"file": file_request, "stage": stage_input, "request": request}
            result = handler[args.operation](args.root, json.loads(data))
        except (ValueError, OSError) as refused:
            # A refused path is the caller's to correct: the reason alone, without a traceback.
            sys.exit(str(refused))
        print(json.dumps(result))
    else:
        print(json.dumps(ensure(args.root)))


if __name__ == "__main__":
    main()
