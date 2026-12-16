"""Fail the worker's container health check when a process of its supervisor is down."""

import sys
import time

from overbae.worker import HEALTH_FILE

# The supervisor touches the file each second while every process it runs is alive.
STALE_SECONDS = 30

if __name__ == "__main__":
    try:
        fresh = time.time() - HEALTH_FILE.stat().st_mtime < STALE_SECONDS
    except FileNotFoundError:
        fresh = False
    sys.exit(0 if fresh else 1)
