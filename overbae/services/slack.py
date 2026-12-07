import hashlib
import secrets
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

import httpx
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from overbae.core.errors import InputValidationError
from overbae.models import Activity, ProjectMembership, ResearchAssignment
from overbae.models.slack import (
    SlackAuthorization,
    SlackConnection,
    SlackDelivery,
    SlackRunSubscription,
)


def configured():
    redirect = urlsplit(settings.SLACK_REDIRECT_URI)
    return bool(
        settings.SLACK_CLIENT_ID
        and settings.SLACK_CLIENT_SECRET
        and redirect.scheme == "https"
        and redirect.netloc
    )


def connection_status(project):
    connection = SlackConnection.objects.filter(project=project).first()
    return {
        "configured": configured(),
        "connected": connection is not None,
        "workspace_name": connection.workspace_name if connection else "",
        "channel_name": connection.channel_name if connection else "",
        "enabled": connection.enabled if connection else False,
        "notify_completed": connection.notify_completed if connection else True,
        "notify_failed": connection.notify_failed if connection else True,
        "last_sent_at": connection.last_sent_at if connection else None,
        "delivery_error": connection.delivery_error if connection else "",
    }


def begin_authorization(project, user):
    if not configured():
        raise InputValidationError("Slack app setup is not complete on this server.")
    state = secrets.token_urlsafe(32)
    with transaction.atomic():
        type(project).objects.select_for_update().get(pk=project.pk)
        SlackAuthorization.objects.filter(project=project, user=user).delete()
        SlackAuthorization.objects.filter(expires_at__lt=timezone.now()).delete()
        SlackAuthorization.objects.create(
            state_hash=hashlib.sha256(state.encode()).hexdigest(),
            project=project,
            user=user,
            expires_at=timezone.now() + timedelta(minutes=10),
        )
    return "https://slack.com/oauth/v2/authorize?" + urlencode(
        {
            "client_id": settings.SLACK_CLIENT_ID,
            "scope": "incoming-webhook",
            "redirect_uri": settings.SLACK_REDIRECT_URI,
            "state": state,
        }
    )


@transaction.atomic
def finish_authorization(state, code):
    pending = (
        SlackAuthorization.objects.select_related("project")
        .filter(state_hash=hashlib.sha256(state.encode()).hexdigest())
        .first()
    )
    if not pending:
        raise InputValidationError("Slack authorization expired. Connect again.")
    # Serialize consent with disconnect and reconnect before consuming its nonce.
    type(pending.project).objects.select_for_update().get(pk=pending.project_id)
    with transaction.atomic():
        authorization = (
            SlackAuthorization.objects.select_for_update()
            .select_related("project", "user")
            .filter(state_hash=hashlib.sha256(state.encode()).hexdigest())
            .first()
        )
        if not authorization or authorization.expires_at <= timezone.now():
            raise InputValidationError("Slack authorization expired. Connect again.")
        project, user = authorization.project, authorization.user
        authorization.delete()
    if not ProjectMembership.objects.filter(project=project, user=user).exists():
        raise InputValidationError("Project access is required to connect Slack.")
    if not code:
        raise InputValidationError("Slack connection was not approved.")
    try:
        response = httpx.post(
            "https://slack.com/api/oauth.v2.access",
            data={
                "client_id": settings.SLACK_CLIENT_ID,
                "client_secret": settings.SLACK_CLIENT_SECRET,
                "redirect_uri": settings.SLACK_REDIRECT_URI,
                "code": code,
            },
            timeout=15,
            follow_redirects=False,
        )
        response.raise_for_status()
        result = response.json()
        webhook = result.get("incoming_webhook", {})
        workspace = result.get("team", {})
        url = urlsplit(webhook.get("url", ""))
        if (
            not result.get("ok")
            or url.scheme != "https"
            or url.netloc != "hooks.slack.com"
            or not url.path.startswith("/services/")
            or url.query
            or url.fragment
            or not webhook.get("channel_id")
            or not workspace.get("id")
        ):
            raise ValueError("Invalid Slack installation")
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        raise InputValidationError("Slack authorization failed. Connect again.") from None
    with transaction.atomic():
        # Lock the project even on first install, when no connection row exists yet.
        type(project).objects.select_for_update().get(pk=project.pk)
        if not ProjectMembership.objects.filter(project=project, user=user).exists():
            raise InputValidationError("Project access is required to connect Slack.")
        connection, _ = SlackConnection.objects.update_or_create(
            project=project,
            defaults={
                "workspace_id": workspace["id"],
                "workspace_name": workspace.get("name", workspace["id"]),
                "channel_id": webhook["channel_id"],
                "channel_name": webhook.get("channel", webhook["channel_id"]),
                "webhook_url": webhook["url"],
                "connected_at": timezone.now(),
                "enabled": True,
                "delivery_error": "",
                "last_sent_at": None,
            },
        )
        # A changed channel must not receive messages queued for the previous installation.
        SlackDelivery.objects.filter(connection=connection).delete()
    return project


