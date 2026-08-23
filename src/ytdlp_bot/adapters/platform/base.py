"""Shared normalization helpers for platform adapters."""

from __future__ import annotations

from datetime import datetime

from ytdlp_bot.domain.commands import CommandRequest, parse_text_command
from ytdlp_bot.domain.enums import Platform, VideoFormat
from ytdlp_bot.domain.identity import Identity, MessageContext


def build_text_command_request(
    *,
    platform: Platform,
    request_id: str,
    user_id: str,
    chat_id: str,
    text: str,
    upload_limit_bytes: int,
    received_at: datetime,
    default_video_format: VideoFormat = VideoFormat.MOV,
    allowed_video_formats: tuple[VideoFormat, ...] = tuple(VideoFormat),
) -> CommandRequest:
    command, arguments = parse_text_command(
        text,
        default_video_format=default_video_format,
        allowed_video_formats=allowed_video_formats,
    )
    return CommandRequest(
        request_id=request_id,
        identity=Identity(platform=platform, user_id=user_id),
        context=MessageContext(
            platform=platform,
            chat_id=chat_id,
            response_target=chat_id,
            effective_upload_limit_bytes=upload_limit_bytes,
        ),
        command=command,
        arguments=arguments,
        received_at=received_at,
    )
