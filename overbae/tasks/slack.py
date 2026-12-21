from overbae.jobs import task
from overbae.services import slack


@task("background", once=True, about="SlackDelivery.connection__project")
def deliver_notification(delivery_id):
    slack.deliver(delivery_id)
