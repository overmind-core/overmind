import hashlib
import json
from copy import deepcopy
from uuid import NAMESPACE_URL, uuid5

RECOVERY_KEY = "operator_intent_recovery"


def receipt_fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def historical_record(row):
    return {
        "id": str(row.pk),
        "cell": str(row.cell_id),
        "validation_cell": str(row.validation_cell_id) if row.validation_cell_id else None,
        "signature": row.signature,
        "config": deepcopy(row.config),
        "state": row.state,
        "remote_id": row.remote_id,
        "error": row.error,
        "report": {key: value for key, value in row.report.items() if key != RECOVERY_KEY},
        "touched_at": row.touched_at.isoformat(),
    }


def recovery_record(row):
    saved = (row.report or {}).get(RECOVERY_KEY)
    if saved is None:
        return None
    if (
        not isinstance(saved, dict)
        or saved.get("version") != 1
        or not isinstance(saved.get("submission"), dict)
        or not isinstance(saved.get("request"), dict)
        or not isinstance(saved["request"].get("receipt"), dict)
        or not isinstance(saved["request"]["receipt"].get("binding"), dict)
        or saved.get("request_fingerprint") != receipt_fingerprint(saved.get("request"))
        or saved.get("record_fingerprint") != receipt_fingerprint(historical_record(row))
        or saved.get("request", {}).get("receipt", {}).get("binding", {}).get("preparation")
        != str(row.pk)
    ):
        raise ValueError("Historical preparation recovery no longer matches its retained record")
    return deepcopy(saved)


def retained_submission(row):
    if getattr(row, "submission", {}):
        return deepcopy(row.submission)
    if recovered := recovery_record(row):
        return recovered["submission"]
    if row.state == "queued" and not row.remote_id:
        return {}
    report = row.report or {}
    returned = row.state in {"ready", "incompatible"} or (
        row.state == "failed"
        and bool(row.remote_id)
        and report.get("ready") is False
        and report.get("error_code") in {"worker_out_of_date", "process_failed", "invalid_report"}
        and report.get("retryable") is True
        and bool(report.get("error"))
    )
    runtime = row.config.get("runtime", {})
    receipt = {
        "historical": True,
        "attempt": str(uuid5(NAMESPACE_URL, f"preparation:{row.pk}:historical")),
        "preparation": str(row.pk),
        "signature": row.signature,
        "app": runtime.get("app"),
        "environment": runtime.get("environment"),
        "legacy": {
            "state": row.state,
            "remote_id": row.remote_id,
            "error": row.error,
            "report": deepcopy(row.report),
        },
    }
    if returned:
        receipt.update(
            exit_confirmed_at=row.touched_at.isoformat(),
            exit_timestamp_basis="historical_collector_update",
            terminal_state=row.state,
        )
    else:
        receipt.update(
            intent_at=row.touched_at.isoformat(),
            intent_timestamp_basis="last_record_update_not_submission_time",
        )
    return receipt


def pending(row):
    receipt = retained_submission(row)
    return row.state in {"queued", "starting", "running"} or (
        bool(receipt.get("intent_at")) and not receipt.get("exit_confirmed_at")
    )


def backfill(apps, schema_editor):
    table = apps.get_model("overbae", "TrainingPreparation").objects.using(
        schema_editor.connection.alias
    )
    for row in table.order_by("pk").iterator(chunk_size=500):
        if not row.submission:
            table.filter(pk=row.pk).update(submission=retained_submission(row))


def irreversible(apps, schema_editor):
    raise RuntimeError(
        "Preparation provider receipts require a forward repair; reversal erases settlement evidence"
    )
