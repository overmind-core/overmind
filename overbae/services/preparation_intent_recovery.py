import json
import re
from copy import deepcopy

import modal
from django.db import transaction
from django.utils import timezone

from overbae.migration_support import preparation_receipts
from overbae.services import provider_calls


def binding(row):
    retained = preparation_receipts.recovery_record(row)
    if retained:
        return deepcopy(retained["request"]["receipt"]["binding"])
    submission = preparation_receipts.retained_submission(row)
    return {
        "preparation": str(row.pk),
        "project": str(row.cell.dataset.project_id),
        "signature": row.signature,
        "record_fingerprint": preparation_receipts.receipt_fingerprint(
            preparation_receipts.historical_record(row)
        ),
        "intent_fingerprint": preparation_receipts.receipt_fingerprint(submission),
        "config_fingerprint": preparation_receipts.receipt_fingerprint(row.config),
        "runtime": row.config.get("runtime", {}),
        "cell": str(row.cell_id),
        "validation_cell": str(row.validation_cell_id) if row.validation_cell_id else None,
    }


def describe(row):
    submission = preparation_receipts.retained_submission(row)
    return {
        "preparation": str(row.pk),
        "state": row.state,
        "provider_id": row.remote_id or None,
        "binding": binding(row),
        "exit_confirmed": bool(submission.get("exit_confirmed_at")),
        "pending": preparation_receipts.pending(row),
    }


def locked(apps, alias, identifier, operator):
    row = (
        apps.get_model("overbae", "TrainingPreparation")
        .objects.using(alias)
        .select_for_update(of=("self",))
        .select_related("cell__dataset")
        .get(pk=identifier)
    )
    if not (
        apps.get_model("overbae", "ProjectMembership")
        .objects.using(alias)
        .filter(
            project_id=row.cell.dataset.project_id,
            project__is_active=True,
            user_id=operator,
            user__is_active=True,
        )
        .exists()
    ):
        raise ValueError("Preparation recovery requires active project membership")
    prior = preparation_receipts.recovery_record(row)
    if prior and getattr(row, "submission", {}) not in ({}, prior["submission"]):
        raise ValueError("The preparation receipt changed after operator recovery")
    return row


def retain(row, alias, request, submission, *, first_record=None):
    # The caller validated this snapshot before its own state transition.
    prior = row.report.get(preparation_receipts.RECOVERY_KEY)
    receipt = {
        "version": 1,
        "request": deepcopy(request),
        "request_fingerprint": preparation_receipts.receipt_fingerprint(request),
        "before": deepcopy(prior["before"] if prior else first_record),
        "at": prior["at"] if prior else timezone.now().isoformat(),
        "verification": "operator_attestation",
        "submission": deepcopy(submission),
        "record_fingerprint": preparation_receipts.receipt_fingerprint(
            preparation_receipts.historical_record(row)
        ),
    }
    row.report = {**row.report, preparation_receipts.RECOVERY_KEY: receipt}
    changes = {name: getattr(row, name) for name in ("state", "remote_id", "report", "error")}
    if any(field.name == "submission" for field in row._meta.fields):
        row.submission = submission
        changes["submission"] = submission
    # Keep the historical timestamp used to identify the original uncertain intent.
    type(row).objects.using(alias).filter(pk=row.pk).update(**changes)


def settle_wrapper(row):
    if row.state in {"queued", "starting", "running"}:
        row.state = "failed"
        row.error = "Historical preparation settled without an accepted result; retry explicitly."
        row.report = {**row.report, "ready": False, "retryable": True, "error": row.error}


def reconcile(apps, alias, identifier, *, operator, receipt):
    if not isinstance(receipt, dict) or set(receipt) != {
        "binding",
        "outcome",
        "provider_id",
        "source",
        "evidence",
    }:
        raise ValueError("Supply one complete preparation creation or rejection receipt")
    if len(json.dumps(receipt).encode()) > 32768:
        raise ValueError("Creation and rejection receipts are limited to 32 KiB")
    if (
        not isinstance(receipt["source"], str)
        or not receipt["source"].strip()
        or not isinstance(receipt["evidence"], dict)
        or not receipt["evidence"]
    ):
        raise ValueError("The receipt requires a source and positive supporting evidence")
    outcome, provider_id = receipt["outcome"], receipt["provider_id"]
    if outcome not in {"accepted", "rejected_before_dispatch"}:
        raise ValueError("Only creation or positive pre-dispatch rejection can resolve an intent")
    if outcome == "accepted" and (
        not isinstance(provider_id, str)
        or not re.fullmatch(r"fc-[A-Za-z0-9_-]{1,252}", provider_id)
    ):
        raise ValueError("Supply the exact original Modal function call ID")
    if outcome == "rejected_before_dispatch" and provider_id is not None:
        raise ValueError("A pre-dispatch rejection cannot name an accepted provider call")
    request = {"operator": str(operator), "receipt": deepcopy(receipt)}
    with transaction.atomic(using=alias):
        row = locked(apps, alias, identifier, operator)
        prior = preparation_receipts.recovery_record(row)
        if prior:
            if prior["request"] != request:
                raise ValueError("This intent already has a different immutable operator receipt")
            submission = deepcopy(prior["submission"])
        else:
            if receipt["binding"] != binding(row):
                raise ValueError("The receipt does not bind this exact retained preparation intent")
            submission = preparation_receipts.retained_submission(row)
            if not submission.get("intent_at") or submission.get("exit_confirmed_at"):
                raise ValueError("Select an unresolved retained preparation intent")
            if row.remote_id and row.remote_id != provider_id:
                raise ValueError("The receipt cannot replace an acknowledged provider identity")
            before = preparation_receipts.historical_record(row)
            submission["intent_resolution"] = {
                **request,
                "fingerprint": preparation_receipts.receipt_fingerprint(request),
                "at": timezone.now().isoformat(),
                "verification": "operator_attestation",
            }
            if outcome == "rejected_before_dispatch":
                if row.remote_id or submission.get("acknowledged_at"):
                    raise ValueError(
                        "An acknowledged provider call was not rejected before dispatch"
                    )
                submission.update(
                    submission_rejected=True,
                    exit_confirmed_at=timezone.now().isoformat(),
                    terminal_state="not_submitted",
                    exit_timestamp_basis="operator_verified_pre_dispatch_rejection",
                )
                settle_wrapper(row)
            else:
                row.remote_id = provider_id
            retain(row, alias, request, submission, first_record=before)
        if submission.get("exit_confirmed_at"):
            return describe(row)
    # A missing/unreachable graph remains unknown, even after the configured timeout.
    try:
        confirmed = provider_calls.finished(modal.FunctionCall.from_id(provider_id))
    except Exception:
        confirmed = False
    with transaction.atomic(using=alias):
        row = locked(apps, alias, identifier, operator)
        prior = preparation_receipts.recovery_record(row)
        if not prior or prior["request"] != request:
            raise ValueError("The retained recovery receipt changed while polling its provider")
        submission = deepcopy(prior["submission"])
        if confirmed and not submission.get("exit_confirmed_at"):
            submission.update(
                exit_confirmed_at=timezone.now().isoformat(),
                terminal_state="provider_graph_terminal",
                exit_timestamp_basis="operator_provider_graph_observation",
            )
            settle_wrapper(row)
            retain(row, alias, request, submission)
        return describe(row)
