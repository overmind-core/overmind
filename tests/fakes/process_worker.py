import faulthandler
import json
import os
import sys
import time

import pytest
from celery.signals import before_task_publish, task_postrun, task_prerun, worker_ready

from tests.fakes.process_provider import RemoteModal


def boot_phase(name):
    print(f"recovery-worker {time.monotonic():.3f} {name}", file=sys.stderr, flush=True)


def main():
    faulthandler.enable()
    faulthandler.dump_traceback_later(15, repeat=True)
    boot_phase("loading")
    provider = os.environ["OVERMIND_TEST_PROVIDER_URL"]
    patches = pytest.MonkeyPatch()
    remote = RemoteModal(provider)
    remote.install(patches)
    os.environ["DJANGO_SETTINGS_MODULE"] = "tests.load.settings"
    os.environ["OVERMIND_TEST_HTTP_PROXY"] = provider
    from overbae.celery import app

    boot_phase("importing tasks")
    app.loader.import_default_modules()
    boot_phase("imported tasks")
    app.conf.CELERY_TASK_ROUTES = json.loads(os.environ["OVERMIND_TEST_RECOVERY_ROUTES"])
    app.conf.CELERY_TASK_DEFAULT_QUEUE = os.environ["OVERMIND_TEST_RECOVERY_DEFAULT_QUEUE"]
    app.amqp.flush_routes()
    app.amqp.router = app.amqp.Router()

    def published(sender=None, routing_key=None, headers=None, **_):
        remote.call(
            "task.event",
            event="published",
            name=sender,
            queue=routing_key,
            id=(headers or {}).get("id"),
        )

    def started(sender=None, task_id=None, **_):
        remote.call("task.event", event="started", name=sender.name, id=task_id)

    def finished(sender=None, task_id=None, state=None, **_):
        remote.call("task.event", event="finished", name=sender.name, id=task_id, state=state)

    def ready(**_):
        boot_phase("ready")
        faulthandler.cancel_dump_traceback_later()

    before_task_publish.connect(published, weak=False)
    task_prerun.connect(started, weak=False)
    task_postrun.connect(finished, weak=False)
    worker_ready.connect(ready, weak=False)
    boot_phase("starting worker")
    app.worker_main(sys.argv[1:])


if __name__ == "__main__":
    main()
