"""Where a research agent's executor runs: Modal Sandboxes, or a local engine for development."""

from functools import cache

from django.conf import settings

from overbae.services.research_executor.docker import DockerExecutor
from overbae.services.research_executor.launch import (
    STATE,
    WORK,
    Executor,
    ExecutorUnavailableError,
    Launch,
    Status,
    mismatch,
)
from overbae.services.research_executor.modal import ModalExecutor

__all__ = [
    "STATE",
    "WORK",
    "Executor",
    "ExecutorUnavailableError",
    "Launch",
    "Status",
    "executor",
    "mismatch",
]


@cache
def executor() -> Executor:
    if settings.RESEARCH_EXECUTOR == "docker":
        return DockerExecutor(settings.RESEARCH_DOCKER_SOCKET)
    return ModalExecutor()
