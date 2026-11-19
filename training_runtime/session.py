import json
import math
import os
import time
from contextlib import contextmanager
from pathlib import Path

from modal_shared import training_control
from modal_shared.training_monitoring import fingerprint
from training_runtime.journal import Journal


class Session:
    def __init__(self, directory=None):
        self.directory = Path(directory or os.environ["TRAINING_EXECUTION_DIR"])
        self.contract = json.loads((self.directory / "execution.json").read_text())
        training_control.limits(self.contract["limits"])
        self.journal = Journal(self.directory)
        self.started = time.monotonic()
        self.stopped = self.journal.fact("stopped") is True
        self.finishing = self.journal.fact("finishing") is True
        self.configuration = self.contract["configuration"]
        self.revision = self.contract.get("revision", 0)
        effective = self.journal.fact("effective")
        if effective:
            self.configuration, self.revision = effective["configuration"], effective["revision"]
        else:
            self.journal.save_fact(
                "effective", {"configuration": self.configuration, "revision": self.revision}
            )

    def start(self):
        self.journal.emit("state", {"state": "running"})

    @contextmanager
    def phase(self, name):
        started = time.monotonic()
        self.journal.emit("heartbeat", {"phase": name, "state": "started"})
        try:
            yield
        except BaseException:
            self.journal.emit(
                "heartbeat",
                {"phase": name, "state": "failed", "elapsed_seconds": time.monotonic() - started},
            )
            raise
        else:
            self.journal.emit(
                "heartbeat",
                {
                    "phase": name,
                    "state": "completed",
                    "elapsed_seconds": time.monotonic() - started,
                },
            )

    def metrics(self, step, **values):
        invalid = [
            key
            for key, value in values.items()
            if value is not None and (type(value) not in {float, int} or not math.isfinite(value))
        ]
        if invalid:
            self.stopped = True
            self.journal.halt("stopped", "nonfinite_metrics", metrics=invalid, step=step)
            return False
        self.journal.emit("metrics", values, step=step)
        return True

    def validation(self, step, *, sample_fingerprint, metrics, coverage):
        if not isinstance(sample_fingerprint, str) or len(sample_fingerprint) != 64:
            raise ValueError("Validation requires its exact sample identity")
        self.journal.emit(
            "validation",
            {
                "sample_fingerprint": sample_fingerprint,
                "metrics": metrics,
                "coverage": coverage,
                "configuration_revision": self.revision,
            },
            step=step,
        )

    def remaining_seconds(self):
        deadline = self.journal.fact("deadline")
        if deadline is None:
            deadline = self.started + self.contract["limits"]["max_seconds"]
        return max(0, deadline - time.monotonic())

    def finish_for_budget(self, step):
        self.finishing = True
        self.journal.halt("finishing", "resource_budget", step=step)

    def boundary(self, step, *, apply_parameter, checkpoint, evaluate):
        self.stopped = self.stopped or self.journal.fact("stopped") is True
        self.finishing = self.finishing or self.journal.fact("finishing") is True
        if self.remaining_seconds() <= 0:
            if self.configuration.get("monitoring", {}).get("selection") in {
                "development_loss",
                "generation",
            }:
                self.finish_for_budget(step)
            else:
                self.journal.halt("stopped", "runtime_limit", step=step)
                self.stopped = True
        for command in self.journal.pending():
            self.stopped = self.stopped or self.journal.fact("stopped") is True
            self.finishing = self.finishing or self.journal.fact("finishing") is True
            try:
                if command["generation"] != self.contract["generation"]:
                    raise ValueError("Stale execution generation")
                operation = command["operation"]
                training_control.command(operation, command["arguments"], self.contract["limits"])
                if operation != "stop" and (
                    self.stopped or self.finishing or command["expected_revision"] != self.revision
                ):
                    raise ValueError("Stopped execution or stale configuration revision")
                if operation in {"set_learning_rate", "set_clip_norm"}:
                    apply_parameter(operation, command["arguments"]["value"])
                elif operation == "checkpoint":
                    self.journal.emit("checkpoint", checkpoint(command["id"]), step=step)
                elif operation == "evaluate":
                    evaluate()
                elif operation == "stop":
                    self.stopped = True
                elif operation == "finish":
                    if self.configuration.get("monitoring", {}).get("selection") not in {
                        "development_loss",
                        "generation",
                    }:
                        raise ValueError("Finishing requires development checkpoint selection")
                    self.finishing = True
                self.configuration = training_control.apply_configuration(
                    self.configuration, operation, command["arguments"]
                )
                self.revision += 1
                self.journal.acknowledge(
                    command,
                    {"state": "applied"},
                    step=step,
                    configuration=self.configuration,
                    revision=self.revision,
                )
            except (ValueError, RuntimeError) as exc:
                self.journal.acknowledge(
                    command,
                    {"state": "rejected", "reason": str(exc)[:1000]},
                    step=step,
                    configuration=self.configuration,
                    revision=self.revision,
                )
        self.stopped = self.stopped or self.journal.fact("stopped") is True
        self.finishing = self.finishing or self.journal.fact("finishing") is True
        return not (self.stopped or self.finishing)

    def require_optimizer_step(self, step):
        if step < 1 or not self.journal.has_optimizer_loss():
            raise RuntimeError("No finite completed optimizer step was observed")

    def finish(self, *, artifact=None, error=None):
        self.stopped = self.stopped or self.journal.fact("stopped") is True
        if error:
            state, payload = "failed", {"error": str(error)[:2000]}
        elif self.stopped:
            state, payload = "stopped", {}
        else:
            if not isinstance(artifact, dict) or not artifact.get("files"):
                raise ValueError("Successful training requires an artifact manifest")
            state, payload = "succeeded", {"artifact": artifact, "identity": fingerprint(artifact)}
        self.journal.save_fact("result", {"state": state, **payload})
