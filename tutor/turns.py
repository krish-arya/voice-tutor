"""One active turn at a time.

Every learner action (audio, typed text, topic change, interrupt) bumps a generation counter.
A turn's output is only delivered while its id == the current generation, so anything a
cancelled or superseded turn produces after the fact is dropped instead of played.
Cancelling the asyncio.Task also stops the work itself (STT/LLM/TTS requests in flight).
"""
import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable

log = logging.getLogger(__name__)


class TurnManager:
    def __init__(self) -> None:
        self._gen = 0
        self._task: asyncio.Task | None = None

    @property
    def current(self) -> int:
        return self._gen

    def is_current(self, turn_id: int) -> bool:
        return turn_id == self._gen

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def begin(self, run: Callable[[int], Awaitable[None]]) -> int:
        """Cancel whatever is running and start `run(turn_id)` as the new current turn."""
        self.cancel()
        self._gen += 1
        tid = self._gen
        self._task = asyncio.create_task(run(tid), name=f"turn-{tid}")
        return tid

    def cancel(self) -> int | None:
        """Invalidate the current turn. Returns its id if it was still running."""
        cancelled = None
        if self.busy:
            cancelled = self._gen
            self._task.cancel()
            log.info("cancelled in-flight turn %s", cancelled)
        self._gen += 1
        return cancelled

    async def wait(self) -> None:
        """Wait for the current turn to finish (used by the eval script)."""
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
