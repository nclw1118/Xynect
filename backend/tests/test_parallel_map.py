import contextvars
import threading
import time

import pytest

from app.services.extraction.pdf._helpers import parallel_map

_var = contextvars.ContextVar("v", default="unset")


def test_keeps_input_order_and_runs_concurrently():
    threads = set()

    def slow(x):
        threads.add(threading.get_ident())
        time.sleep(0.05 * (5 - x))  # later items finish first
        return x * 10

    assert parallel_map(slow, range(5), 8) == [0, 10, 20, 30, 40]
    assert len(threads) > 1


def test_workers_see_callers_context():
    _var.set("session-log")
    assert parallel_map(lambda _: _var.get(), range(3), 3) == ["session-log"] * 3


def test_reraises_first_error():
    def boom(x):
        if x == 2:
            raise ValueError("bad page")
        return x

    with pytest.raises(ValueError, match="bad page"):
        parallel_map(boom, range(4), 4)


def test_sequential_when_concurrency_is_one():
    main = threading.get_ident()
    assert parallel_map(lambda x: threading.get_ident() == main, range(3), 1) == [True] * 3
