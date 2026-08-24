"""Worker event orchestration: progress, publication, delivery."""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from ytdlp_bot.application.capacity_publish import PublishService
from ytdlp_bot.application.delivery import DeliveryService
from ytdlp_bot.application.progress_reporter import ProgressReporter
from ytdlp_bot.domain.enums import FailureCode, JobState, MediaType, WorkerPhase
from ytdlp_bot.domain.identity import ArtifactId, JobId, MessageReference
from ytdlp_bot.domain.jobs import Artifact, Job
from ytdlp_bot.domain.progress import (
    FinalOutcomeView,
    ProgressSnapshot,
    progress_from_worker_values,
)
from ytdlp_bot.ports.media import WorkerEvent
from ytdlp_bot.ports.results import Ok
from ytdlp_bot.ports.system import IdGenerator

log = logging.getLogger("ytdlp_bot.orchestrator")


class JobMut(Protocol):
    async def get(self, job_id: JobId) -> Job | None: ...
    async def transition(
        self,
        job_id: JobId,
        *,
        expected_version: int,
        new_state: JobState,
        error_code: Any = None,
    ) -> Any: ...
    async def update_progress_snapshot(
        self, job_id: JobId, *, expected_version: int, progress: ProgressSnapshot
    ) -> Any: ...


class ArtifactMut(Protocol):
    async def create_available(self, artifact: Artifact) -> Artifact: ...


class PayloadMut(Protocol):
    async def delete(self, job_id: JobId) -> None: ...


class StoreMut(Protocol):
    async def atomically_publish(self, source_path: str, storage_key: str) -> None: ...


