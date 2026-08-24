"""Dispatcher FIFO claim/launch unit tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from tests.fakes import FakeClock, InMemoryJobRepository
from ytdlp_bot.application.dispatcher import ClockAwareDispatcher
from ytdlp_bot.domain.enums import JobState, MediaMode, Platform
from ytdlp_bot.domain.identity import Identity, JobId, MessageContext
from ytdlp_bot.domain.jobs import Job


def _make_job(index: int, *, clock: FakeClock) -> Job:
    jid = f"J{index:021d}"  # 22-char opaque id
    return Job(
        job_id=JobId(jid),
        idempotency_key=f"telegram:{index}",
        owner=Identity(platform=Platform.TELEGRAM, user_id="1"),
        message_context=MessageContext(
            platform=Platform.TELEGRAM,
            chat_id="1",
            response_target="1",
            effective_upload_limit_bytes=1,
        ),
        request_mode=MediaMode.VIDEO,
        selected_preset="best",
        source_display="https://example.com",
        state=JobState.QUEUED,
        dispatchable=True,
        acknowledged_at=clock.now(),
        created_at=clock.now(),
        updated_at=clock.now(),
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_dispatcher_claims_and_launches() -> None:
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    jobs = InMemoryJobRepository()
    launched: list[JobId] = []

    job = await jobs.create(_make_job(0, clock=clock))

    async def claim_next(*, controller_id: str, now, expected_states):
        return await jobs.claim_next(
            controller_id=controller_id, now=now, expected_states=expected_states
        )

    async def launch(j: Job) -> None:
        launched.append(j.job_id)

    d = ClockAwareDispatcher(
        claim_next=claim_next,
        launch=launch,
        controller_id="c1",
        concurrency=1,
        now_fn=clock.now,
    )
    assert await d.run_once() is True
    # launch runs in a background supervision task; wait for it to finish.
    await d.wait_idle()
    assert launched == [job.job_id]
    assert await d.run_once() is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_dispatcher_bounds_running_workers() -> None:
    """Concurrency slots must be held until the worker completes.

    With 3 queued jobs and concurrency=2, only two workers may run at once;
    the third must not start until a slot frees.
    """
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    jobs = InMemoryJobRepository()
    created: list[Job] = []
    for i in range(3):
        created.append(await jobs.create(_make_job(i, clock=clock)))

    async def claim_next(*, controller_id: str, now, expected_states):
        return await jobs.claim_next(
            controller_id=controller_id, now=now, expected_states=expected_states
        )

    gates: dict[str, asyncio.Event] = {}
    active = 0
    max_active = 0
    started_ids: list[str] = []

    async def launch(j: Job) -> None:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        gate = gates.setdefault(j.job_id.value, asyncio.Event())
        started_ids.append(j.job_id.value)
        await gate.wait()
        active -= 1

    d = ClockAwareDispatcher(
        claim_next=claim_next,
        launch=launch,
        controller_id="c1",
        concurrency=2,
        now_fn=clock.now,
    )

    async def wait_for(pred: Callable[[], bool], timeout: float = 2.0) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if pred():
                return True
            await asyncio.sleep(0.01)
        return False

    task = asyncio.create_task(d.run_forever())
    try:
        # First two workers start and block; the third stays queued.
        assert await wait_for(lambda: len(started_ids) == 2)
        assert max_active == 2
        assert started_ids == [created[0].job_id.value, created[1].job_id.value]

        # Free one slot: the third worker may then start, still bounded to 2.
        gates[created[0].job_id.value].set()
        assert await wait_for(lambda: len(started_ids) == 3)
        assert max_active == 2

        # Release everything.
        gates[created[1].job_id.value].set()
        gates[created[2].job_id.value].set()
        await d.wait_idle()
    finally:
        d.stop()
        await asyncio.gather(task, return_exceptions=True)

    assert max_active == 2
    assert len(started_ids) == 3


@pytest.mark.unit
@pytest.mark.asyncio
async def test_launch_failure_invokes_failure_handler_and_frees_slot() -> None:
    """When launch() raises, the supervision layer calls on_launch_failure so the
    claimed job can be terminated (FAILED) instead of staying stuck INSPECTING."""
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    jobs = InMemoryJobRepository()
    job = await jobs.create(_make_job(0, clock=clock))
    failures: list[tuple[Job, BaseException]] = []

    async def claim_next(*, controller_id: str, now, expected_states):
        return await jobs.claim_next(
            controller_id=controller_id, now=now, expected_states=expected_states
        )

    async def launch(j: Job) -> None:
        raise RuntimeError("spawn failed")

    async def on_failure(j: Job, exc: BaseException) -> None:
        failures.append((j, exc))

    d = ClockAwareDispatcher(
        claim_next=claim_next,
        launch=launch,
        controller_id="c1",
        concurrency=1,
        now_fn=clock.now,
        on_launch_failure=on_failure,
    )
    assert await d.run_once() is True
    await d.wait_idle()

    assert len(failures) == 1
    assert failures[0][0].job_id == job.job_id
    assert isinstance(failures[0][1], RuntimeError)
    # Slot is freed after the failed launch, so the dispatcher can move on.
    assert await d.run_once() is False
