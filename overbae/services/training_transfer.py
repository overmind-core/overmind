import json
import math
from pathlib import Path

import modal
from modal.exception import ConnectionError as ModalConnectionError
from modal.exception import InternalError, NotFoundError, ServiceError

from modal_shared.training_data import write_selection
from overbae.core.redis_locks import hold_one_slot
from overbae.services import training_monitoring, training_release, training_submission

# Modal's published v1 guidance: a handful of concurrent small commits.
VOLUME_WRITERS = 5

STAGES = {
    "building_selections": "Building row selections",
    "uploading_selections": "Uploading row selections",
    "waiting_for_materialization": "Row selections uploaded; awaiting provider progress",
    "verifying_prepared_data": "Verifying prepared data",
    "indexing_prepared_rows": "Indexing prepared rows",
    "selecting_prepared_rows": "Selecting prepared rows",
    "committing_training_data": "Saving training files",
    "training_data_ready": "Training files ready",
}


def select_rows(sources, directory, *, progress):
    """Write the keys of each source's rows into ``directory``; what the worker checks them
    against."""
    total = sum(Path(source).stat().st_size for source in sources.values())
    selections, consumed = {}, 0

    def building(values):
        progress(consumed + values["completed"], total)

    for name, source in sources.items():
        selections[name] = write_selection(source, _keys(directory, name), progress=building)
        consumed += Path(source).stat().st_size
    return selections


def _keys(directory, name) -> Path:
    return Path(directory) / f"{name}.keys"


def stage_data(job, directory, selections, run_id, preparation, volume, upload_fn):
    total_bytes = sum(spec["rows"] * 32 for spec in selections.values())
    details = {
        "run_id": run_id,
        "files_total": len(selections),
        "files_completed": 0,
        "acknowledged_bytes": 0,
    }

    def report(values):
        training_submission.record_pre_dispatch_stage(
            job, "transferring", STAGES[values["stage"]], diagnostics={**details, **values}
        )

    def uploading(completed):
        report(
            {
                "stage": "uploading_selections",
                "completed": completed,
                "total": total_bytes,
                "unit": "bytes",
                "measurement": "provider_acknowledged_files",
            }
        )

    # One commit for every selection file, and at most five launches at once.
    # A commit per file across a sweep stacks volume layers until Modal refuses.
    with hold_one_slot("sft-volume", VOLUME_WRITERS, timeout=3600):
        with volume.batch_upload() as batch:
            uploading(0)
            for name in selections:
                # put_file only queues bytes; successful context exit acknowledges the file.
                batch.put_file(_keys(directory, name), f"/runs/{run_id}/selected-{name}.keys")
        details.update(files_completed=len(selections), acknowledged_bytes=total_bytes)
        uploading(total_bytes)
        report({"stage": "waiting_for_materialization"})
        result = upload_fn.remote(
            run_id=run_id,
            preparation_id=str(preparation.id),
            artifact_sha256=preparation.report["artifact_sha256"],
            selections=selections,
            monitoring=(job.hyperparameters or {}).get("monitoring"),
        )
    if isinstance(result, dict) and result.get("monitoring_plan"):
        training_monitoring.save_plan(job, result["monitoring_plan"])


def observe(job, *, volume=None):
    progress = job.progress or {}
    details = progress.get("diagnostics") or {}
    if (
        job.status != "preparing"
        or progress.get("stage") != "transferring"
        or not details.get("run_id")
    ):
        return
    try:
        if volume is None:
            volume = modal.Volume.from_name(
                "overmind-sft", environment_name=training_release.for_job(job)["environment"]
            )
        content = bytearray()
        for chunk in volume.read_file(f"/runs/{details['run_id']}/transfer-progress.json"):
            content.extend(chunk)
            if len(content) > 16384:
                return
        raw = json.loads(content)
        if not isinstance(raw, dict) or raw.get("stage") not in STAGES or not raw.get("source_at"):
            return
        values = {
            key: raw[key]
            for key in ("source_at", "completed", "total")
            if type(raw.get(key)) in (int, float) and math.isfinite(raw[key]) and raw[key] >= 0
        }
        if "source_at" not in values:
            return
        values.update(
            stage=raw["stage"],
            unit=raw.get("unit") if raw.get("unit") in {"rows", "bytes"} else None,
        )
        retained = {
            key: details[key]
            for key in ("run_id", "files_total", "files_completed", "acknowledged_bytes")
            if key in details
        }
        training_submission.record_pre_dispatch_stage(
            job,
            "transferring",
            STAGES[raw["stage"]],
            diagnostics={**retained, **values},
            expected_stage="transferring",
        )
    except (
        OSError,
        ValueError,
        TypeError,
        ModalConnectionError,
        InternalError,
        ServiceError,
        NotFoundError,
    ):
        # Observation failure cannot fail or replay the training submission.
        return
