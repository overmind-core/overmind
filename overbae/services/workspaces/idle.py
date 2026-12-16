"""Deletes the workspaces their projects stopped using."""

import logging
from datetime import timedelta
from uuid import UUID

from django.db.models import Max
from django.utils import timezone

from overbae.models import AssistantThread
from overbae.services import workspaces

logger = logging.getLogger(__name__)

# A workspace holds copies of customer data: one its project has not used for this long is
# deleted, files and all. The next cell creates it again and copies in what it reads.
IDLE_WORKSPACE = timedelta(days=7)


def sweep() -> int:
    provider = workspaces.provider()
    held = {}
    for project in provider.projects():
        try:
            held[project] = UUID(project)
        except ValueError:
            # Not a project's workspace: nothing uses it.
            held[project] = None
    used = dict(
        AssistantThread.objects.filter(project_id__in=[key for key in held.values() if key])
        .values_list("project_id")
        .annotate(last=Max("updated_at"))
    )
    cutoff = timezone.now() - IDLE_WORKSPACE
    idle = [project for project, key in held.items() if used.get(key, cutoff) <= cutoff]
    removed = 0
    for project in idle:
        # A turn may have started since the read above: it keeps the workspace. One that
        # starts during the removal itself loses what it wrote in those seconds; a lock that
        # every cell holds against the removal would close that.
        if (
            held[project]
            and AssistantThread.objects.filter(
                project_id=held[project], updated_at__gt=timezone.now() - IDLE_WORKSPACE
            ).exists()
        ):
            continue
        try:
            provider.remove(project)
        except workspaces.WorkspaceUnavailableError as exc:
            logger.warning("idle workspace %s is not removed yet: %s", project, exc)
            continue
        removed += 1
    return removed
