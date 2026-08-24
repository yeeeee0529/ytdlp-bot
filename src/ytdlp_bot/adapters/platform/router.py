"""Platform-neutral router dispatching each operation to the right adapter.

Fixes the single-platform bug where, with Telegram enabled, every Discord
job's acknowledge/progress/upload/final also went through the Telegram
adapter. All operations are routed by ``MessageContext.platform`` or
``MessageReference.platform`` instead of a fixed default adapter.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from ytdlp_bot.domain.commands import CommandResult
from ytdlp_bot.domain.enums import JobState, Platform, PlatformErrorCode, UploadOutcome
from ytdlp_bot.domain.identity import JobId, MessageContext, MessageReference
from ytdlp_bot.domain.progress import ArtifactDescriptor, FinalOutcomeView, ProgressView
from ytdlp_bot.ports.platforms import PlatformPort


@dataclass
class PlatformRouter:
    """Routes platform operations to the adapter matching the message platform."""

    adapters: dict[Platform, PlatformPort] = field(default_factory=dict)

    def __init__(self, adapters: Mapping[Platform, PlatformPort] | None = None) -> None:
        self.adapters = dict(adapters or {})
        if not self.adapters:
            raise ValueError("PlatformRouter requires at least one adapter")

    def _for_context(self, context: MessageContext) -> PlatformPort:
        adapter = self.adapters.get(context.platform)
        if adapter is not None:
            return adapter
        return next(iter(self.adapters.values()))

    def _for_reference(self, reference: MessageReference) -> PlatformPort:
        adapter = self.adapters.get(reference.platform)
        if adapter is not None:
            return adapter
        return next(iter(self.adapters.values()))

    async def acknowledge_job(
        self,
        context: MessageContext,
        job_id: JobId,
        initial_state: JobState,
    ) -> MessageReference:
        return await self._for_context(context).acknowledge_job(context, job_id, initial_state)

    async def send_validating(self, context: MessageContext) -> None:
        return await self._for_context(context).send_validating(context)

    async def edit_progress(
        self,
        message_reference: MessageReference,
        view: ProgressView,
    ) -> None:
        return await self._for_reference(message_reference).edit_progress(message_reference, view)

    async def upload_artifact(
        self,
        context: MessageContext,
        descriptor: ArtifactDescriptor,
    ) -> UploadOutcome:
        return await self._for_context(context).upload_artifact(context, descriptor)

    async def send_final(
        self,
        message_reference: MessageReference,
        view: FinalOutcomeView,
    ) -> None:
        return await self._for_reference(message_reference).send_final(message_reference, view)

    async def send_command_response(
        self,
        context: MessageContext,
        result: CommandResult,
    ) -> None:
        return await self._for_context(context).send_command_response(context, result)

    def classify_error(self, exception: BaseException) -> tuple[PlatformErrorCode, bool]:
        return next(iter(self.adapters.values())).classify_error(exception)