def update_connection(project, **values):
    if not SlackConnection.objects.filter(project=project).update(**values):
        raise InputValidationError("Connect Slack first.")
    return connection_status(project)


def disconnect(project):
    with transaction.atomic():
        type(project).objects.select_for_update().get(pk=project.pk)
        SlackAuthorization.objects.filter(project=project).delete()
        SlackConnection.objects.filter(project=project).delete()


def queue_test(project, request_key):
    connection = SlackConnection.objects.filter(project=project, enabled=True).first()
    if not connection:
        raise InputValidationError("Connect and enable Slack first.")
    delivery, _ = SlackDelivery.objects.get_or_create(
        connection=connection,
        event_key=f"test:{request_key}",
        defaults={
            "text": "Overmind is connected. Project notifications will appear in this channel."
        },
    )
    return delivery


def run_notification(project, run_id, *, enabled=None):
    with transaction.atomic():
        run = (
            ResearchAssignment.objects.select_for_update()
            .filter(pk=run_id, project=project, experiment_revision__isnull=False)
            .first()
        )
        if run is None:
            raise InputValidationError("Select an experiment run in this project.")
        connection = SlackConnection.objects.filter(project=project).first()
        subscription = SlackRunSubscription.objects.filter(run=run).first()
        available = bool(connection and connection.enabled)
        if enabled is not None:
            if enabled and not available:
                raise InputValidationError("Connect and enable Slack in Integrations first.")
            if enabled and not subscription and run.state in {"completed", "failed", "cancelled"}:
                raise InputValidationError("This run has already finished.")
            if connection:
                subscription, _ = SlackRunSubscription.objects.update_or_create(
                    run=run, defaults={"connection": connection, "enabled": enabled}
                )
            if not enabled and subscription:
                SlackDelivery.objects.filter(subscription=subscription, status="pending").update(
                    status="cancelled", updated_at=timezone.now()
                )
        delivery = (
            SlackDelivery.objects.filter(subscription=subscription).first()
            if subscription
            else None
        )
        return {
            "enabled": bool(subscription and subscription.enabled and available),
            "available": available,
            "channel_name": connection.channel_name if connection else "",
            "delivery_status": delivery.status if delivery else "",
        }


def queue_run_notifications():
    existing = SlackDelivery.objects.filter(subscription_id=OuterRef("pk"))
    subscriptions = (
        SlackRunSubscription.objects.filter(
            enabled=True,
            connection__enabled=True,
            run__state__in=["completed", "failed", "cancelled"],
        )
        .annotate(delivered=Exists(existing))
        .filter(delivered=False)
        .select_related("connection", "run__experiment_revision")
        .order_by("created_at")[:100]
    )
    for subscription in subscriptions.iterator():
        run = subscription.run
        if subscription.connection.project_id != run.project_id:
            continue
        url = f"{settings.FRONTEND_URL.rstrip('/')}/experiments/{run.experiment_revision.experiment_id}?projectId={run.project_id}&run={run.pk}"
        SlackDelivery.objects.get_or_create(
            connection=subscription.connection,
            event_key=f"experiment-run:{run.pk}",
            defaults={
                "subscription": subscription,
                "text": f"Overmind experiment {run.state}.\n{url}",
            },
        )