@dataclass
class Orchestrator:
    jobs: JobMut
    artifacts: ArtifactMut
    payloads: PayloadMut
    store: StoreMut
    delivery: DeliveryService
    progress: ProgressReporter
    ids: IdGenerator
    retention_seconds: int
    now_fn: object  # Callable[[], datetime]
    publisher: PublishService | None = None

    async def _finalize_cancelled(
        self, job_id: JobId, message_reference: MessageReference | None
    ) -> None:
        """Honor an in-flight cancellation by finalizing the job to CANCELLED.

        The worker emits artifact_candidate then worker_succeeded with no
        worker_cancelled in the normal completion path, so once a cancellation
        is detected here the orchestrator must finalize CANCELLED itself (using
        the latest version) instead of waiting for a terminal worker event that
        may never arrive.
        """
        latest = await self.jobs.get(job_id)
        if latest is not None and latest.state is not JobState.CANCELLED:
            with contextlib.suppress(Exception):
                await self.jobs.transition(
                    latest.job_id,
                    expected_version=latest.version,
                    new_state=JobState.CANCELLED,
                )
            latest = await self.jobs.get(job_id) or latest
        self.progress.mark_terminal(job_id)
        ref = (latest.message_reference if latest is not None else None) or message_reference
        if ref is not None:
            with contextlib.suppress(Exception):
                await self.delivery.platform.send_final(
                    ref,
                    FinalOutcomeView(
                        job_id=job_id,
                        outcome="cancelled",
                        message_key="outcome.cancelled",
                    ),
                )

    async def _transition_terminal(
        self,
        job_id: JobId,
        *,
        expected_version: int,
        new_state: JobState,
        error_code: FailureCode | None = None,
        message_reference: MessageReference | None,
    ) -> bool:
        """Transition to a terminal state, reconciling a lost CAS race.

        If a cancellation wins the race (job now CANCELLING / cancellation
        requested), finalize CANCELLED instead so the job never stays stuck
        waiting for a worker terminal event. Returns True when the job reached
        ``new_state``.
        """
        result = await self.jobs.transition(
            job_id,
            expected_version=expected_version,
            new_state=new_state,
            error_code=error_code,
        )
        if isinstance(result, Ok):
            return True
        latest = await self.jobs.get(job_id)
        if latest is None:
            return False
        if latest.state is new_state:
            return True
        if latest.cancellation_requested or latest.state is JobState.CANCELLING:
            await self._finalize_cancelled(job_id, message_reference)
            return False
        # CAS lost to an unrelated version bump; retry with the fresh version.
        result = await self.jobs.transition(
            latest.job_id,
            expected_version=latest.version,
            new_state=new_state,
            error_code=error_code,
        )
        return isinstance(result, Ok)

    async def handle_event(self, event: WorkerEvent) -> None:
        job = await self.jobs.get(event.job_id)
        if job is None:
            return
        if event.sequence <= job.last_event_sequence:
            return
        now: datetime = self.now_fn()  # type: ignore[operator]
        log.debug(
            "worker event",
            extra={
                "event": "worker.event",
                "job_id": event.job_id.value,
                "kind": event.kind,
                "worker_phase": event.phase.value if event.phase else None,
            },
        )

        if event.kind == "phase_changed" and event.phase is not None:
            mapping = {
                WorkerPhase.INSPECTING: JobState.INSPECTING,
                WorkerPhase.DOWNLOADING: JobState.DOWNLOADING,
                WorkerPhase.POST_PROCESSING: JobState.POST_PROCESSING,
                WorkerPhase.ARCHIVING: JobState.ARCHIVING,
                WorkerPhase.FINALIZING: JobState.DELIVERING,
            }
            target = mapping.get(event.phase)
            if (
                target
                and target is not job.state
                and job.state
                not in {
                    JobState.COMPLETED,
                    JobState.FAILED,
                    JobState.CANCELLED,
                }
            ):
                await self.jobs.transition(
                    job.job_id, expected_version=job.version, new_state=target
                )
                job = await self.jobs.get(job.job_id) or job

        if event.kind == "progress_changed" and event.payload:
            snap = progress_from_worker_values(
                phase=event.phase,
                downloaded_bytes=event.payload.get("downloaded_bytes"),  # type: ignore[arg-type]
                total_bytes=event.payload.get("total_bytes"),  # type: ignore[arg-type]
                speed_bytes_per_second=event.payload.get("speed"),  # type: ignore[arg-type]
                eta_seconds=event.payload.get("eta"),  # type: ignore[arg-type]
                playlist_completed=None,
                playlist_total=None,
                current_entry_index=None,
                current_entry_title=None,
                updated_at=now,
                source_sequence=event.sequence,
            )
            await self.jobs.update_progress_snapshot(
                job.job_id, expected_version=job.version, progress=snap
            )
            job = await self.jobs.get(job.job_id) or job
            if job.message_reference is not None:
                await self.progress.on_progress(
                    job_id=job.job_id,
                    state=job.state,
                    message_reference=job.message_reference,
                    progress=snap,
                    now=now,
                )

        if event.kind == "artifact_candidate" and event.payload:
            path = str(event.payload["path"])
            display = str(event.payload.get("display_name", "artifact.bin"))
            media = str(event.payload.get("media_type", "video/mp4"))
            if self.publisher is not None:
                art = await self.publisher.publish_candidate(
                    job=job,
                    source_path=path,
                    display_name=display,
                    media_type=MediaType(media),
                    now=now,
                )
                job = await self.jobs.get(job.job_id) or job
            else:
                raw_size = event.payload.get("byte_size")
                size = (
                    int(raw_size) if isinstance(raw_size, (int, str)) else Path(path).stat().st_size
                )
                key = self.ids.storage_key()
                await self.store.atomically_publish(path, key)
                art = Artifact(
                    artifact_id=ArtifactId(self.ids.artifact_id()),
                    job_id=job.job_id,
                    storage_key=key,
                    display_name=display,
                    media_type=MediaType(media),
                    byte_size=size,
                    ready_at=now,
                    expires_at=now + timedelta(seconds=self.retention_seconds),
                )
                art = await self.artifacts.create_available(art)
                await self.payloads.delete(job.job_id)
                if not job.cancellation_requested:
                    tr = await self.jobs.transition(
                        job.job_id,
                        expected_version=job.version,
                        new_state=JobState.DELIVERING,
                    )
                    if isinstance(tr, Ok):
                        job = tr.value
            if job.cancellation_requested or job.state is JobState.CANCELLING:
                # The user cancelled while the artifact was being finalized.
                # Do not deliver a completion message; finalize CANCELLED here
                # (no worker_cancelled is guaranteed in the normal path).
                await self._finalize_cancelled(job.job_id, job.message_reference)
                return
            if job.message_reference is not None:
                try:
                    delivery_result = await self.delivery.deliver(
                        job_id=job.job_id,
                        artifact=art,
                        context=job.message_context,
                        message_reference=job.message_reference,
                        now=now,
                    )
                except Exception as exc:
                    # Deliverer raised (e.g. final notification failed while the
                    # artifact is ready). Never claim COMPLETED on a failed handoff.
                    log.error(
                        "delivery failed",
                        extra={
                            "event": "job.delivery_failed",
                            "job_id": job.job_id.value,
                            "error": type(exc).__name__,
                        },
                    )
                    await self._transition_terminal(
                        job.job_id,
                        expected_version=job.version,
                        new_state=JobState.FAILED,
                        error_code=FailureCode.DELIVERY_UNAVAILABLE,
                        message_reference=job.message_reference,
                    )
                    self.progress.mark_terminal(job.job_id)
                    return
                current = await self.jobs.get(job.job_id)
                if current is not None:
                    if current.cancellation_requested or current.state is JobState.CANCELLING:
                        # The user cancelled while we were delivering. Do not
                        # override the pending cancellation with COMPLETED.
                        await self._finalize_cancelled(job.job_id, job.message_reference)
                        return
                    if delivery_result.error_code is not None:
                        await self._transition_terminal(
                            job.job_id,
                            expected_version=current.version,
                            new_state=JobState.FAILED,
                            error_code=delivery_result.error_code,
                            message_reference=job.message_reference,
                        )
                        self.progress.mark_terminal(job.job_id)
                        return
                    await self._transition_terminal(
                        job.job_id,
                        expected_version=current.version,
                        new_state=JobState.COMPLETED,
                        message_reference=job.message_reference,
                    )
                self.progress.mark_terminal(job.job_id)

        if event.kind == "worker_failed":
            if job.state in {
                JobState.FAILED,
                JobState.CANCELLED,
                JobState.CANCELLED_BY_RESTART,
                JobState.COMPLETED,
                JobState.COMPLETED_WITH_ERRORS,
            }:
                return
            if job.cancellation_requested:
                # A cancellation was requested; the worker exited (possibly
                # force-killed) without a clean worker_cancelled event. Treat
                # the outcome as cancelled, not failed.
                log.info(
                    "worker cancelled after termination",
                    extra={
                        "event": "worker.cancelled_after_termination",
                        "job_id": job.job_id.value,
                    },
                )
                await self.payloads.delete(job.job_id)
                await self.jobs.transition(
                    job.job_id,
                    expected_version=job.version,
                    new_state=JobState.CANCELLED,
                )
                self.progress.mark_terminal(job.job_id)
                if job.message_reference is not None:
                    await self.delivery.platform.send_final(
                        job.message_reference,
                        FinalOutcomeView(
                            job_id=job.job_id,
                            outcome="cancelled",
                            message_key="outcome.cancelled",
                        ),
                    )
                return
            fail_code = FailureCode.INTERNAL_ERROR
            raw_code = event.payload.get("error_code") if event.payload else None
            if isinstance(raw_code, str) and raw_code:
                try:
                    fail_code = FailureCode(raw_code)
                except ValueError:
                    fail_code = FailureCode.INTERNAL_ERROR
            log.warning(
                "worker failed",
                extra={
                    "event": "worker.failed",
                    "job_id": job.job_id.value,
                    "error_code": fail_code.value,
                    "worker_phase": event.phase.value if event.phase else None,
                },
            )
            await self.payloads.delete(job.job_id)
            await self.jobs.transition(
                job.job_id,
                expected_version=job.version,
                new_state=JobState.FAILED,
                error_code=fail_code,
            )
            self.progress.mark_terminal(job.job_id)
            if job.message_reference is not None:
                await self.delivery.platform.send_final(
                    job.message_reference,
                    FinalOutcomeView(
                        job_id=job.job_id,
                        outcome="failed",
                        message_key="outcome.failed",
                        error_code=fail_code,
                    ),
                )

        if event.kind == "worker_cancelled":
            if job.state in {
                JobState.CANCELLED,
                JobState.CANCELLED_BY_RESTART,
                JobState.FAILED,
                JobState.COMPLETED,
                JobState.COMPLETED_WITH_ERRORS,
            }:
                return
            log.info(
                "worker cancelled",
                extra={"event": "worker.cancelled", "job_id": job.job_id.value},
            )
            await self.payloads.delete(job.job_id)
            await self.jobs.transition(
                job.job_id,
                expected_version=job.version,
                new_state=JobState.CANCELLED,
            )
            self.progress.mark_terminal(job.job_id)
            if job.message_reference is not None:
                await self.delivery.platform.send_final(
                    job.message_reference,
                    FinalOutcomeView(
                        job_id=job.job_id,
                        outcome="cancelled",
                        message_key="outcome.cancelled",
                    ),
                )
