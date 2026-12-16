from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar

from asgiref.sync import sync_to_async


class ExecutionStoppedError(RuntimeError):
    pass


_CURRENT: ContextVar[Callable[[], None] | None] = ContextVar("execution_guard", default=None)


@contextmanager
def guarded(check):
    previous = _CURRENT.get()

    def require():
        if previous is not None:
            previous()
        check()

    token = _CURRENT.set(require)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def require():
    if check := _CURRENT.get():
        check()


async def require_async():
    if check := _CURRENT.get():
        await sync_to_async(check)()