def queue_notifications():
    queue_run_notifications()
    for connection in SlackConnection.objects.filter(enabled=True).iterator():
        statuses = []
        if connection.notify_completed:
            statuses.append("completed")
        if connection.notify_failed:
            statuses.append("failed")
        existing = SlackDelivery.objects.filter(connection=connection, activity_id=OuterRef("pk"))
        activities = (
            Activity.objects.filter(
                project_id=connection.project_id,
                updated_at__gte=connection.connected_at,
                status__in=statuses,
            )
            .exclude(task_kind="")
            .annotate(delivered=Exists(existing))
            .filter(delivered=False)
            .order_by("updated_at")[:100]
        )
        for activity in activities:
            # Fixed text avoids Slack mention markup and excludes prompts, payloads and secrets.
            text = f"Overmind task {activity.status}.\n{settings.FRONTEND_URL.rstrip('/')}/?projectId={connection.project_id}"
            SlackDelivery.objects.get_or_create(
                connection=connection,
                event_key=f"activity:{activity.pk}",
                defaults={"activity": activity, "text": text},
            )


def deliver_pending():
    now = timezone.now()
    stale = SlackDelivery.objects.filter(
        status="sending", updated_at__lt=now - timedelta(minutes=5)
    )
    SlackConnection.objects.filter(pk__in=stale.values("connection_id")).update(
        delivery_error="Slack delivery could not be confirmed. It will not be resent."
    )
    stale.update(status="unknown", updated_at=now)
    ids = list(
        SlackDelivery.objects.filter(
            status="pending", next_attempt_at__lte=now, connection__enabled=True
        )
        .order_by("next_attempt_at")
        .values_list("pk", flat=True)[:20]
    )
    for identity in ids:
        deliver(identity)


def deliver(identity):
    with transaction.atomic():
        delivery = (
            SlackDelivery.objects.select_for_update(skip_locked=True)
            .select_related("connection")
            .filter(
                pk=identity,
                status="pending",
                next_attempt_at__lte=timezone.now(),
                connection__enabled=True,
            )
            .first()
        )
        if not delivery:
            return
        if (
            delivery.subscription_id
            and not SlackRunSubscription.objects.filter(
                pk=delivery.subscription_id,
                enabled=True,
                run__project_id=delivery.connection.project_id,
            ).exists()
        ):
            delivery.status = "cancelled"
            delivery.save(update_fields=["status", "updated_at"])
            return
        delivery.status = "sending"
        delivery.attempts += 1
        delivery.save(update_fields=["status", "attempts", "updated_at"])
        url, text = delivery.connection.webhook_url, delivery.text
    status, message, delay = "failed", "Slack rejected the notification. Check the connection.", 0
    try:
        response = httpx.post(
            url,
            json={"text": text, "unfurl_links": False, "unfurl_media": False},
            timeout=10,
            follow_redirects=False,
        )
        if response.status_code == 200 and response.text.strip() == "ok":
            status, message = "sent", ""
        elif response.status_code == 429:
            status, message = "pending", "Slack rate limit reached. Delivery will retry."
            try:
                delay = min(3600, max(1, int(response.headers.get("Retry-After", "60"))))
            except ValueError:
                delay = 60
    except (httpx.ConnectError, httpx.ConnectTimeout):
        status, message, delay = "pending", "Slack is unreachable. Delivery will retry.", 60
    except httpx.HTTPError:
        # Webhooks cannot reconcile a lost acknowledgement, so an uncertain send is never repeated.
        status, message = "unknown", "Slack delivery could not be confirmed. It will not be resent."
    if status == "pending" and delivery.attempts >= 5:
        status, message = "failed", "Slack delivery failed after five attempts."
    with transaction.atomic():
        updated = SlackDelivery.objects.filter(pk=identity, status="sending").update(
            status=status,
            next_attempt_at=timezone.now() + timedelta(seconds=delay),
            updated_at=timezone.now(),
        )
        if updated:
            values = {"delivery_error": message}
            if status == "sent":
                values["last_sent_at"] = timezone.now()
            SlackConnection.objects.filter(pk=delivery.connection_id).update(**values)
