from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.services import execution_mandates, training_campaigns, training_execution
from overbae.services.training_campaign_contract import TrialProposal
from overbae.tasks.training_campaigns import advance as advance_campaign


def advance(action, node):
    with execution_mandates.continuing_node(action) as admitted:
        if node != admitted:
            raise InputValidationError("The trial differs from its admitted flow node")
        campaign = action.agent.assignment.campaigns.filter(pk=action.result.get("id")).first()
        if campaign is None:
            raise InputValidationError("The admitted training campaign is unavailable")
        values = {
            **node["config"]["trial"],
            "base_model": action.experiment_inputs["model"]["model"],
        }
        if binding := action.experiment_inputs.get("program"):
            if binding["manifest"]["runtime"] != campaign.runtime:
                raise InputValidationError(
                    "The connected program targets a different training runtime"
                )
            program = training_execution.retain_program(
                campaign.project,
                context=campaign.context,
                files=binding["files"],
                manifest=binding["manifest"],
            )
            if values.get("program") not in {None, str(program.pk)}:
                raise InputValidationError("Trial program differs from its connected source")
            values["program"] = str(program.pk)
        proposal = TrialProposal.model_validate(values)
        trial = training_campaigns.propose(
            campaign,
            proposal=proposal.model_dump(mode="json", exclude_unset=True),
            request_key=f"flow-trial:{action.pk}",
            up_to=True,
            seed_action=action,
        )
        campaign.refresh_from_db()
        selected = training_campaigns.model_handoff(trial.job)
        if selected["state"] == "waiting":
            transaction.on_commit(lambda: advance_campaign.delay(str(campaign.pk)), robust=True)
            return {"state": "running", "outputs": {}, "reason": selected["reason"]}
        if selected["state"] != "ready":
            return {
                "state": "cancelled" if trial.job.status == "cancelled" else "failed",
                "outputs": {},
                "error": trial.job.error_message or selected["reason"],
            }
        return {
            "state": "completed",
            "outputs": {
                "model": {
                    "kind": "model",
                    "model": trial.job.base_model,
                    "job": str(trial.job_id),
                    "campaign": str(campaign.pk),
                    "fingerprint": selected["checkpoint"]["identity"],
                    "checkpoint": selected["checkpoint"],
                },
            },
        }
