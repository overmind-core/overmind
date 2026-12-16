import os

from django.conf import settings
from django.core.asgi import get_asgi_application
from starlette.routing import Mount

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "overbae.settings")

# ASGI request threads release connections on every response. Only web processes share the pool.
if settings.ASGI_DATABASE_POOL_SIZE:
    settings.DATABASES["default"].setdefault("OPTIONS", {})["pool"] = {
        "min_size": 0,
        "max_size": settings.ASGI_DATABASE_POOL_SIZE,
        "timeout": 5,
    }

django_application = get_asgi_application()

from overbae.api.mcp import mcp_application  # noqa: E402

mcp_application.router.routes.append(Mount("/", app=django_application))
application = mcp_application
