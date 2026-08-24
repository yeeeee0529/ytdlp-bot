"""Job service + command routing with fakes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.fakes import (
    DeterministicIdGenerator,
    FakeClock,
    FakeDnsResolver,
    FakeMediaWorker,
    FakePlatformPort,
    FakeUrlPreflightClient,
    InMemoryAccessRepository,
    InMemoryArtifactRepository,
    InMemoryJobPayloadRepository,
    InMemoryJobRepository,
)
from ytdlp_bot.adapters.security.signed_tokens import DownloadLinkIssuer, HmacTokenSigner
from ytdlp_bot.application.authorization import AuthorizationService
from ytdlp_bot.application.command_service import CommandService
from ytdlp_bot.application.job_service import JobService
from ytdlp_bot.application.url_safety import UrlSafetyService
from ytdlp_bot.domain.commands import (
    AcceptedJob,
    CancelArgs,
    CommandName,
    CommandRequest,
    HelpView,
    StatusArgs,
    StatusView,
    UserError,
    YtdlArgs,
)
from ytdlp_bot.domain.enums import (
    AccessMode,
    ArtifactAccessState,
    FailureCode,
    JobState,
    MediaMode,
    MediaType,
    Platform,
    VideoQuality,
)
from ytdlp_bot.domain.identity import ArtifactId, Identity, JobId, MessageContext, MessageReference
from ytdlp_bot.domain.jobs import Artifact, Job
from ytdlp_bot.ports.results import Ok


def _ctx() -> MessageContext:
    return MessageContext(
        platform=Platform.TELEGRAM,
        chat_id="1",
        response_target="1",
        effective_upload_limit_bytes=50_000_000,
    )


@pytest.fixture
def services() -> tuple[CommandService, FakePlatformPort, FakeClock]:
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    ids = DeterministicIdGenerator()
    jobs = InMemoryJobRepository()
    payloads = InMemoryJobPayloadRepository()
    access = InMemoryAccessRepository(AccessMode.ALLOW_ALL)
    arts = InMemoryArtifactRepository()
    auth = AuthorizationService(
        access=access,
        jobs=jobs,
        artifacts=arts,
        administrators=frozenset(),
    )
    dns = FakeDnsResolver()
    dns.map("example.com", "8.8.8.8")
    url = UrlSafetyService(
        dns=dns,
        preflight=FakeUrlPreflightClient(),
        allowed_ports=frozenset({80, 443}),
    )
    platform = FakePlatformPort()
    job_svc = JobService(
        auth=auth,
        url_safety=url,
        jobs=jobs,
        payloads=payloads,
        platform=platform,
        clock=clock,
        ids=ids,
    )
    return CommandService(jobs=job_svc), platform, clock


@pytest.mark.unit
@pytest.mark.asyncio
async def test_submit_status_cancel_help(services) -> None:
    cmd, platform, clock = services
    identity = Identity(platform=Platform.TELEGRAM, user_id="1")
    req = CommandRequest(
        request_id="u1",
        identity=identity,
        context=_ctx(),
        command=CommandName.YTDL,
        arguments=YtdlArgs(url="https://example.com/v", quality=VideoQuality.BEST),
        received_at=clock.now(),
    )
    result = await cmd.handle(req)
    assert isinstance(result, AcceptedJob)
    assert any(c[0] == "acknowledge_job" for c in platform.calls)

    st = await cmd.handle(
        CommandRequest(
            request_id="u2",
            identity=identity,
            context=_ctx(),
            command=CommandName.YTDL_STATUS,
            arguments=StatusArgs(job_id=result.job_id),
            received_at=clock.now(),
        )
    )
    assert st.job_id == result.job_id  # type: ignore[union-attr]

    help_r = await cmd.handle(
        CommandRequest(
            request_id="u3",
            identity=identity,
            context=_ctx(),
            command=CommandName.YTDL_HELP,
            arguments=__import__("ytdlp_bot.domain.commands", fromlist=["HelpArgs"]).HelpArgs(),
            received_at=clock.now(),
        )
    )
    assert isinstance(help_r, HelpView)
    assert help_r.message_key == "help.main"

    cancelled = await cmd.handle(
        CommandRequest(
            request_id="u4",
            identity=identity,
            context=_ctx(),
            command=CommandName.YTDL_CANCEL,
            arguments=CancelArgs(job_id=result.job_id),
            received_at=clock.now(),
        )
    )
    assert cancelled.state in {"cancelled", "cancelling"}  # type: ignore[union-attr]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_submit_sends_validating_notice(services) -> None:
    cmd, platform, clock = services
    identity = Identity(platform=Platform.TELEGRAM, user_id="1")
    req = CommandRequest(
        request_id="u1",
        identity=identity,
        context=_ctx(),
        command=CommandName.YTDL,
        arguments=YtdlArgs(url="https://example.com/v", quality=VideoQuality.BEST),
        received_at=clock.now(),
    )
    result = await cmd.handle(req)
    assert isinstance(result, AcceptedJob)
    # Immediate "validating source" feedback is sent before the job is acked.
    assert any(c[0] == "send_validating" for c in platform.calls)


def _job_service(
    *,
    with_workers: bool = False,
    artifacts: InMemoryArtifactRepository | None = None,
) -> tuple[JobService, FakeMediaWorker | None, FakePlatformPort, FakeClock, InMemoryJobRepository]:
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    ids = DeterministicIdGenerator()
    jobs = InMemoryJobRepository()
    payloads = InMemoryJobPayloadRepository()
    access = InMemoryAccessRepository(AccessMode.ALLOW_ALL)
    arts = artifacts if artifacts is not None else InMemoryArtifactRepository()
    auth = AuthorizationService(
        access=access,
        jobs=jobs,
        artifacts=arts,
        administrators=frozenset(),
    )
    dns = FakeDnsResolver()
    dns.map("example.com", "8.8.8.8")
    url = UrlSafetyService(
        dns=dns,
        preflight=FakeUrlPreflightClient(),
        allowed_ports=frozenset({80, 443}),
    )
    platform = FakePlatformPort()
    job_svc = JobService(
        auth=auth,
        url_safety=url,
        jobs=jobs,
        payloads=payloads,
        platform=platform,
        clock=clock,
        ids=ids,
    )
    job_svc.artifacts = arts
    signer = HmacTokenSigner(b"S" * 32, public_base_url="https://dl.example.invalid")
    job_svc.link_issuer = DownloadLinkIssuer(signer)
    job_svc.link_lifetime_seconds = 3600
    workers = FakeMediaWorker() if with_workers else None
    if workers is not None:
        job_svc.workers = workers
    return job_svc, workers, platform, clock, jobs


def _seed_job(
    jobs: InMemoryJobRepository,
    *,
    clock: FakeClock,
    state: JobState,
    identity: Identity,
) -> Job:
    jid = JobId("J" * 22)
    job = Job(
        job_id=jid,
        idempotency_key="telegram:1",
        owner=identity,
        message_context=_ctx(),
        request_mode=MediaMode.VIDEO,
        selected_preset="best",
        source_display="https://example.com",
        state=state,
        dispatchable=True,
        message_reference=MessageReference(platform=Platform.TELEGRAM, chat_id="1", message_id="5"),
        created_at=clock.now(),
        updated_at=clock.now(),
    )
    return job


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancel_queued_job_finalizes_without_worker() -> None:
    job_svc, workers, _platform, clock, jobs = _job_service(with_workers=True)
    identity = Identity(platform=Platform.TELEGRAM, user_id="1")
    job = _seed_job(jobs, clock=clock, state=JobState.QUEUED, identity=identity)
    await jobs.create(job)

    result = await job_svc.cancel(identity=identity, args=CancelArgs(job_id=job.job_id))
    assert isinstance(result, StatusView)
    assert result.state == JobState.CANCELLED.value
    assert result.message_key == "outcome.cancelled"
    # No running worker for a queued job.
    assert workers is not None and workers.cancelled == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancel_active_job_requests_worker_termination() -> None:
    job_svc, workers, _platform, clock, jobs = _job_service(with_workers=True)
    identity = Identity(platform=Platform.TELEGRAM, user_id="1")
    job = _seed_job(jobs, clock=clock, state=JobState.INSPECTING, identity=identity)
    await jobs.create(job)

    result = await job_svc.cancel(identity=identity, args=CancelArgs(job_id=job.job_id))
    assert isinstance(result, StatusView)
    # Active jobs transition through CANCELLING; the worker is told to stop.
    assert result.state in {JobState.CANCELLING.value, JobState.CANCELLED.value}
    assert workers is not None
    assert workers.cancelled == [job.job_id]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_status_renew_reissues_signed_link_and_bumps_token() -> None:
    job_svc, _workers, _platform, clock, jobs = _job_service()
    identity = Identity(platform=Platform.TELEGRAM, user_id="1")
    job = _seed_job(jobs, clock=clock, state=JobState.COMPLETED, identity=identity)
    await jobs.create(job)
    art = Artifact(
        artifact_id=ArtifactId("A" * 22),
        job_id=job.job_id,
        storage_key="S" * 22,
        display_name="a.mp4",
        media_type=MediaType.VIDEO_MP4,
        byte_size=10,
        ready_at=clock.now(),
        expires_at=clock.now() + timedelta(hours=1),
        access_state=ArtifactAccessState.AVAILABLE,
    )
    assert job_svc.artifacts is not None
    await job_svc.artifacts.create_available(art)  # type: ignore[attr-defined]

    result = await job_svc.status(
        identity=identity,
        args=StatusArgs(job_id=job.job_id, renew=True),
    )
    assert isinstance(result, StatusView)
    assert result.message_key == "status.renewed"
    assert result.renew_url is not None
    assert result.renew_url.startswith("https://dl.example.invalid/v1/artifacts/")
    assert "sig=" in result.renew_url
    refreshed = await job_svc.artifacts.get_for_job(job.job_id)
    assert refreshed is not None and refreshed.token_version == 2


class FlakyRenewRepo(InMemoryArtifactRepository):
    """Artifact repo whose token-version bump conflicts N times first."""

    def __init__(self, fail_times: int) -> None:
        super().__init__()
        self.fail_times = fail_times

    async def increment_token_version(self, artifact_id, *, expected_version):
        if self.fail_times > 0:
            self.fail_times -= 1
            art = self._items.get(artifact_id.value)
            from ytdlp_bot.ports.results import Conflict

            return Conflict(
                expected_version=expected_version,
                actual_version=art.version if art else None,
            )
        return await super().increment_token_version(artifact_id, expected_version=expected_version)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_status_renew_retries_on_token_version_conflict() -> None:
    """A concurrent renew that wins the CAS must not leave the loser issuing a
    link with a revoked (stale) token_version — retry on conflict instead."""
    flaky = FlakyRenewRepo(fail_times=1)
    job_svc, _workers, _platform, clock, jobs = _job_service(artifacts=flaky)
    identity = Identity(platform=Platform.TELEGRAM, user_id="1")
    job = _seed_job(jobs, clock=clock, state=JobState.COMPLETED, identity=identity)
    await jobs.create(job)
    art = Artifact(
        artifact_id=ArtifactId("A" * 22),
        job_id=job.job_id,
        storage_key="S" * 22,
        display_name="a.mp4",
        media_type=MediaType.VIDEO_MP4,
        byte_size=10,
        ready_at=clock.now(),
        expires_at=clock.now() + timedelta(hours=1),
        access_state=ArtifactAccessState.AVAILABLE,
    )
    await flaky.create_available(art)

    result = await job_svc.status(
        identity=identity,
        args=StatusArgs(job_id=job.job_id, renew=True),
    )
    assert isinstance(result, StatusView)
    assert result.message_key == "status.renewed"
    assert result.renew_url is not None
    refreshed = await flaky.get_for_job(job.job_id)
    assert refreshed is not None and refreshed.token_version == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_status_renew_conflict_exhausted_returns_failure() -> None:
    """If the token bump keeps conflicting, fail the renew rather than issuing a
    URL signed with a stale (already-revoked) token_version."""
    flaky = FlakyRenewRepo(fail_times=10)
    job_svc, _workers, _platform, clock, jobs = _job_service(artifacts=flaky)
    identity = Identity(platform=Platform.TELEGRAM, user_id="1")
    job = _seed_job(jobs, clock=clock, state=JobState.COMPLETED, identity=identity)
    await jobs.create(job)
    art = Artifact(
        artifact_id=ArtifactId("A" * 22),
        job_id=job.job_id,
        storage_key="S" * 22,
        display_name="a.mp4",
        media_type=MediaType.VIDEO_MP4,
        byte_size=10,
        ready_at=clock.now(),
        expires_at=clock.now() + timedelta(hours=1),
        access_state=ArtifactAccessState.AVAILABLE,
    )
    await flaky.create_available(art)

    result = await job_svc.status(
        identity=identity,
        args=StatusArgs(job_id=job.job_id, renew=True),
    )
    assert isinstance(result, UserError)
    assert result.code is FailureCode.LINK_UNAVAILABLE


class DeletingRenewRepo(InMemoryArtifactRepository):
    """Bump succeeds but the artifact becomes unavailable (deletion scheduled)."""

    async def increment_token_version(self, artifact_id, *, expected_version):
        art = self._items.get(artifact_id.value)
        if art is None or art.version != expected_version:
            from ytdlp_bot.ports.results import Conflict

            return Conflict(
                expected_version=expected_version,
                actual_version=art.version if art else None,
            )
        updated = art.with_updates(
            access_state=ArtifactAccessState.DELETION_PENDING,
            token_version=art.token_version + 1,
            version=art.version + 1,
        )
        self._items[artifact_id.value] = updated
        return Ok(updated)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_status_renew_refuses_unavailable_artifact_after_bump() -> None:
    """A renew must not issue a link for an artifact that became unavailable
    (e.g. deletion scheduled) between the read and the token bump."""
    repo = DeletingRenewRepo()
    job_svc, _workers, _platform, clock, jobs = _job_service(artifacts=repo)
    identity = Identity(platform=Platform.TELEGRAM, user_id="1")
    job = _seed_job(jobs, clock=clock, state=JobState.COMPLETED, identity=identity)
    await jobs.create(job)
    art = Artifact(
        artifact_id=ArtifactId("A" * 22),
        job_id=job.job_id,
        storage_key="S" * 22,
        display_name="a.mp4",
        media_type=MediaType.VIDEO_MP4,
        byte_size=10,
        ready_at=clock.now(),
        expires_at=clock.now() + timedelta(hours=1),
        access_state=ArtifactAccessState.AVAILABLE,
    )
    await repo.create_available(art)

    result = await job_svc.status(
        identity=identity,
        args=StatusArgs(job_id=job.job_id, renew=True),
    )
    assert isinstance(result, StatusView)
    assert result.message_key == "failure.artifact_not_found"
    assert result.renew_url is None
