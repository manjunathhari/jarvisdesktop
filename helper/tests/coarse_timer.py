"""Run pytest with a Windows-like coarse timer (not collected by pytest):

    uv run python tests/coarse_timer.py tests/test_hearing.py tests/test_main.py

A Windows-like coarse timer (Python 3.12 on Windows: time.monotonic ticks every
15.625 ms; the event loop's waits round up to the tick; asyncio's clock resolution is the tick).
Patched before anything else is imported, so default arguments like clock=time.monotonic are
coarse too."""

import math
import selectors
import sys
import time

TICK = 0.015625
_real = time.monotonic


def coarse():
    return math.floor(_real() / TICK) * TICK


time.monotonic = coarse
for cls in {
    getattr(selectors, n)
    for n in ("DefaultSelector", "EpollSelector", "PollSelector", "SelectSelector")
    if hasattr(selectors, n)
}:
    orig = cls.select

    def select(self, timeout=None, _orig=orig):
        if timeout is not None and timeout > 0:
            timeout = math.ceil(timeout / TICK) * TICK
        return _orig(self, timeout)

    cls.select = select

import asyncio.base_events as base_events  # noqa: E402

_init = base_events.BaseEventLoop.__init__


def init(self, *args, **kwargs):
    _init(self, *args, **kwargs)
    self._clock_resolution = TICK


base_events.BaseEventLoop.__init__ = init

import pytest  # noqa: E402

sys.exit(pytest.main(sys.argv[1:]))
