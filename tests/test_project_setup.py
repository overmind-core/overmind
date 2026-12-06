import pytest
from conftest import frozen_dataset
from django.utils import timezone
from factories import auth_client, make_capability, make_project, make_user

from overbae.models import DeployedModel

pytestmark = [pytest.mark.django_db, pytest.mark.covers("home-setup")]


def test_home_setup_is_decided_once_and_a_reached_step_stays_done():
    user = make_user()
    project = make_project(member=user)
    client = auth_client(user)

    def setup():
        return client.get(f"/api/project-setup/?project={project.pk}").data

    assert setup() == {
        "scanned": False,
        "dataset": False,
        "eval_set": False,
        "trained": False,
        "deployed": False,
    }
    make_capability(project, "Support")
    frozen_dataset(project, user=user)
    served = DeployedModel.objects.create(
        project=project, model_id="ft-a", status="ready", deployed_at=timezone.now()
    )
    # A deployment that stopped since still served: the checklist does not come back.
    DeployedModel.objects.filter(pk=served.pk).update(status="deleted")
    assert setup() == {
        "scanned": True,
        "dataset": True,
        "eval_set": False,
        "trained": False,
        "deployed": True,
    }
    outsider = auth_client(make_user()).get(f"/api/project-setup/?project={project.pk}")
    assert outsider.status_code == 404
