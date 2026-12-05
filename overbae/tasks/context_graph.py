from celery import shared_task

from overbae.models import Project
from overbae.services import context_graph


@shared_task(acks_late=True, time_limit=180, soft_time_limit=170)
def refresh_project(project_id):
    project = Project.objects.filter(pk=project_id, is_active=True).first()
    if project:
        # Spans, scores and signals are most of a busy project's graph, and a query indexes
        # the ones it reads. A rebuild holds the project's row while it reads them, and every
        # operation that locks that row waits for it.
        context_graph.refresh_operational(project)


@shared_task
def refresh_projects():
    for identity in Project.objects.filter(is_active=True).values_list("pk", flat=True).iterator():
        refresh_project.delay(str(identity))
