import logging
import threading
import time
from contextlib import contextmanager

import redis
from django.conf import settings
from redis.exceptions import LockNotOwnedError

logger = logging.getLogger(__name__)


def _renew(lock, timeout: int, stop: threading.Event) -> None:
    # A blip costs one extension, not the lock: the next try still lands within
    # the lease. Only a lock that is already gone ends the renewal.
    while not stop.wait(timeout / 3):
        try:
            lock.extend(timeout, replace_ttl=True)
        except LockNotOwnedError:
            logger.warning("Lock %s lapsed while its holder still runs", lock.name)
            return
        except Exception:  # noqa: BLE001 — the holder keeps running; retry on the next beat
            logger.warning("Could not renew lock %s", lock.name, exc_info=True)


@contextmanager
def hold_one_slot(lock_name: str, slots: int, *, timeout: int):
    """Hold one of ``slots`` locks until the block exits.

    Modal's v1 volume rejects small commits once more than a handful of writers
    commit at once, so training uploads share five slots.
    """
    if slots < 1:
        raise ValueError("slots must be positive")
    # Tests run without Redis (``memory://``): every slot is free.
    if not settings.REDIS_URL.startswith(("redis://", "rediss://", "unix://")):
        yield
        return
    client = redis.from_url(settings.REDIS_URL, decode_responses=False)
    while True:
        for slot in range(slots):
            lock = client.lock(
                f"lock:{lock_name}:{slot}",
                timeout=timeout,
                blocking_timeout=0,
                thread_local=False,
            )
            if not lock.acquire(blocking=False):
                continue
            stop = threading.Event()
            threading.Thread(
                target=_renew,
                args=(lock, timeout, stop),
                name=f"lock {lock_name}:{slot}",
                daemon=True,
            ).start()
            try:
                yield
            finally:
                stop.set()
                try:
                    lock.release()
                except LockNotOwnedError:
                    logger.warning("Lock %s:%s lapsed while its holder still runs", lock_name, slot)
            return
        time.sleep(0.5)
