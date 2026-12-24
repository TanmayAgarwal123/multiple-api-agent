"""An asyncio event loop on simulated time: a two-minute timeout takes no time, and runs repeat exactly."""

from __future__ import annotations

import asyncio
import selectors
from collections.abc import Callable, Coroutine
from typing import Any


class _JumpingSelector(selectors.DefaultSelector):
    """Never waits. When the loop would sleep, simulated time moves on instead."""

    now = 0.0

    def select(self, timeout: float | None = None) -> list:
        if timeout is None:
            raise RuntimeError("simulation deadlock: every task is waiting and no timer is set")
        self.now += max(timeout, 0)
        return []


class SimLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        self._sim = _JumpingSelector()
        super().__init__(self._sim)

    def time(self) -> float:
        return self._sim.now

    def run_in_executor(self, executor: Any, func: Callable[..., Any], *args: Any) -> asyncio.Future:
        """Inline: a worker thread would make the order of events depend on the machine."""
        future = self.create_future()
        try:
            future.set_result(func(*args))
        except Exception as e:
            future.set_exception(e)
        return future


def run_simulated[T](coro: Coroutine[Any, Any, T]) -> T:
    with asyncio.Runner(loop_factory=SimLoop) as runner:
        return runner.run(coro)
