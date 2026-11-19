import argparse
import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from modal_shared import training_control
from modal_shared.training_monitoring import fingerprint
from training_runtime.artifacts import verify
from training_runtime.journal import Journal


class Bridge:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.contract = json.loads((self.directory / "execution.json").read_text())
        self.journal = Journal(directory)
        self.finished = threading.Event()

    def start(self, identity):
        if identity != self.contract["identity"]:
            raise ValueError("Execution identity differs from the staged program")
        with self.journal.connect() as db:
            previous = self.journal.fact("process", db=db)
            if previous:
                return previous
            process = {"state": "starting", "identity": identity}
            self.journal.save_fact("process", process, db=db)
        threading.Thread(target=self.run, daemon=True).start()
        return process

    def run(self):
        finished = threading.Event()
        started = time.monotonic()

        def usage(complete=False):
            if resources := self.contract.get("resources"):
                used = resource.getrusage(resource.RUSAGE_CHILDREN)
                self.journal.emit(
                    "heartbeat",
                    {
                        "compute_usage": {
                            "usage_id": resources["usage_id"],
                            "gpu_type": resources["gpu_type"],
                            "gpu_count": resources["gpu_count"],
                            "elapsed_seconds": time.monotonic() - started,
                            "cpu_core_seconds": used.ru_utime + used.ru_stime if complete else None,
                            "memory_gib_seconds": None,
                            "complete": complete,
                            "scope": "measured bridge execution including qualification; excludes provider boot and idle",
                        }
                    },
                )

        def export_events():
            while not finished.wait(5):
                usage()
                self.journal.export()

        exporter = threading.Thread(target=export_events, daemon=True)
        exporter.start()
        qualification = self.contract.get("qualification")
        qualified = not qualification or qualification["state"] != "pending"
        try:
            qualification = self.contract.get("qualification")
            if qualification and qualification["state"] == "pending":
                directory = self.directory / "qualification"
                directory.mkdir(exist_ok=True)
                shutil.copytree(
                    self.directory / "program", directory / "program", dirs_exist_ok=True
                )
                contract = {
                    **self.contract,
                    "phase": "recovery_qualification"
                    if self.contract.get("recovery")
                    else "qualification",
                }
                (directory / "execution.json").write_text(json.dumps(contract))
                result = Bridge(directory).execute(min(600, self.contract["limits"]["max_seconds"]))
                receipt_path = directory / "runtime-receipt.json"
                receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
                if (
                    result["state"] != "succeeded"
                    or receipt.get("optimizer_steps", 0) < 1
                    or receipt.get("finite_loss") is not True
                    or receipt.get("data") != self.contract["data_identity"]
                    or receipt.get("program") != self.contract["identity"]
                ):
                    raise RuntimeError(
                        "The retained program did not pass its isolated optimizer smoke run"
                    )
                if self.contract.get("recovery"):
                    recovery = self.contract["recovery"]
                    if (
                        receipt.get("restored_step") != recovery["step"]
                        or receipt.get("optimizer_verified") is not True
                        or receipt.get("scheduler_verified") is not True
                        or receipt.get("checkpoint") != recovery["manifest"]
                        or receipt["optimizer_steps"] <= recovery["step"]
                    ):
                        raise RuntimeError(
                            "The isolated recovery probe did not restore and advance the full training state"
                        )
                self.journal.emit(
                    "qualification",
                    {
                        "identity": qualification["identity"],
                        "state": "passed",
                        "evidence": {"optimizer": receipt, "artifact": result["identity"]},
                        "scope": "bounded optimizer smoke and artifact integrity; task quality remains unmeasured",
                    },
                )
                qualified = True
            remaining = self.contract["limits"]["max_seconds"] - (time.monotonic() - started)
            if remaining <= 0:
                raise RuntimeError("Execution allowance exhausted during qualification")
            if any(command["operation"] == "stop" for command in self.journal.pending()):
                state = {"state": "stopped"}
            else:
                state = self.execute(remaining)
        except Exception as exc:
            if not qualified:
                log = self.directory / "qualification" / "stdout.log"
                self.journal.emit(
                    "qualification",
                    {
                        "identity": qualification["identity"],
                        "state": "failed",
                        "evidence": {
                            "failure": str(exc)[:2000],
                            "log_tail": log.read_text(errors="replace")[-4000:]
                            if log.exists()
                            else "",
                        },
                    },
                )
            state = {"state": "failed", "error": str(exc)[:2000]}
        finally:
            finished.set()
            exporter.join()
            usage(complete=True)
            # The provider may stop polling as soon as it receives the terminal event.
            self.journal.emit("state", state)
            self.journal.save_fact(
                "process",
                {
                    "state": "failed" if state["state"] == "failed" else "exited",
                    "exit_code": 1 if state["state"] == "failed" else 0,
                    "identity": self.contract["identity"],
                },
            )
            self.journal.export()
            self.finished.set()

    def execute(self, timeout):
        program = self.directory / "program"
        manifest = self.contract["manifest"]
        entrypoint = (program / manifest["entrypoint"]).resolve()
        if not entrypoint.is_relative_to(program.resolve()):
            raise ValueError("Program entrypoint is outside the retained package")
        for relative, digest in self.contract["files"].items():
            path = (program / relative).resolve()
            if (
                not path.is_relative_to(program.resolve())
                or fingerprint(path.read_text()) != digest
            ):
                raise ValueError("Retained program file identity changed")
        environment = {
            key: os.environ[key]
            for key in (
                "PATH",
                "PYTHONPATH",
                "LD_LIBRARY_PATH",
                "CUDA_VISIBLE_DEVICES",
                "NVIDIA_VISIBLE_DEVICES",
                "HOME",
                "HF_HOME",
                "TRL_SRC",
                "UNSLOTH_COMPILE_DISABLE",
                "UNSLOTH_DISABLE_STATISTICS",
                "UNSLOTH_BLOCK_COMPILE",
            )
            if key in os.environ
        }
        environment.update(
            TRAINING_EXECUTION_DIR=str(self.directory),
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            PYTHONUNBUFFERED="1",
            PYTHONPATH=os.pathsep.join(
                filter(
                    None, [str(Path(__file__).resolve().parents[1]), environment.get("PYTHONPATH")]
                )
            ),
        )
        self.journal.save_fact("deadline", time.monotonic() + timeout - min(20, timeout * 0.1))
        with (self.directory / "stdout.log").open("wb") as output:
            process = subprocess.Popen(
                [sys.executable, str(entrypoint)],
                cwd=program,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

            def drain():
                retained = 0
                for chunk in iter(lambda: process.stdout.read1(65536), b""):
                    if retained < 8 * 1024 * 1024:
                        output.write(chunk[: 8 * 1024 * 1024 - retained])
                        output.flush()
                        retained += len(chunk)

            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            self.journal.save_fact(
                "process",
                {"state": "running", "identity": self.contract["identity"], "pid": process.pid},
            )
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                reader.join(timeout=5)
                raise RuntimeError("Execution exceeded its runtime allowance") from None
            # A program cannot leave detached children consuming its compute lease.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            reader.join(timeout=5)
        state = self.journal.fact("result")
        if state and state["state"] == "failed":
            return {**state, "process_exit_code": code}
        if code != 0 or not state:
            raise RuntimeError(
                f"Training process exited with code {code} without a complete result"
                if not state
                else f"Training process exited with code {code}"
            )
        if state["state"] == "succeeded":
            verify(self.directory / "output", state["artifact"])
        return state

    def receive(self, commands):
        if not isinstance(commands, list) or len(commands) > 100:
            raise ValueError("Supply at most 100 commands")
        for command in commands:
            if command.get("generation") != self.contract["generation"]:
                raise ValueError("Stale execution generation")
            training_control.command(
                command.get("operation"), command.get("arguments"), self.contract["limits"]
            )
        self.journal.receive(commands)
        return {"accepted": [command["id"] for command in commands]}


def server(bridge, address=("127.0.0.1", 8080)):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, code, value):
            payload = json.dumps(value, allow_nan=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            parsed = urlparse(self.path)
            try:
                if parsed.path == "/events":
                    query = parse_qs(parsed.query)
                    events = bridge.journal.events(int(query.get("after", [0])[0]))
                    self.respond(
                        200, {"generation": bridge.contract["generation"], "events": events}
                    )
                elif parsed.path == "/status":
                    self.respond(
                        200,
                        {
                            "identity": bridge.contract["identity"],
                            "process": bridge.journal.fact("process"),
                            "effective": bridge.journal.fact("effective"),
                        },
                    )
                elif parsed.path == "/monitoring":
                    path = bridge.directory / "workspace" / "monitoring.json"
                    self.respond(200, json.loads(path.read_text()) if path.exists() else {})
                else:
                    self.respond(404, {"error": "Unknown endpoint"})
            except (ValueError, TypeError):
                self.respond(400, {"error": "Invalid request"})

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 256 * 1024:
                    raise ValueError("Invalid request size")
                value = json.loads(self.rfile.read(length))
                if self.path == "/start":
                    self.respond(200, bridge.start(value["identity"]))
                elif self.path == "/commands":
                    self.respond(200, bridge.receive(value["commands"]))
                else:
                    self.respond(404, {"error": "Unknown endpoint"})
            except (ValueError, KeyError, TypeError, AttributeError):
                self.respond(400, {"error": "Invalid request"})

    return ThreadingHTTPServer(address, Handler)


def serve(bridge, httpd):
    httpd.timeout = 0.25
    while not bridge.finished.is_set():
        httpd.handle_request()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", default=8080, type=int)
    args = parser.parse_args()
    bridge = Bridge(args.directory)
    # Modal commits mounted volumes on exit; export all terminal evidence before releasing the lease.
    with server(bridge, (args.host, args.port)) as httpd:
        serve(bridge, httpd)


if __name__ == "__main__":
    main()
