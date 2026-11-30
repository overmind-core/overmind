import io
import json
import math

import modal
from django.db import transaction
from django.utils import timezone

from modal_shared.stacks import train_function_name
from overbae.core.errors import InputValidationError
from overbae.models import Cell, ProjectMembership, TrainingCampaign, TrainingCampaignDecision
from overbae.services import provider_pricing, training_campaigns
from overbae.services.context_graph import canonical, fingerprint
from overbae.services.datasets import rows

RUNNER = """import os, pathlib, signal, subprocess, sys, threading
root = pathlib.Path('/output')
process = subprocess.Popen([sys.executable, '/evidence/program.py'], cwd=root,
    env={'PATH': os.environ.get('PATH', ''), 'HOME': '/tmp', 'PYTHONUNBUFFERED': '1'},
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
def drain():
    retained = 0
    with (root / 'stdout.txt').open('wb') as stream:
        for chunk in iter(lambda: process.stdout.read(4096), b''):
            if retained < 8000:
                stream.write(chunk[:8000-retained]); retained += len(chunk)
reader = threading.Thread(target=drain, daemon=True); reader.start()
code = process.wait()
try: os.killpg(process.pid, signal.SIGKILL)
except ProcessLookupError: pass
reader.join(timeout=5)
raise SystemExit(code)
"""


def reserve(campaign, request):
    from overbae.services.training_campaigns import allowance  # Campaign owns shared admission.

    available = allowance(campaign)
    card = provider_pricing.current_rates()
    rates = [
        card["rates"].get(key) for key in ("cpu_hour_cost_sandbox", "mem_gib_hour_cost_sandbox")
    ]
    if any(
        type(rate) not in {float, int} or not math.isfinite(rate) or rate <= 0 for rate in rates
    ):
        raise InputValidationError("Diagnostic CPU and memory pricing is unavailable")
    cost = request.max_seconds * (2 * rates[0] + 4 * rates[1]) / 3600
    reservation = cost / 0.8
    if (
        available["available_usd"] is not None
        and reservation > available["available_usd"]
        or request.max_seconds > available["remaining_trial_seconds"]
    ):
        raise InputValidationError("Diagnostic allowance does not cover its complete compute lease")
    compile(request.source, "diagnostic.py", "exec")
    return {
        "request": request.model_dump(mode="json"),
        "program_identity": fingerprint(request.source),
        "reservation_usd": reservation,
        "rate_card": card,
        "scope": "isolated CPU diagnostic; authored observations are not independent model qualification",
    }


def stage(episode):
    campaign = episode.campaign
    saved = episode.result["diagnostic"]
    data, identities = {}, {}
    for role, binding in campaign.specification["inputs"].items():
        if role not in {"train", "development"}:
            raise InputValidationError("Diagnostics may only inspect train and development")
        cell = Cell.objects.get(pk=binding["cell"], dataset__project=campaign.project)
        if cell.fingerprint != binding["fingerprint"]:
            raise InputValidationError("Frozen diagnostic input changed")
        stream = io.BytesIO()
        for row in rows.iter_rows(cell):
            stream.write(
                (
                    canonical(
                        {
                            "index": row.index,
                            "input": row.input,
                            "expected_output": row.expected_output,
                            "extra": row.extra,
                        }
                    )
                    + "\n"
                ).encode()
            )
            if stream.tell() > 32 * 1024 * 1024:
                raise InputValidationError(
                    "Diagnostic input exceeds its 32 MiB CPU inspection limit"
                )
        data[role] = stream.getvalue()
        identities[role] = {
            **binding,
            "bytes": len(data[role]),
            "export_identity": fingerprint(data[role].decode()),
        }
    release = campaign.runtime
    image = (
        modal.Function.from_name(
            release["app"], train_function_name("default"), environment_name=release["environment"]
        )
        .info()
        .image_info.image_id
    )
    if not image:
        raise InputValidationError("The pinned diagnostic image is unavailable")
    name = f"training-diagnostic-{episode.pk}"
    evidence_volume = modal.Volume.from_name(
        name + "-inputs", create_if_missing=True, environment_name=release["environment"]
    )
    with evidence_volume.batch_upload() as upload:
        upload.put_file(io.BytesIO(saved["request"]["source"].encode()), "/evidence/program.py")
        upload.put_file(io.BytesIO(RUNNER.encode()), "/evidence/runner.py")
        for role, content in data.items():
            upload.put_file(io.BytesIO(content), f"/evidence/{role}.jsonl")
    volume = modal.Volume.from_name(
        name, create_if_missing=True, environment_name=release["environment"]
    )
    with volume.batch_upload() as upload:
        upload.put_file(io.BytesIO(b""), "/output/.keep")
    return {
        "name": name,
        "volume": name,
        "evidence_volume": name + "-inputs",
        "app": release["app"],
        "environment": release["environment"],
        "image": image,
        "inputs": identities,
    }


