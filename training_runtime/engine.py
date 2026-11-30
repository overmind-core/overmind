import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from modal_shared.chat_checkpoint import read_checkpoint, seal_checkpoint
from modal_shared.decision_artifact import read_artifact, seal_artifact
from modal_shared.decisions import DECISION_OBJECTIVES
from modal_shared.serving.artifacts import read_base_manifest
from training_runtime import Session
from training_runtime.artifacts import seal
from training_runtime.procedures import resolve_procedure
from training_runtime.recovery import restore


def qualifying(environment):
    """What the two qualifying steps change in the engine's environment. Monitoring is off;
    its initial check still agrees with the baseline, or the decision engine refuses the pair."""
    baseline = environment.get("DECISION_PRE_TRAINING_BASELINE", "1") == "1"
    return {
        "MAX_STEPS": "2",
        "TRAINING_MONITORING": json.dumps({"mode": "off", "initial": baseline}),
    }


def train(*, procedure=None):
    session = Session()
    inputs = Path(session.contract["inputs"])
    workspace = session.directory / "workspace"
    workspace.mkdir(exist_ok=True)
    for name in ("data.jsonl", "val.jsonl", "preparation.json"):
        if (inputs / name).exists():
            shutil.copy2(inputs / name, workspace / name)
    shutil.copytree(inputs / "tokenizer", workspace / "tokenizer", dirs_exist_ok=True)
    output = session.directory / "output"
    output.mkdir(exist_ok=True)
    environment = dict(session.contract["engine_environment"])
    environment.update(
        BASE_MODEL_PATH=session.contract["base_model"],
        BT_RUN_DIR=str(workspace),
        BT_CHECKPOINT_DIR=str(output),
        LEARNING_RATE=str(session.configuration["learning_rate"]),
        TRAINING_ATTEMPT=str(session.contract["generation"]),
    )
    if initialization := session.contract.get("initialization"):
        decision = environment["TRAINING_OBJECTIVE"] in DECISION_OBJECTIVES
        artifact = (
            read_artifact("/initialization")
            if decision
            else read_checkpoint(Path("/initialization"))
        )
        if artifact["identity"] != initialization["identity"]:
            raise ValueError("Branch initialization artifact changed")
        identity = (
            artifact["training"]["base_identity"]
            if decision
            else json.loads(Path("/initialization/training.json").read_text())["base_identity"]
        )
        if identity != read_base_manifest(Path(session.contract["base_model"]))["identity"]:
            raise ValueError("Branch initialization uses different immutable base weights")
        if not decision and initialization.get("mode") == "parent_encoder":
            raise ValueError("Chat branches transfer the complete adapter, not a decision encoder")
        environment["TRAINING_INITIAL_WEIGHTS"] = "/initialization"
        environment["TRAINING_INITIALIZATION"] = json.dumps(initialization)
    if session.contract.get("phase") == "qualification":
        environment.update(qualifying(environment))
    recovery = restore(session)
    if recovery:
        environment["TRAINING_RESUME_FROM"] = recovery
        environment["LEARNING_RATE"] = session.contract["engine_environment"]["LEARNING_RATE"]
    environment = {**os.environ, **environment}
    command = [sys.executable, "/root/sft_assets/train.py"]
    if procedure is not None:
        path, name = resolve_procedure(session.directory / "program", procedure)
        command = [sys.executable, "-m", "training_runtime.procedures", str(path), name]
    environment["PYTHONPATH"] = os.pathsep.join(
        filter(None, ["/root/sft_assets", environment.get("PYTHONPATH")])
    )
    with session.phase("training_program"):
        subprocess.run(command, cwd=workspace, env=environment, check=True)
    # A second Session observes the callback's persisted effective configuration and stop state.
    session = Session()
    session.stopped = session.journal.fact("stopped") is True
    if not session.stopped:
        if environment["TRAINING_OBJECTIVE"] in DECISION_OBJECTIVES:
            report = json.loads((workspace / "decision-reload-verification.json").read_text())
            seal_artifact(output, report)
        else:
            seal_checkpoint(output)
    session.finish(artifact=seal(output) if not session.stopped else None)


def receipt(directory):
    path = Path(directory) / "runtime-receipt.json"
    return json.loads(path.read_text()) if path.exists() else None
