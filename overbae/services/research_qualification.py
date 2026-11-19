import hashlib
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal

import modal
import numpy as np
from django.db import transaction
from django.utils import timezone
from sklearn.metrics import average_precision_score, brier_score_loss, log_loss, roc_auc_score

from overbae.core.errors import InputValidationError
from overbae.models import Cell, ResearchAction, ResearchAssignment
from overbae.services import context_graph, provider_pricing, research, research_workspace
from overbae.services.datasets import rows
from overbae.services.research_contract import Artifact


@transaction.atomic
def request(assignment, *, artifact, cell, request_key, positive="1", negative="0"):
    assignment = ResearchAssignment.objects.select_for_update().get(pk=assignment.pk)
    if assignment.state not in {"completed", "unmet"} or not research.authorized(assignment):
        raise InputValidationError("Lock the research outcome before independent qualification")
    if research.allowance(assignment)["remaining_seconds"] < 240:
        raise InputValidationError(
            "The assignment deadline leaves insufficient time for qualification"
        )
    selected = assignment.artifacts.filter(pk=artifact, kind="model").first()
    source = Cell.objects.filter(pk=cell, dataset__project=assignment.project, state="ok").first()
    if (
        selected is None
        or source is None
        or str(cell) not in assignment.specification["sealed_cells"]
        or str(artifact) not in assignment.result.get("artifacts", [])
        or positive == negative
    ):
        raise InputValidationError("Select a retained model and a sealed cell from this assignment")
    if not 1 <= source.rows <= 100000:
        raise InputValidationError("Independent CPU qualification supports up to 100000 records")
    arguments = {
        "artifact": str(selected.pk),
        "artifact_sha256": selected.sha256,
        "cell": str(cell),
        "fingerprint": source.fingerprint,
        "positive": positive,
        "negative": negative,
        "seconds": 180,
    }
    identity = context_graph.fingerprint(arguments)
    owner = assignment.agents.get(parent__isnull=True)
    key = "qualification:" + request_key
    prior = owner.actions.filter(request_key=key).first()
    if prior:
        if prior.fingerprint != identity:
            raise InputValidationError("The qualification key has different inputs")
        return prior
    locked = assignment.result.get("qualification_artifact")
    if locked and locked != str(selected.pk):
        raise InputValidationError("Final qualification has already locked another model artifact")
    card = provider_pricing.current_rates()
    try:
        rates = card["rates"]
        reserve = Decimal(
            str(
                (2 * rates["cpu_hour_cost_sandbox"] + 4 * rates["mem_gib_hour_cost_sandbox"])
                * 180
                / 3600
                / 0.8
                + 0.02
            )
        )
    except (KeyError, TypeError) as exc:
        raise InputValidationError("Qualification pricing is unavailable") from exc
    assignment.result = {
        **assignment.result,
        "selection_locked": assignment.result.get("selection_locked") or timezone.now().isoformat(),
        "qualification_artifact": str(selected.pk),
    }
    assignment.save(update_fields=["result"])
    return ResearchAction.objects.create(
        agent=owner,
        request_key=key,
        tool="qualification",
        fingerprint=identity,
        arguments=arguments,
        reservation_usd=reserve,
        usage={"rate_card": card},
    )


