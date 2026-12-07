from celery import shared_task

from overbae.services import slack


@shared_task
def deliver_notifications():
    slack.queue_notifications()
    slack.deliver_pending()
