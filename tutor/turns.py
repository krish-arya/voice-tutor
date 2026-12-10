"""One active turn at a time, and the output gate that makes speculative turns possible.

Generation counter: every learner action (speech, typed text, topic change, interrupt) bumps it. A
turn's output is only delivered while its id == the current generation, so anything a cancelled or
superseded turn produces after the fact is dropped instead of played. Cancelling the asyncio.Task
also stops the work itself (LLM/TTS requests in flight).

Gate: a turn can start *speculatively*, while the learner is only pausing. It runs the LLM and TTS
straight away, but everything it would send (events and audio) is held in TurnCtx.held, and it
changes no session state. If the learner really has finished, release() flushes the held output
(usually the first audio is already there, so it plays at once). If they carry on talking, the turn
is cancelled and nobody ever sees it.
"""
import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

log = logging.getLogger(__name__)


@dataclass
class TurnCtx:
    tid: int
    client_seq: int | None
    user_text: str | None = None
    t_end: float = field(default_factory=time.perf_counter)   # end of learner speech (or of the request)
    live: bool = True                 # False while speculative: output is held, state is untouched
    held: list = field(default_factory=list)   # dict events / bytes audio frames, in order
    released: asyncio.Event = field(default_factory=asyncio.Event)
    on_release: Callable[["TurnCtx"], None] | None = None   # commit point 1 (the learner's message)
    words: list = field(default_factory=list)   # STT words of user_text (pronunciation flags)
    user_committed: bool = False
    spoken: list[str] = field(default_factory=list)   # segment texts sent to the client, in order
    assistant_committed: bool = False
    marks: dict[str, int] = field(default_factory=dict)   # stage -> ms after t_end

    def __post_init__(self):
        if self.live:
            self.released.set()

    def mark(self, name: str, at: float | None = None) -> None:
        if name not in self.marks:
            self.marks[name] = int(((at or time.perf_counter()) - self.t_end) * 1000)


class TurnManager:
    def __init__(self) -> None:
        self._gen = 0
        self._task: asyncio.Task | None = None
        self.ctx: TurnCtx | None = None

    @property
    def current(self) -> int:
        return self._gen

    def is_current(self, turn_id: int) -> bool:
        return turn_id == self._gen

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def begin(self, run: Callable[[TurnCtx], Awaitable[None]], *, client_seq: int | None,
              live: bool = True, t_end: float | None = None, user_text: str | None = None,
              on_release: Callable[[TurnCtx], None] | None = None) -> TurnCtx:
        """Cancel whatever is running and start `run(ctx)` as the new current turn."""
        self.cancel()
        self._gen += 1
        ctx = TurnCtx(self._gen, client_seq, user_text=user_text, live=live,
                      t_end=t_end or time.perf_counter(), on_release=on_release)
        self.ctx = ctx
        self._task = asyncio.create_task(run(ctx), name=f"turn-{ctx.tid}")
        return ctx

    def cancel(self) -> int | None:
        """Invalidate the current turn. Returns its id if it was still running."""
        cancelled = None
        if self.busy:
            cancelled = self._gen
            self._task.cancel()
            log.info("cancelled in-flight turn %s", cancelled)
        self._gen += 1
        self.ctx = None
        return cancelled

    async def wait(self) -> None:
        """Wait for the current turn to finish (used by the eval script)."""
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
