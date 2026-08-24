"""Orchestrator terminal-state decisions: delivery failure and cancellation."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.fakes import (
    DeterministicIdGenerator,
    FakeClock,
    FakePlatformPort,
    InMemoryArtifactRepository,
    InMemoryJobPayloadRepository,
    InMemoryJobRepository,
)
from ytdlp_bot.adapters.storage.local_store import LocalArtifactStore
from ytdlp_bot.application.orchestrator import Orchestrator
from ytdlp_bot.application.progress_reporter import ProgressReporter
from ytdlp_bot.domain.enums import (
    DeliveryPlan,
    FailureCode,
    JobState,
    MediaMode,
    Platform,
    UploadOutcome,
    WorkerPhase,
)
from ytdlp_bot.domain.identity import Identity, JobId, MessageContext, MessageReference
from ytdlp_bot.domain.jobs import Job
from ytdlp_bot.domain.progress import DeliveryResult
from ytdlp_bot.ports.media import WorkerEvent
from ytdlp_bot.ports.results import Conflict, Result


class RacingCancelRepo(InMemoryJobRepository):
    """Simulates a cancellation that wins the CAS on the COMPLETED transition."""

    def __init__(self) -> None:
        super().__init__()
        self.armed = True

    async def transition(
        self,
        job_id: JobId,
        *,
        expected_version: int,
        new_state: JobState,
        error_code=None,
    ) -> Result[Job]:
        if self.armed and new_state is JobState.COMPLETED:
            self.armed = False
            job = self._jobs.get(job_id.value)
            if job is not None and job.version == expected_version:
                cancelled = job.with_updates(
                    state=JobState.CANCELLING,
                    cancellation_requested=True,
                    version=job.version + 1,
                )
                self._jobs[job_id.value] = cancelled
                return Conflict(expected_version=expected_version, actual_version=cancelled.version)
        return await super().transition(
            job_id, expected_version=expected_version, new_state=new_state, error_code=error_code
        )


def _ctx() -> MessageContext:
    return MessageContext(
        platform=Platform.TELEGRAM,
        chat_id="1",
        response_target="1",
        effective_upload_limit_bytes=50_000_000,
    )


def _seed_job(jobs: InMemoryJobRepository, *, state: JobState, cancelled: bool) -> Job:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    job = Job(
        job_id=JobId("J" * 22),
        idempotency_key="telegram:1",
        owner=Identity(platform=Platform.TELEGRAM, user_id="1"),
        message_context=_ctx(),
        request_mode=MediaMode.VIDEO,
        selected_preset="best",
        source_display="https://example.com",
        state=state,
        cancellation_requested=cancelled,
        dispatchable=True,
        message_reference=MessageReference(platform=Platform.TELEGRAM, chat_id="1", message_id="5"),
        created_at=now,
        updated_at=now,
    )
    return job


class BoomDelivery:
    """Delivery double that always raises on deliver (e.g. platform unavailable)."""

    def __init__(self, platform: FakePlatformPort) -> None:
        self.platform = platform

    async def deliver(self, **kwargs) -> None:
        raise RuntimeError("platform unavailable")


class SuccessDelivery:
    """Delivery double that always succeeds with a direct-upload result."""

    def __init__(self, platform: FakePlatformPort) -> None:
        self.platform = platform

    async def deliver(self, **kwargs) -> DeliveryResult:
        message_reference = kwargs.get("message_reference")
        return DeliveryResult(
            plan=DeliveryPlan.DIRECT_UPLOAD,
            attempt_count=1,
            upload_outcome=UploadOutcome.UPLOADED,
            platform_message=message_reference,
        )


def _orchestrator(
    *,
    delivery: object,
    store: LocalArtifactStore,
    platform: FakePlatformPort,
    jobs: InMemoryJobRepository | None = None,
) -> tuple[Orchestrator, InMemoryJobRepository, InMemoryJobPayloadRepository]:
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    ids = DeterministicIdGenerator()
    jobs = jobs if jobs is not None else InMemoryJobRepository()
    payloads = InMemoryJobPayloadRepository()
    arts = InMemoryArtifactRepository()
    return (
        Orchestrator(
            jobs=jobs,
            artifacts=arts,
            payloads=payloads,
            store=store,
            delivery=delivery,  # type: ignore[arg-type]
            progress=ProgressReporter(edit_progress=platform.edit_progress),
            ids=ids,
            retention_seconds=43200,
            now_fn=clock.now,
        ),
        jobs,
        payloads,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_delivery_failure_marks_failed_not_completed(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "s")
    platform = FakePlatformPort()
    orch, jobs, _payloads = _orchestrator(
        delivery=BoomDelivery(platform), store=store, platform=platform
    )

    jid = JobId("J" * 22)
    await jobs.create(_seed_job(jobs, state=JobState.DELIVERING, cancelled=False))
    artifact_src = tmp_path / "candidate.mp4"
    artifact_src.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)

    await orch.handle_event(
        WorkerEvent(
            sequence=1,
            job_id=jid,
            kind="artifact_candidate",
            phase=WorkerPhase.FINALIZING,
            payload={
                "path": str(artifact_src),
                "display_name": "a.mp4",
                "media_type": "video/mp4",
                "byte_size": 68,
            },
        )
    )

    final = await jobs.get(jid)
    assert final is not None
    # A failed handoff must never be reported as COMPLETED.
    assert final.state is JobState.FAILED
    assert final.error_code is FailureCode.DELIVERY_UNAVAILABLE
    # The artifact itself was still published (available for later status/renew).
    art = await orch.artifacts.get_for_job(jid)  # type: ignore[attr-defined]
    assert art is not None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_worker_failed_with_cancellation_requested_becomes_cancelled(
    tmp_path: Path,
) -> None:
    store = LocalArtifactStore(tmp_path / "s")
    platform = FakePlatformPort()
    orch, jobs, payloads = _orchestrator(
        delivery=BoomDelivery(platform), store=store, platform=platform
    )

    jid = JobId("J" * 22)
    await jobs.create(_seed_job(jobs, state=JobState.DOWNLOADING, cancelled=True))
    await payloads.put(
        __import__("ytdlp_bot.domain.jobs", fromlist=["JobPayload"]).JobPayload(
            job_id=jid,
            source_url="https://example.com/v",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    )

    await orch.handle_event(
        WorkerEvent(
            sequence=1,
            job_id=jid,
            kind="worker_failed",
            phase=WorkerPhase.DOWNLOADING,
            payload={"error_code": "INTERNAL_ERROR"},
        )
    )

    final = await jobs.get(jid)
    assert final is not None
    assert final.state is JobState.CANCELLED
    assert final.error_code is None
    assert await payloads.get(jid) is None
    finals = [c for c in platform.calls if c[0] == "send_final"]
    assert finals
    view = finals[-1][1][1]  # type: ignore[index]
    assert view.outcome == "cancelled"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancel_during_delivery_is_not_overridden_to_completed(tmp_path: Path) -> None:
    """A cancellation that lands while the artifact is delivered must be honored.

    The worker emits artifact_candidate then worker_succeeded with no
    worker_cancelled in the normal completion path, so the orchestrator must
    finalize CANCELLED itself instead of getting stuck in CANCELLING waiting
    for a terminal worker event that never arrives.
    """
    store = LocalArtifactStore(tmp_path / "s")
    platform = FakePlatformPort()
    orch, jobs, _payloads = _orchestrator(
        delivery=SuccessDelivery(platform), store=store, platform=platform
    )

    jid = JobId("J" * 22)
    await jobs.create(_seed_job(jobs, state=JobState.CANCELLING, cancelled=True))
    artifact_src = tmp_path / "candidate.mp4"
    artifact_src.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)

    await orch.handle_event(
        WorkerEvent(
            sequence=1,
            job_id=jid,
            kind="artifact_candidate",
            phase=WorkerPhase.FINALIZING,
            payload={
                "path": str(artifact_src),
                "display_name": "a.mp4",
                "media_type": "video/mp4",
                "byte_size": 68,
            },
        )
    )

    after_candidate = await jobs.get(jid)
    assert after_candidate is not None
    # Never overridden to COMPLETED while a cancellation is pending, and never
    # left stuck CANCELLING: finalized to CANCELLED right here.
    assert after_candidate.state is JobState.CANCELLED
    # No completion/delivery message was sent for the cancelled job.
    finals = [c for c in platform.calls if c[0] == "send_final"]
    assert finals
    view = finals[-1][1][1]  # type: ignore[index]
    assert view.outcome == "cancelled"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancel_winning_cas_on_completed_transition_finalizes_cancelled(
    tmp_path: Path,
) -> None:
    """TOCTOU: a cancellation landing between the pre-transition check and the
    COMPLETED CAS must win — the terminal transition conflict is reconciled by
    re-reading and finalizing CANCELLED, never leaving the job stuck."""
    store = LocalArtifactStore(tmp_path / "s")
    platform = FakePlatformPort()
    racing = RacingCancelRepo()
    orch, jobs, _payloads = _orchestrator(
        delivery=SuccessDelivery(platform), store=store, platform=platform, jobs=racing
    )

    jid = JobId("J" * 22)
    await racing.create(_seed_job(jobs, state=JobState.DELIVERING, cancelled=False))
    artifact_src = tmp_path / "candidate.mp4"
    artifact_src.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)

    await orch.handle_event(
        WorkerEvent(
            sequence=1,
            job_id=jid,
            kind="artifact_candidate",
            phase=WorkerPhase.FINALIZING,
            payload={
                "path": str(artifact_src),
                "display_name": "a.mp4",
                "media_type": "video/mp4",
                "byte_size": 68,
            },
        )
    )

    final = await jobs.get(jid)
    assert final is not None
    # The cancelled CAS loser reconciles to CANCELLED, not a stuck CANCELLING.
    assert final.state is JobState.CANCELLED
    finals = [c for c in platform.calls if c[0] == "send_final"]
    assert finals
    view = finals[-1][1][1]  # type: ignore[index]
    assert view.outcome == "cancelled"
