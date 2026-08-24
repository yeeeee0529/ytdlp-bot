"""Media worker process entrypoint (NDJSON protocol on stdin/stdout)."""

from __future__ import annotations

import collections
import contextlib
import json
import logging
import sys
import time
import traceback
from pathlib import Path

from ytdlp_bot.adapters.media.archive import build_artifact_display_name
from ytdlp_bot.adapters.media.ffmpeg_engine import ensure_local_input, probe_media
from ytdlp_bot.adapters.media.worker_protocol import WorkerRequestMessage, parse_ndjson_line
from ytdlp_bot.adapters.media.ytdlp_engine import (
    classify_ytdlp_error,
    options_for_request,
    progress_hook_to_event,
    run_ytdlp_download,
)
from ytdlp_bot.domain.enums import (
    AudioBitrate,
    FailureCode,
    MediaMode,
    VideoFormat,
    VideoQuality,
    WorkerPhase,
)
from ytdlp_bot.domain.format_policy import (
    media_extension_for_format,
    media_type_for_extension,
    media_type_for_format,
)


class _DebugTailBuffer(logging.Handler):
    """Bounded ring buffer of yt-dlp debug lines (incl. full ffmpeg stderr).

    Only DEBUG records are kept: yt-dlp writes the postprocessing traceback
    via logger.error (trouble), which would otherwise crowd out the ffmpeg
    stderr captured by write_debug (logger.debug).
    """

    def __init__(self, max_lines: int = 200) -> None:
        super().__init__(level=logging.DEBUG)
        self._lines: collections.deque[str] = collections.deque(maxlen=max_lines)

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno != logging.DEBUG:
            return
        self._lines.append(self.format(record))

    def snapshot(self, max_chars: int = 4000) -> str:
        text = "\n".join(self._lines)
        if len(text) > max_chars:
            return text[-max_chars:]
        return text


