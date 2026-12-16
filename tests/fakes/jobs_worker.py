"""``python -m fakes.jobs_worker``: the platform's worker, which also knows the probe jobs."""

import django

django.setup()

import fakes.jobs_probe  # noqa: E402, F401
from overbae import worker  # noqa: E402

worker.main()
