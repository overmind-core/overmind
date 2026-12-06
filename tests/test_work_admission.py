from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import OperationalError, close_old_connections, connection, transaction
from factories import make_project

from overbae.models import ContextGraph, Project

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.covers("capacity")]


def admit_elsewhere(project_id):
    close_old_connections()
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '500ms'")
            Project.objects.lock(project_id)
        return "admitted"
    except OperationalError:
        return "waited"
    finally:
        connection.close()


def test_starting_work_waits_for_another_start_but_never_for_a_write_of_the_projects_rows():
    project = make_project()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            ContextGraph.objects.create(project=project)
            with connection.cursor() as cursor:
                # Django defers foreign key checks to commit. Running them now takes the
                # key-share lock on the project's row that every such commit takes.
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            assert pool.submit(admit_elsewhere, project.pk).result(timeout=10) == "admitted"
        with transaction.atomic():
            Project.objects.lock(project.pk)
            assert pool.submit(admit_elsewhere, project.pk).result(timeout=10) == "waited"