@transaction.atomic
def claim(episode, staged):
    campaign = TrainingCampaign.objects.select_for_update().get(pk=episode.campaign_id)
    current = (
        TrainingCampaignDecision.objects.select_for_update()
        .select_related("campaign")
        .get(pk=episode.pk)
    )
    saved = current.result["diagnostic"]
    if (
        saved.get("submission")
        or current.state != "executing"
        or current.campaign.state != "running"
    ):
        return None
    training_campaigns.validate_continuation(campaign)
    saved["submission"] = {**staged, "intent_at": timezone.now().isoformat()}
    current.save(update_fields=["result"])
    return current


def store(episode, **changes):
    with transaction.atomic():
        current = TrainingCampaignDecision.objects.select_for_update().get(pk=episode.pk)
        if current.state != "executing":
            return current
        saved = current.result["diagnostic"]
        if "submission" in changes:
            changes["submission"] = {**changes["submission"], **saved.get("submission", {})}
        saved.update(changes)
        current.save(update_fields=["result"])
    return current


def read(volume, path, maximum):
    chunks, length = [], 0
    for chunk in volume.read_file(path):
        length += len(chunk)
        if length > maximum:
            raise ValueError("Diagnostic output exceeds its retained limit")
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def advance(episode):
    episode.refresh_from_db()
    if episode.state != "executing":
        return episode
    saved = episode.result["diagnostic"]
    submission = saved.get("submission")
    if not submission:
        episode.campaign.refresh_from_db()
        if episode.campaign.state != "running":
            return complete(episode, "cancelled", {}, unsubmitted=True)
        try:
            training_campaigns.validate_continuation(episode.campaign)
        except InputValidationError as exc:
            return complete(episode, "cancelled", {"error": str(exc)}, unsubmitted=True)
        claimed = False
        try:
            staged = stage(episode)
            current = claim(episode, staged)
            if current is None:
                return episode
            claimed = True
            submission = current.result["diagnostic"]["submission"]
            volume = modal.Volume.from_name(
                submission["volume"], environment_name=submission["environment"]
            )
            evidence_volume = modal.Volume.from_name(
                submission["evidence_volume"], environment_name=submission["environment"]
            )
            sandbox = modal.Sandbox.create(
                "python",
                "/evidence/runner.py",
                name=submission["name"],
                app=modal.App.lookup(submission["app"], environment_name=submission["environment"]),
                image=modal.Image.from_id(submission["image"]),
                cpu=(2, 2),
                memory=(4096, 4096),
                timeout=saved["request"]["max_seconds"],
                block_network=True,
                secrets=[],
                include_oidc_identity_token=False,
                volumes={
                    "/evidence": evidence_volume.with_mount_options(
                        read_only=True, sub_path="evidence"
                    ),
                    "/output": volume.with_mount_options(sub_path="output"),
                },
            )
            episode = store(episode, submission={**submission, "provider_id": sandbox.object_id})
        except Exception as exc:
            episode.refresh_from_db()
            if isinstance(exc, InputValidationError) and not episode.result["diagnostic"].get(
                "submission"
            ):
                return complete(episode, "cancelled", {"error": str(exc)}, unsubmitted=True)
            if not episode.result["diagnostic"].get("submission"):
                return complete(episode, "failed", {"error": str(exc)[:2000]}, unsubmitted=True)
            if claimed and isinstance(exc, modal.exception.InvalidError):
                return complete(episode, "failed", {"error": str(exc)[:2000]})
            if not claimed:
                return episode
            return store(episode, transport_error=str(exc)[:1000])
    episode.refresh_from_db()
    saved = episode.result["diagnostic"]
    submission = saved["submission"]
    if submission.get("provider_id"):
        sandbox = modal.Sandbox.from_id(submission["provider_id"])
    else:
        try:
            sandbox = modal.Sandbox.from_name(
                submission["app"], submission["name"], environment_name=submission["environment"]
            )
        except modal.exception.NotFoundError:
            recovery = saved.get("recovery", {})
            return store(
                episode,
                recovery={
                    **recovery,
                    "state": "provider_intent_unresolved",
                    "first_observed_at": recovery.get("first_observed_at")
                    or timezone.now().isoformat(),
                    "reason": "The provider creation acknowledgement is missing and name lookup found no live sandbox",
                },
            )
        submission = {**submission, "provider_id": sandbox.object_id}
        episode = store(
            episode,
            submission=submission,
            recovery={
                **saved.get("recovery", {}),
                "state": "identity_recovered",
                "recovered_at": timezone.now().isoformat(),
            },
        )
    episode.campaign.refresh_from_db()
    if episode.campaign.state != "running" and sandbox.poll() is None:
        sandbox.terminate(wait=True)
    code = sandbox.poll()
    if code is None:
        return episode
    submission = {**submission, "exit_code": code, "exit_confirmed_at": timezone.now().isoformat()}
    episode = store(episode, submission=submission)
    volume = modal.Volume.from_name(
        submission["volume"], environment_name=submission["environment"]
    )
    result = {"exit_code": code}
    try:
        result["log"] = read(volume, "output/stdout.txt", 8000)
        if code:
            return complete(episode, "failed", result)
        result["observations"] = json.loads(read(volume, "output/result.json", 64000))
        if not isinstance(result["observations"], dict):
            raise ValueError("Diagnostic result must be a JSON object")
    except (FileNotFoundError, ValueError, modal.exception.NotFoundError) as exc:
        return complete(episode, "failed", {**result, "error": str(exc)[:2000]})
    return complete(episode, "completed", result)


