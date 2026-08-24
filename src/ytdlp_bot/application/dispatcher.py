"""Database-backed FIFO job dispatcher with bounded running-worker slots."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime

from ytdlp_bot.domain.enums import JobState
from ytdlp_bot.domain.jobs import Job

log = logging.getLogger("ytdlp_bot.dispatcher")

ClaimFn = Callable[..., Awaitable[Job | None]]
LaunchFn = Callable[[Job], Awaitable[None]]
LaunchFailureFn = Callable[[Job, BaseException], Awaitable[None]]
NowFn = Callable[[], datetime]


@dataclass
class Dispatcher:
    """Claim and launch queued jobs with a strict concurrency bound.

    A concurrency slot is acquired before claiming and is NOT released when
    ``launch`` returns — it stays held until the supervision task completes,
    i.e. until the worker process actually terminates. This keeps
    ``worker_concurrency`` meaningful for CPU/disk/network load instead of
    letting every queued job spawn a worker at once.
    """

    claim_next: ClaimFn
    launch: LaunchFn
    controller_id: str
    concurrency: int = 2
    scan_interval_seconds: float = 1.0
    on_launch_failure: LaunchFailureFn | None = None
    _wake: asyncio.Event = field(default_factory=asyncio.Event)
    _stop: asyncio.Event = field(default_factory=asyncio.Event)
    _active: int = 0
    _sem: asyncio.Semaphore | None = None
    _inflight: set[asyncio.Task[None]] = field(default_factory=set)
    admission_open: bool = True

    def __post_init__(self) -> None:
        self._sem = asyncio.Semaphore(self.concurrency)

    def wake(self) -> None:
        """Wake the dispatcher loop to re-scan immediately (submission/completion)."""
        self._wake.set()

    def close_admission(self) -> None:
        self.admission_open = False

    async def run_once(self) -> bool:
        """Claim and launch at most one job. Returns True when a job was launched.

        The concurrency slot stays held (in a background supervision task) until
        the worker exits, so callers must not re-claim until the slot frees.
        """
        if not self.admission_open:
            return False
        assert self._sem is not None
        if self._sem.locked() and self._active >= self.concurrency:
            return False
        await self._sem.acquire()
        try:
            job = await self.claim_next(
                controller_id=self.controller_id,
                now=datetime.now().astimezone(),  # callers should inject clock via claim
                expected_states=[JobState.QUEUED],
            )
            # Prefer claim with injected now via partial; fallback above is last resort.
            if job is None:
                self._sem.release()
                return False
            self._active += 1
            task = asyncio.create_task(self._supervise(job))
            self._inflight.add(task)
            return True
        except Exception:
            self._sem.release()
            raise

    async def _supervise(self, job: Job) -> None:
        """Run one job to completion and free its concurrency slot afterwards."""
        task = asyncio.current_task()
        assert task is not None
        assert self._sem is not None
        try:
            # launch is expected to await the worker's full lifetime.
            await self.launch(job)
        except Exception as exc:
            log.warning(
                "dispatcher launch failed",
                extra={
                    "event": "job.launch_failed",
                    "job_id": job.job_id.value,
                    "error": type(exc).__name__,
                },
            )
            if self.on_launch_failure is not None:
                try:
                    # Let the composition root terminate the claimed job (e.g.
                    # FAILED + final message) so it never stays stuck INSPECTING.
                    await self.on_launch_failure(job, exc)
                except Exception as failure_exc:
                    log.exception(
                        "dispatcher launch-failure handler errored",
                        extra={
                            "event": "job.launch_failure_handler_error",
                            "job_id": job.job_id.value,
                            "error": type(failure_exc).__name__,
                        },
                    )
        finally:
            self._inflight.discard(task)
            self._active -= 1
            self._sem.release()
            self.wake()

    async def wait_idle(self) -> None:
        """Wait until no in-flight supervision task remains (tests / shutdown)."""
        while True:
            tasks = tuple(self._inflight)
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run_forever(self) -> None:
        while not self._stop.is_set():
            did = await self.run_once()
            if not did:
                # Idle scan is a slow recovery fallback; real work wakes us.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=self.scan_interval_seconds)
                self._wake.clear()

    def stop(self) -> None:
        self._stop.set()
        self.wake()


@dataclass
class ClockAwareDispatcher(Dispatcher):
    now_fn: NowFn | None = None

    async def run_once(self) -> bool:
        if not self.admission_open:
            return False
        assert self._sem is not None
        if self._sem.locked() and self._active >= self.concurrency:
            return False
        await self._sem.acquire()
        try:
            now = self.now_fn() if self.now_fn else datetime.now().astimezone()
            job = await self.claim_next(
                controller_id=self.controller_id,
                now=now,
                expected_states=[JobState.QUEUED],
            )
            if job is None:
                self._sem.release()
                return False
            self._active += 1
            task = asyncio.create_task(self._supervise(job))
            self._inflight.add(task)
            return True
        except Exception:
            self._sem.release()
            raise
