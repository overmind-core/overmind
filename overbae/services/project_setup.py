"""Home's setup stage, decided on the server in one answer, so the Console never shows a
stage that a later answer replaces."""

from overbae.models import Activity, Capability, Cell, DeployedModel, EvalSet, FinetuningJob


def setup(project) -> dict:
    """Whether the repository was scanned, and each first step the project has reached. A
    deployment that stopped later still served; a dataset or eval set counts while it exists."""
    settings = project.settings or {}
    return {
        "scanned": bool(settings.get("repository_snapshot") or settings.get("last_synced_at"))
        or Capability.objects.filter(project=project).current().exists()
        or Activity.objects.filter(
            project=project, kind="repository_synced", status="completed"
        ).exists(),
        "dataset": Cell.objects.filter(
            dataset__project=project, state=Cell.State.OK, rows__gt=0
        ).exists(),
        "eval_set": EvalSet.objects.filter(project=project).exists(),
        "trained": FinetuningJob.objects.filter(
            project=project, status=FinetuningJob.Status.SUCCEEDED
        ).exists(),
        "deployed": DeployedModel.objects.filter(
            project=project, deployed_at__isnull=False
        ).exists(),
    }
