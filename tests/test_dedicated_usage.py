import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from overbae.models import BillingTelemetry, DedicatedDeployment, DeployedModel, Project, User
from overbae.services.inference_metrics import dedicated_usage

pytestmark = pytest.mark.covers("measured-facts")


@pytest.mark.django_db
def test_dedicated_usage_is_model_scoped_and_preserves_missing_measurements():
    project = Project.objects.create(name="Usage", slug="usage")
    user = User.objects.create_user(email="usage@test.com", password="test")
    model = DeployedModel.objects.create(project=project, model_id="usage-model")
    row = DedicatedDeployment.objects.create(
        project=project,
        deployed_model=model,
        gpu_type="H100",
        rate_usd_per_gpu_hour=4,
        credits_per_gpu_hour=400,
    )
    assert dedicated_usage(model, "24h")["credits"] is None

    def charge(deployment, metadata):
        return BillingTelemetry.objects.create(
            user=user,
            project=project,
            service="dedicated-inference",
            amount=-2,
            cause_kind="dedicated_deployment",
            cause_id=str(deployment),
            metadata=metadata,
        )

    charge(row.id, {"gpu_seconds": 3600})
    charge(uuid.uuid4(), {"gpu_seconds": 3600})
    # A row from before containers reported their GPU seconds.
    old = charge(row.id, {})
    BillingTelemetry.objects.filter(pk=old.pk).update(timestamp=timezone.now() - timedelta(days=2))
    result = dedicated_usage(model, "24h")
    assert result["credits"] == 200
    assert result["gpu_hours"] == 1
    assert sum(p["credits"] for p in result["points"]) == 200
    assert dedicated_usage(model, "all")["gpu_hours"] is None
