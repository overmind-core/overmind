from django.db.models import Q

from overbae.models import (
    ExperimentNodeExecution,
    ResearchArtifact,
    ResearchAssignment,
    TrainingCampaign,
    TrainingTrial,
)
from overbae.services import training_campaigns


def flows(assignment):
    actions = assignment.agents.values_list("actions__pk", flat=True)
    return ResearchAssignment.objects.filter(
        project=assignment.project,
        execution__isnull=False,
        specification__task__controller_assignment=str(assignment.pk),
        specification__task__controller_action__in=[str(key) for key in actions if key],
    )


def artifacts(assignment):
    approved = {
        root.removeprefix("research_artifact:")
        for root in assignment.specification["context_roots"]
        if root.startswith("research_artifact:")
    }
    for identifiers in assignment.events.filter(kind="research_handoff").values_list(
        "payload__artifacts", flat=True
    ):
        approved.update(identifiers or [])
    visible = Q(assignment=assignment) | Q(pk__in=approved)
    # A controller can inspect exact published outputs, not every artifact in a child run.
    for outputs in ExperimentNodeExecution.objects.filter(
        execution__assignment__in=flows(assignment), state="completed"
    ).values_list("outputs", flat=True):
        for binding in outputs.values():
            if binding.get("artifact") and binding.get("fingerprint"):
                visible |= Q(pk=binding["artifact"], sha256=binding["fingerprint"])
    return ResearchArtifact.objects.filter(visible, assignment__project=assignment.project).exclude(
        metadata__contains={"access": "final_data"}
    )


def campaigns(assignment, *, observe=False):
    owners = {assignment.pk}
    if observe:
        owners.update(flows(assignment).values_list("pk", flat=True))
    inherited = set()
    receipts = ExperimentNodeExecution.objects.filter(
        execution__assignment_id__in=owners,
        execution__assignment__project=assignment.project,
        reused_from__execution__assignment__project=assignment.project,
        state="completed",
    ).values_list("outputs", flat=True)
    for outputs in receipts:
        inherited.update(
            binding["campaign"]
            for binding in outputs.values()
            if binding.get("kind") == "model" and binding.get("campaign")
        )
    if observe:
        # A pinned checkpoint grants read access, never control of its original campaign.
        for inputs in ExperimentNodeExecution.objects.filter(
            execution__assignment_id__in=owners,
            execution__assignment__project=assignment.project,
        ).values_list("inputs", flat=True):
            binding = inputs.get("model", {})
            if binding.get("campaign") and verified_model(assignment.project, binding):
                inherited.add(binding["campaign"])
    return TrainingCampaign.objects.filter(project=assignment.project).filter(
        Q(research_assignment_id__in=owners) | Q(pk__in=inherited)
    )


def verified_model(project, binding):
    trial = (
        TrainingTrial.objects.filter(
            campaign__project=project,
            campaign_id=binding.get("campaign"),
            job_id=binding.get("job"),
        )
        .select_related("campaign", "job")
        .first()
    )
    if trial is None:
        return False
    proof = training_campaigns.selection_evidence(trial, trial.campaign.specification["metric"])
    return (
        proof["eligible"]
        and binding.get("model") == trial.job.base_model
        and binding.get("fingerprint") == proof["checkpoint"]["identity"]
        and binding.get("checkpoint", {}).get("identity") == proof["checkpoint"]["identity"]
    )
