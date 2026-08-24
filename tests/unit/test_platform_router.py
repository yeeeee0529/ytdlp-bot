"""PlatformRouter dispatches each operation to the message's platform adapter."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tests.fakes.platform import FakePlatformPort
from ytdlp_bot.adapters.platform.router import PlatformRouter
from ytdlp_bot.domain.commands import HelpView
from ytdlp_bot.domain.enums import JobState, Platform
from ytdlp_bot.domain.identity import JobId, MessageContext, MessageReference
from ytdlp_bot.domain.progress import ArtifactDescriptor, FinalOutcomeView, ProgressView


def _ctx(platform: Platform) -> MessageContext:
    return MessageContext(
        platform=platform,
        chat_id="9" if platform is Platform.DISCORD else "1",
        response_target="9" if platform is Platform.DISCORD else "1",
        effective_upload_limit_bytes=10_485_760 if platform is Platform.DISCORD else 50_000_000,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_router_dispatches_discord_operations_to_discord_adapter() -> None:
    tg = FakePlatformPort()
    dc = FakePlatformPort()
    router = PlatformRouter({Platform.TELEGRAM: tg, Platform.DISCORD: dc})
    now = datetime(2026, 1, 1, tzinfo=UTC)
    jid = JobId("J" * 22)
    _ = now

    dc_ctx = _ctx(Platform.DISCORD)
    dc_ref = await router.acknowledge_job(dc_ctx, jid, JobState.QUEUED)
    assert dc_ref.platform is Platform.DISCORD
    assert any(c[0] == "acknowledge_job" for c in dc.calls)
    assert not any(c[0] == "acknowledge_job" for c in tg.calls)

    await router.edit_progress(
        dc_ref,
        ProgressView(
            job_id=jid,
            state="downloading",
            phase="downloading",
            percent=10,
            playlist_completed=None,
            playlist_total=None,
            current_entry_title=None,
            warning_codes=(),
        ),
    )
    assert any(c[0] == "edit_progress" for c in dc.calls)
    assert not any(c[0] == "edit_progress" for c in tg.calls)

    outcome = await router.upload_artifact(
        dc_ctx,
        ArtifactDescriptor(
            artifact_id="A" * 22,
            display_name="a.mp4",
            media_type="video/mp4",
            byte_size=1,
            storage_key="S" * 22,
        ),
    )
    assert outcome.value == "uploaded"
    assert any(c[0] == "upload_artifact" for c in dc.calls)
    assert not any(c[0] == "upload_artifact" for c in tg.calls)

    await router.send_final(
        dc_ref,
        FinalOutcomeView(job_id=jid, outcome="completed", message_key="outcome.completed"),
    )
    assert any(c[0] == "send_final" for c in dc.calls)
    assert not any(c[0] == "send_final" for c in tg.calls)

    await router.send_command_response(dc_ctx, HelpView())
    assert any(c[0] == "send_command_response" for c in dc.calls)
    assert not any(c[0] == "send_command_response" for c in tg.calls)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_router_still_routes_telegram_when_both_enabled() -> None:
    tg = FakePlatformPort()
    dc = FakePlatformPort()
    router = PlatformRouter({Platform.TELEGRAM: tg, Platform.DISCORD: dc})
    jid = JobId("J" * 22)
    tg_ctx = _ctx(Platform.TELEGRAM)

    ref = await router.acknowledge_job(tg_ctx, jid, JobState.QUEUED)
    assert ref.platform is Platform.TELEGRAM
    assert any(c[0] == "acknowledge_job" for c in tg.calls)
    assert not any(c[0] == "acknowledge_job" for c in dc.calls)

    await router.send_validating(tg_ctx)
    assert any(c[0] == "send_validating" for c in tg.calls)
    assert not any(c[0] == "send_validating" for c in dc.calls)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_router_routes_edit_and_final_by_message_reference_platform() -> None:
    tg = FakePlatformPort()
    dc = FakePlatformPort()
    router = PlatformRouter({Platform.TELEGRAM: tg, Platform.DISCORD: dc})
    jid = JobId("J" * 22)
    ref = MessageReference(platform=Platform.DISCORD, chat_id="9", message_id="7")

    await router.edit_progress(
        ref,
        ProgressView(
            job_id=jid,
            state="downloading",
            phase="downloading",
            percent=10,
            playlist_completed=None,
            playlist_total=None,
            current_entry_title=None,
            warning_codes=(),
        ),
    )
    await router.send_final(
        ref, FinalOutcomeView(job_id=jid, outcome="completed", message_key="outcome.completed")
    )
    assert any(c[0] == "edit_progress" for c in dc.calls)
    assert any(c[0] == "send_final" for c in dc.calls)
    assert not any(c[0] == "edit_progress" for c in tg.calls)
    assert not any(c[0] == "send_final" for c in tg.calls)
