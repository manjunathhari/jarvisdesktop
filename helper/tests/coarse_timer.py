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


def install() -> None:
    """Make the clock and the event loop's waits coarse, as on Windows. Call before any import
    of the code under test."""
    real = time.monotonic

    def coarse():
        return math.floor(real() / TICK) * TICK

    time.monotonic = coarse
    names = ("DefaultSelector", "EpollSelector", "PollSelector", "SelectSelector")
    for cls in {getattr(selectors, n) for n in names if hasattr(selectors, n)}:
        orig = cls.select

        def select(self, timeout=None, _orig=orig):
            if timeout is not None and timeout > 0:
                timeout = math.ceil(timeout / TICK) * TICK
            return _orig(self, timeout)

        cls.select = select

    import asyncio.base_events as base_events

    init = base_events.BaseEventLoop.__init__

    def coarse_init(self, *args, **kwargs):
        init(self, *args, **kwargs)
        self._clock_resolution = TICK

    base_events.BaseEventLoop.__init__ = coarse_init


if __name__ == "__main__":
    install()
    import pytest

    sys.exit(pytest.main(sys.argv[1:]))
