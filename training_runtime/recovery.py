import shutil
from pathlib import Path

from modal_shared.training_monitoring import fingerprint
from training_runtime.artifacts import verify


def restore(session):
    receipt = session.contract.get("recovery")
    if not receipt:
        return None
    if (
        receipt["program"] != session.contract["identity"]
        or receipt["data"] != session.contract["data_identity"]
        or fingerprint(receipt["configuration"]) != fingerprint(session.configuration)
    ):
        raise ValueError("Recovery belongs to different program, data or effective configuration")
    source = Path(session.contract["recovery_input"])
    verify(source, receipt["manifest"])
    required = {"optimizer.pt", "scheduler.pt", "trainer_state.json"}
    files = receipt["manifest"]["files"]
    if not required.issubset(files) or not any(name.startswith("rng_state") for name in files):
        raise ValueError("Recovery is missing optimizer, scheduler, RNG or trainer cursor")
    target = session.directory / "workspace" / "recovery" / f"checkpoint-{receipt['step']}"
    target.mkdir(parents=True, exist_ok=True)
    for name in files:
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / name, destination)
    verify(target, receipt["manifest"])
    return str(target)