def execute(action_id):
    with transaction.atomic():
        action = (
            ResearchAction.objects.select_for_update()
            .select_related("agent__assignment")
            .get(pk=action_id, tool="qualification")
        )
        if action.state in research.FINISHED_ACTIONS:
            return action
        if action.state == "running":
            raise InputValidationError(
                "Reconcile the retained qualification attempt; do not resubmit it"
            )
        action.state = "running"
        action.started_at = timezone.now()
        action.save(update_fields=["state", "started_at"])
    assignment = action.agent.assignment
    selected = assignment.artifacts.get(pk=action.arguments["artifact"])
    source = Cell.objects.select_related("dataset").get(pk=action.arguments["cell"])
    sandbox = None
    try:
        if (
            not research.authorized(assignment)
            or research.allowance(assignment)["remaining_seconds"] < 180
        ):
            raise InputValidationError("Qualification authority or time allowance expired")
        rows.verify(source)
        if source.fingerprint != action.arguments["fingerprint"]:
            raise InputValidationError("Sealed input identity changed")
        inputs = []
        targets = []
        identities = []
        for record in rows.iter_rows(source):
            inputs.append(record.input)
            label = str(record.expected_output)
            if label not in {action.arguments["positive"], action.arguments["negative"]}:
                raise InputValidationError(
                    "A recorded target is outside the declared binary label domain"
                )
            targets.append(int(label == action.arguments["positive"]))
            identities.append(record.index)
        if len(set(targets)) != 2:
            raise InputValidationError("Binary qualification needs both recorded classes")
        with selected.file.open("rb") as file:
            bundle = file.read(research_workspace.MAX_FILE + 1)
        if hashlib.sha256(bundle).hexdigest() != action.arguments["artifact_sha256"]:
            raise InputValidationError("Retained predictor identity changed")
        app = modal.App.lookup(
            research_workspace.APP,
            create_if_missing=True,
            environment_name=research_workspace.environment(),
        )
        sandbox = modal.Sandbox.create(
            "sleep",
            "180",
            app=app,
            name=f"research-qualification-{action.pk}",
            image=research_workspace.image(),
            cpu=(2, 2),
            memory=(4096, 4096),
            timeout=180,
            block_network=True,
            secrets=[],
            include_oidc_identity_token=False,
        )
        action.result = {
            "sandbox": sandbox.object_id,
            "model_sha256": selected.sha256,
            "cell_fingerprint": source.fingerprint,
        }
        action.save(update_fields=["result"])
        sandbox.filesystem.write_bytes(bundle, "/evaluation/bundle.zip")
        sandbox.filesystem.write_text(json.dumps(inputs), "/evaluation/inputs.json")
        process = sandbox.exec(
            "python", "-m", "agent_runtime.predict", "/evaluation", timeout=120, text=False
        )
        streams = {}

        def bounded(stream):
            data = bytearray()
            for chunk in stream:
                data.extend(chunk)
                if len(data) > 16 * 1024 * 1024:
                    sandbox.terminate()
                    raise InputValidationError("Predictor output exceeds the qualification limit")
            return data.decode(errors="replace")

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {
                pool.submit(bounded, stream): name
                for name, stream in (("output", process.stdout), ("error", process.stderr))
            }
            for future in as_completed(futures):
                streams[futures[future]] = future.result()
        output, error = streams["output"], streams["error"]
        exit_code = process.wait()
        lines = [line for line in output.splitlines() if line.startswith("OVERMIND_PREDICTIONS=")]
        if exit_code != 0 or len(lines) != 1:
            raise InputValidationError(
                "Predictor failed in independent execution: " + error[-2000:]
            )
        predictions = np.asarray(json.loads(lines[0].split("=", 1)[1]), dtype=float)
        if (
            predictions.shape != (len(inputs),)
            or not np.isfinite(predictions).all()
            or (predictions < 0).any()
            or (predictions > 1).any()
        ):
            raise InputValidationError("Predictor must return one finite probability per input")
        result = {
            **action.result,
            "rows": len(inputs),
            "predictor_exit_code": exit_code,
            "labels": {
                "positive": action.arguments["positive"],
                "negative": action.arguments["negative"],
                "positive_count": sum(targets),
            },
            "predictions_sha256": hashlib.sha256(predictions.tobytes()).hexdigest(),
            "metrics": {
                "roc_auc": float(roc_auc_score(targets, predictions)),
                "pr_auc": float(average_precision_score(targets, predictions)),
                "log_loss": float(log_loss(targets, predictions)),
                "brier": float(brier_score_loss(targets, predictions)),
            },
            "verification": "Independent input-only predictor execution; sealed labels scored outside its sandbox",
            "scope": "Held out from this research assignment; historical source exposure is separate",
        }
        retained = research.retain(
            action,
            Artifact(
                path="sealed-predictions.jsonl",
                title="Independent sealed predictions",
                kind="evaluation",
                metadata={
                    "cell": str(source.pk),
                    "model": str(selected.pk),
                    "access": "final_data",
                },
            ),
            b"".join(
                (
                    json.dumps({"row": row, "target": target, "probability": float(probability)})
                    + "\n"
                ).encode()
                for row, target, probability in zip(identities, targets, predictions, strict=True)
            ),
        )
        result["predictions_artifact"] = str(retained.pk)
        research.complete(action, result)
    except Exception as exc:
        research.complete(action, {**action.result, "error": str(exc)[:3000]}, state="failed")
    finally:
        if sandbox is not None:
            sandbox.terminate(wait=True)
            action.result = {**action.result, "sandbox_cleanup_exit_code": sandbox.poll()}
            action.save(update_fields=["result"])
    return action


def reconcile(action):
    if action.state != "running" or (timezone.now() - action.started_at).total_seconds() < 240:
        return
    try:
        sandbox = (
            modal.Sandbox.from_id(action.result["sandbox"])
            if action.result.get("sandbox")
            else modal.Sandbox.from_name(
                research_workspace.APP,
                f"research-qualification-{action.pk}",
                environment_name=research_workspace.environment(),
            )
        )
        sandbox.terminate(wait=True)
        outcome = {
            **action.result,
            "sandbox_cleanup_exit_code": sandbox.poll(),
            "error": "Qualification worker did not retain a completed observation before its deadline",
        }
    except modal.exception.NotFoundError:
        outcome = {
            **action.result,
            "error": "Qualification acknowledgement is unknown; reservation retained and submission not repeated",
        }
    research.complete(action, outcome, state="unknown")
