from __future__ import annotations

import time

import pytest

from overbae.api.streaming import iter_keeping_idle_alive

pytestmark = pytest.mark.covers("llm-gateway")


def test_first_item_is_ping():
    def source():
        yield "a"

    assert list(iter_keeping_idle_alive(source(), ping="p", interval_s=10)) == ["p", "a"]


def test_slow_source_emits_extra_pings():
    def source():
        time.sleep(0.25)
        yield "a"

    items = list(iter_keeping_idle_alive(source(), ping="p", interval_s=0.1))
    assert items[0] == "p"
    assert items[-1] == "a"
    assert items.count("p") >= 2


def test_exception_propagates_after_the_leading_ping():
    def source():
        yield from ()
        raise ValueError("boom")

    it = iter_keeping_idle_alive(source(), ping="p", interval_s=10)
    assert next(it) == "p"
    with pytest.raises(ValueError, match="boom"):
        next(it)


def test_close_stops_draining():
    n = 0

    def source():
        nonlocal n
        while True:
            n += 1
            yield n
            time.sleep(0.05)

    it = iter_keeping_idle_alive(source(), ping="p", interval_s=10)
    assert next(it) == "p"
    assert next(it) == 1
    it.close()
    frozen = n
    time.sleep(0.2)
    assert n <= frozen + 1