def complete(episode, state, result, *, unsubmitted=False):
    with transaction.atomic():
        TrainingCampaign.objects.select_for_update().get(pk=episode.campaign_id)
        episode = TrainingCampaignDecision.objects.select_for_update().get(pk=episode.pk)
        if (
            episode.state != "executing"
            or unsubmitted
            and episode.result["diagnostic"].get("submission")
        ):
            return episode
        episode.result["diagnostic"]["outcome"] = {"state": state, **result}
        episode.state = "completed"
        episode.completed_at = timezone.now()
        episode.save(update_fields=["result", "state", "completed_at"])
    from overbae.services import research_wakes  # Campaign reconciliation advances diagnostics.

    research_wakes.campaign(episode.campaign_id)
    return episode


@transaction.atomic
def resolve_intent(episode, *, provider_id, receipt, operator):
    current = (
        TrainingCampaignDecision.objects.select_for_update()
        .select_related("campaign")
        .get(pk=episode.pk)
    )
    if not ProjectMembership.objects.filter(
        project_id=current.campaign.project_id, user_id=operator.pk, user__is_active=True
    ).exists():
        raise InputValidationError("Intent resolution requires active project membership")
    saved = current.result.get("diagnostic", {})
    submission = saved.get("submission", {})
    if not submission.get("intent_at") or not isinstance(receipt, dict):
        raise InputValidationError("Resolve a retained diagnostic submission intent")
    expected = {
        "provider_id": provider_id,
        **{name: submission[name] for name in ("name", "app", "environment")},
    }
    if any(receipt.get(name) != value for name, value in expected.items()) or not receipt.get(
        "source"
    ):
        raise InputValidationError(
            "The creation receipt must identify this exact provider intent and its source"
        )
    if len(canonical(receipt).encode()) > 32768:
        raise InputValidationError("Creation receipts are limited to 32 KiB")
    identity = fingerprint({"receipt": receipt, "operator": str(operator.pk)})
    prior = saved.get("intent_resolution")
    if prior:
        if prior["fingerprint"] != identity:
            raise InputValidationError("This intent already has a different retained resolution")
        return current
    if submission.get("provider_id") not in {None, provider_id}:
        raise InputValidationError("A resolution cannot replace an acknowledged provider identity")
    saved["submission"] = {**submission, "provider_id": provider_id}
    saved["intent_resolution"] = {
        "receipt": receipt,
        "operator": str(operator.pk),
        "fingerprint": identity,
        "at": timezone.now().isoformat(),
        "verification": "operator_attestation",
    }
    saved["recovery"] = {
        **saved.get("recovery", {}),
        "state": "identity_attached_pending_provider_confirmation",
    }
    current.save(update_fields=["result"])
    from overbae.services import (
        research_wakes,  # Provider polling owns settlement after identity recovery.
    )

    research_wakes.campaign(current.campaign_id)
    return current