def _make_ytdlp_debug_logger() -> tuple[logging.Logger, _DebugTailBuffer]:
    """Logger that keeps yt-dlp verbose output (incl. ffmpeg stderr) for diagnostics.

    Lines are mirrored to our stderr as they arrive and retained in a bounded
    buffer; on failure the buffer tail is re-emitted so the supervisor sees the
    full ffmpeg error last.
    """
    tail = _DebugTailBuffer()
    logger = logging.getLogger("ytdlp_bot.worker.ytdlp_debug")
    logger.setLevel(logging.DEBUG)
    if not any(isinstance(h, logging.StreamHandler) for h in logger.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.addHandler(tail)
    logger.propagate = False
    return logger, tail


class WorkerCancelled(Exception):
    """Raised when the worker receives SIGTERM (graceful cancellation)."""


def _install_sigterm_handler() -> None:
    """Convert SIGTERM into a catchable exception for graceful cancellation."""
    import signal

    def _handler(signum: int, frame: object) -> None:
        del signum, frame
        raise WorkerCancelled()

    with contextlib.suppress(ValueError, OSError):
        signal.signal(signal.SIGTERM, _handler)


def _emit(
    event_type: str, sequence: int, job_id: str, phase: str | None = None, **payload: object
) -> None:
    msg = {
        "type": event_type,
        "sequence": sequence,
        "job_id": job_id,
        "phase": phase,
        "payload": payload,
    }
    sys.stdout.write(json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    """Read one WorkerRequest JSON line from stdin and process media."""
    _ = argv
    _install_sigterm_handler()
    current_phase = WorkerPhase.INSPECTING
    try:
        line = sys.stdin.readline()
        if not line:
            return 2
        data = parse_ndjson_line(line)
        req = WorkerRequestMessage.from_dict(data)
    except Exception as exc:
        sys.stderr.write(f"protocol error: {type(exc).__name__}\n")
        return 2

    seq = 0
    debug_tail: _DebugTailBuffer | None = None

    def emit(event_type: str, phase: str | None = None, **payload: object) -> None:
        nonlocal seq
        seq += 1
        _emit(event_type, seq, req.job_id, phase=phase, **payload)

    try:
        mode = MediaMode(req.mode)
        quality = VideoQuality(req.video_quality) if req.video_quality else None
        bitrate = AudioBitrate(req.audio_bitrate) if req.audio_bitrate else None
        video_format = VideoFormat(req.video_format) if req.video_format else VideoFormat.MOV
        workspace = Path(req.workspace_path)
        workspace.mkdir(parents=True, exist_ok=True)

        emit("phase_changed", phase=current_phase.value)
        current_phase = WorkerPhase.DOWNLOADING
        emit("phase_changed", phase=current_phase.value)

        debug_logger, debug_tail = _make_ytdlp_debug_logger()

        # Emit real download progress (bytes/speed/ETA) to the controller.
        # Throttled to ~1Hz so the NDJSON stream and DB edits stay bounded.
        last_progress_emit = 0.0

        def progress_hook(status: dict[str, object]) -> None:
            nonlocal last_progress_emit
            st = str(status.get("status") or "")
            if st not in {"downloading", "finished"}:
                return
            now = time.monotonic()
            if st == "downloading" and now - last_progress_emit < 1.0:
                return
            last_progress_emit = now
            payload = progress_hook_to_event(status, sequence=0)["payload"]
            emit("progress_changed", phase=WorkerPhase.DOWNLOADING.value, **payload)

        opts = options_for_request(
            mode=mode,
            quality=quality,
            bitrate=bitrate,
            video_format=video_format,
            workspace=str(workspace),
            proxy_url=req.proxy_url,
            network_attempts=req.network_attempts,
            cookie_file=req.cookie_file_path,
            debug_logger=debug_logger,
            progress_hooks=[progress_hook],
        )
        # Fixture mode for deterministic CI: YTDLP_BOT_FIXTURE_WORKER=1
        import os

        if os.environ.get("YTDLP_BOT_FIXTURE_WORKER") == "1":
            if mode is MediaMode.AUDIO:
                out = workspace / "audio.mp3"
                out.write_bytes(b"ID3" + b"\x00" * 64)
                media_type = "audio/mpeg"
                name = "audio.mp3"
            else:
                ext = media_extension_for_format(video_format)
                out = workspace / f"video.{ext}"
                out.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
                media_type = media_type_for_format(video_format).value
                name = f"video.{ext}"
        else:
            out, media_title = run_ytdlp_download(req.source_url, opts, workspace=workspace)
            current_phase = WorkerPhase.POST_PROCESSING
            emit("phase_changed", phase=current_phase.value)
            local = ensure_local_input(str(out), workspace_root=str(workspace))
            probe = probe_media(local)
            if mode is MediaMode.VIDEO and not probe.has_video and probe.has_audio:
                emit(
                    "worker_failed",
                    phase=WorkerPhase.POST_PROCESSING.value,
                    error_code="AUDIO_ONLY_SOURCE",
                )
                return 1
            ext = out.suffix.lstrip(".") or (
                "mp3" if mode is MediaMode.AUDIO else media_extension_for_format(video_format)
            )
            media_type = (
                "audio/mpeg"
                if mode is MediaMode.AUDIO
                else (media_type_for_extension(ext) or media_type_for_format(video_format)).value
            )
            # Prefer original title; fallback to on-disk name (title-based outtmpl).
            name = build_artifact_display_name(media_title, ext) if media_title else out.name

        emit("phase_changed", phase=WorkerPhase.POST_PROCESSING.value)
        emit(
            "artifact_candidate",
            phase=WorkerPhase.FINALIZING.value,
            path=str(out),
            display_name=name,
            media_type=media_type,
            byte_size=out.stat().st_size,
        )
        emit("worker_succeeded", phase=WorkerPhase.FINALIZING.value)
        return 0
    except WorkerCancelled:
        with contextlib.suppress(Exception):
            emit(
                "worker_cancelled",
                phase=current_phase.value,
            )
        return 0
    except Exception as exc:
        sys.stderr.write(f"worker failed: {type(exc).__name__}: {exc}\n")
        sys.stderr.write(traceback.format_exc())
        # 補上 yt-dlp verbose 尾部(含完整 ffmpeg stderr),
        # 讓營運者日誌能看到真正失敗原因。
        if debug_tail is not None:
            tail = debug_tail.snapshot()
            if tail.strip():
                sys.stderr.write("--- yt-dlp debug tail ---\n")
                sys.stderr.write(tail + "\n")
        error_code = FailureCode.INTERNAL_ERROR.value
        with contextlib.suppress(ImportError):
            from yt_dlp.utils import DownloadError  # type: ignore[import-untyped]

            if isinstance(exc, DownloadError):
                error_code = classify_ytdlp_error(str(exc))
        with contextlib.suppress(Exception):
            emit(
                "worker_failed",
                phase=current_phase.value,
                error_code=error_code,
            )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
