from celery import shared_task

from overbae.services.graph_memory import project_pending


@shared_task(acks_late=True)
def project_changes():
    return project_pending()
