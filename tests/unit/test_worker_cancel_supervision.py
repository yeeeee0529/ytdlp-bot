"""wait_for_exit supervision semantics: shield + InProcess cancellation."""

from __future__ import annotations

import asyncio

import pytest

from ytdlp_bot.adapters.media.worker_supervisor import InProcessWorkerSupervisor
from ytdlp_bot.domain.identity import JobId


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wait_for_exit_timeout_does_not_cancel_underlying_task() -> None:
    """A timed-out wait must not cancel the supervised task, so the caller can
    still force_terminate the (still-registered) worker afterwards."""
    sup = InProcessWorkerSupervisor()
    jid = JobId("J" * 22)
    released = asyncio.Event()

    async def hang() -> None:
        await released.wait()

    task = asyncio.create_task(hang())
    sup._tasks[jid.value] = task

    exited = await sup.wait_for_exit(jid, timeout=0.01)
    assert exited is False
    # Shielded: the underlying task must still be alive and uncancelled, and the
    # supervisor registry must still hold it so force_terminate can find it.
    assert not task.done()
    assert not task.cancelled()
    assert sup._tasks.get(jid.value) is task

    released.set()
    await task


@pytest.mark.unit
@pytest.mark.asyncio
async def test_inprocess_cancel_wait_for_exit_returns_true() -> None:
    """request_cancel() cancels the worker task; wait_for_exit must treat that
    as a clean exit instead of propagating CancelledError into the caller."""
    sup = InProcessWorkerSupervisor()
    jid = JobId("J" * 22)
    started = asyncio.Event()

    async def runner() -> None:
        started.set()
        await asyncio.sleep(60)

    task = asyncio.create_task(runner())
    sup._tasks[jid.value] = task
    await started.wait()

    await sup.request_cancel(jid)
    # Must not raise CancelledError; a cancelled worker counts as exited.
    assert await sup.wait_for_exit(jid, timeout=1.0) is True
