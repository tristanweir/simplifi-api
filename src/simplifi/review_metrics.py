"""Optional aggregate timings. Never collect URLs, parameters, IDs or payloads."""

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import perf_counter

_active = ContextVar("review_metrics", default=None)


@contextmanager
def measure(name):
    active = _active.get()
    if active is None:
        yield
        return
    counts, lock = active
    start = perf_counter()
    try:
        yield
    finally:
        elapsed = perf_counter() - start
        with lock:
            counts[name + "_count"] += 1
            counts[name + "_ms"] += round(1000 * elapsed, 2)


@contextmanager
def timings():
    counts = Counter()
    token = _active.set((counts, Lock()))
    try:
        with measure("total"):
            yield counts
    finally:
        _active.reset(token)
