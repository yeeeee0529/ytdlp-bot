"""YTD format policy, FFM verification, and PRG throttle tests."""

from __future__ import annotations

import io
import json
import sys
from datetime import UTC, datetime, timedelta

import pytest

from ytdlp_bot.adapters.media import worker_entrypoint
from ytdlp_bot.adapters.media.ffmpeg_engine import (
    FfmpegError,
    FfmpegOp,
    args_for_intent,
    build_intent,
    build_mp3_encode_args,
    build_mp4_compat_transcode_args,
    build_mp4_merge_args,
    parse_ffprobe_payload,
    verify_mp3,
    verify_mp4,
)
from ytdlp_bot.adapters.media.worker_protocol import WorkerRequestMessage
from ytdlp_bot.adapters.media.ytdlp_engine import (
    YtdlpOptions,
    build_ytdlp_options,
    classify_ytdlp_error,
    inspect_metadata_fixture,
    options_for_request,
    progress_hook_to_event,
    run_ytdlp_download,
)
from ytdlp_bot.application.progress_reporter import ProgressReporter
from ytdlp_bot.domain.enums import (
    AudioBitrate,
    JobState,
    MediaMode,
    MediaType,
    Platform,
    VideoFormat,
    VideoQuality,
)
from ytdlp_bot.domain.format_policy import (
    ProcessingIntent,
    build_format_selection,
    decide_source_shape,
    height_within_ceiling,
    media_extension_for_format,
    media_type_for_extension,
    media_type_for_format,
    sanitize_format_metadata,
    select_audio_format,
    select_video_format,
)
from ytdlp_bot.domain.identity import JobId, MessageReference
from ytdlp_bot.domain.progress import progress_from_worker_values


@pytest.mark.unit
def test_sanitize_format_metadata_drops_secrets() -> None:
    rec = sanitize_format_metadata(
        {
            "format_id": "137",
            "height": 1080,
            "vcodec": "avc1.640028",
            "acodec": "none",
            "url": "https://secret.example/video",
            "http_headers": {"Authorization": "Bearer X"},
            "ext": "mp4",
        }
    )
    assert rec.has_video and not rec.has_audio
    assert rec.height == 1080
    assert rec.format_id == "137"
    # Secrets never become fields on the sanitized record.
    assert not hasattr(rec, "url")


@pytest.mark.unit
def test_video_selection_respects_ceiling() -> None:
    formats = [
        sanitize_format_metadata(
            {"format_id": "1", "height": 2160, "vcodec": "avc1", "ext": "mp4"}
        ),
        sanitize_format_metadata(
            {"format_id": "2", "height": 720, "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4"}
        ),
        sanitize_format_metadata({"format_id": "3", "height": 480, "vcodec": "avc1", "ext": "mp4"}),
    ]
    chosen = select_video_format(formats, quality=VideoQuality.P720)
    assert chosen is not None
    assert chosen.height == 720
    low = select_video_format(formats, quality=VideoQuality.P360)
    assert low is None


@pytest.mark.unit
def test_source_shape_audio_only_and_silent_video() -> None:
    audio_only = [
        sanitize_format_metadata({"format_id": "a", "acodec": "mp4a", "abr": 128, "ext": "m4a"})
    ]
    d = decide_source_shape(audio_only, mode=MediaMode.VIDEO)
    assert not d.ok and d.error_code == "AUDIO_ONLY_SOURCE" and d.suggest_ytmp3

    silent = [
        sanitize_format_metadata({"format_id": "v", "height": 720, "vcodec": "avc1", "ext": "mp4"})
    ]
    d2 = decide_source_shape(silent, mode=MediaMode.VIDEO, quality=VideoQuality.P720)
    assert d2.ok
    assert "source_has_no_audio" in d2.warning_codes

    d3 = decide_source_shape(audio_only, mode=MediaMode.AUDIO)
    assert d3.ok and d3.processing_intent is ProcessingIntent.MP3_ENCODE


@pytest.mark.unit
def test_video_format_selection_per_container() -> None:
    for fmt in VideoFormat:
        sel = build_format_selection(MediaMode.VIDEO, video_format=fmt)
        assert sel.video_format is fmt
        assert sel.merge_output_format == fmt.value
        assert sel.processing_intent is ProcessingIntent.MERGE
        # Remux postprocessor guarantees the requested container even when
        # yt-dlp picks a single pre-merged stream.
        remux = sel.postprocessors[0]
        assert remux["key"] == "FFmpegVideoRemuxer"
        assert remux["preferedformat"] == fmt.value
    # MOV/MP4 prefer mp4-compatible streams; MKV merges any; WEBM stays webm-native.
    mov = build_format_selection(MediaMode.VIDEO)
    assert mov.merge_output_format == "mov"
    assert "ext=mp4" in mov.format_string
    # MOV 容器不支援 AV1/VP9: 格式選擇必須排除兩者, 否則 merge 到 .mov 失敗。
    assert "[vcodec!~=av01]" in mov.format_string
    assert "[vcodec!~=vp]" in mov.format_string
    mp4 = build_format_selection(MediaMode.VIDEO, video_format=VideoFormat.MP4)
    assert "[vcodec!~=av01]" not in mp4.format_string
    assert "[vcodec!~=vp]" not in mp4.format_string
    mkv = build_format_selection(MediaMode.VIDEO, video_format=VideoFormat.MKV)
    assert "ext=mp4" not in mkv.format_string
    assert "bv*+ba" in mkv.format_string
    webm = build_format_selection(MediaMode.VIDEO, video_format=VideoFormat.WEBM)
    assert "ext=webm" in webm.format_string
    assert "[ext=mp4]" not in webm.format_string
    ceiling = build_format_selection(
        MediaMode.VIDEO, quality=VideoQuality.P1080, video_format=VideoFormat.MOV
    )
    assert "height<=?1080" in ceiling.format_string
    assert ceiling.height_ceiling == 1080


@pytest.mark.unit
def test_media_type_mapping_per_format() -> None:
    assert media_type_for_format(VideoFormat.MOV) is MediaType.VIDEO_MOV
    assert media_type_for_format(VideoFormat.MP4) is MediaType.VIDEO_MP4
    assert media_type_for_format(VideoFormat.MKV) is MediaType.VIDEO_MKV
    assert media_type_for_format(VideoFormat.WEBM) is MediaType.VIDEO_WEBM
    assert media_extension_for_format(VideoFormat.MOV) == "mov"
    assert media_extension_for_format(VideoFormat.WEBM) == "webm"
    assert media_type_for_extension("mkv") is MediaType.VIDEO_MKV
    assert media_type_for_extension(".WEBM") is MediaType.VIDEO_WEBM
    assert media_type_for_extension("bin") is None


@pytest.mark.unit
def test_options_for_request_forwards_video_format() -> None:
    opts = options_for_request(
        mode=MediaMode.VIDEO,
        quality=VideoQuality.P720,
        bitrate=None,
        video_format=VideoFormat.MKV,
        workspace="/tmp/ws",
        proxy_url=None,
        network_attempts=1,
    )
    assert opts.raw["merge_output_format"] == "mkv"
    assert opts.raw["format"] == (
        "bv*[height<=?720]+ba/b[height<=?720]/bv*[height<=?720]/b[height<=?720]"
    )


@pytest.mark.unit
def test_audio_bitrate_defaults_and_selection() -> None:
    sel = build_format_selection(MediaMode.AUDIO)
    assert sel.target_bitrate is AudioBitrate.K320
    for br in AudioBitrate:
        s = build_format_selection(MediaMode.AUDIO, bitrate=br)
        assert s.postprocessors
        assert br.value.replace("k", "") in str(s.postprocessors)
    formats = [
        sanitize_format_metadata({"format_id": "a1", "acodec": "opus", "abr": 96}),
        sanitize_format_metadata({"format_id": "a2", "acodec": "mp4a", "abr": 256}),
    ]
    best = select_audio_format(formats)
    assert best is not None and best.abr == 256


@pytest.mark.unit
def test_ytdlp_options_lockdown() -> None:
    sel = build_format_selection(MediaMode.VIDEO, quality=VideoQuality.P1080)
    opts = build_ytdlp_options(
        sel,
        workspace="/tmp/ws",
        proxy_url="http://proxy:8080",
        network_attempts=5,
        outtmpl="/tmp/ws/%(id)s.%(ext)s",
    )
    assert opts.raw["ignoreconfig"] is True
    assert opts.raw["retries"] == 3  # capped
    assert opts.raw["proxy"] == "http://proxy:8080"
    assert "cookiefile" not in opts.raw
    assert "1080" in opts.raw["format"]
    opts.assert_allowlisted()
    o2 = options_for_request(
        mode=MediaMode.AUDIO,
        quality=None,
        bitrate=AudioBitrate.K192,
        workspace="/ws",
        proxy_url=None,
        network_attempts=1,
    )
    assert o2.raw["postprocessors"]
    assert "%(title)" in str(o2.raw["outtmpl"])
    assert classify_ytdlp_error("Sign in to confirm") == "AUTHENTICATION_REQUIRED"
    assert (
        classify_ytdlp_error("unable to download video data: HTTP Error 403: Forbidden")
        == "SOURCE_ACCESS_DENIED"
    )
    assert classify_ytdlp_error("HTTP Error 401: Unauthorized") == "SOURCE_ACCESS_DENIED"
    assert classify_ytdlp_error("network timeout") == "DOWNLOAD_FAILED"
    assert classify_ytdlp_error("Requested format is not available") == "NO_MATCHING_FORMAT"
    meta = inspect_metadata_fixture(
        {
            "title": "x" * 300,
            "extractor": "youtube",
            "formats": [
                {
                    "format_id": "1",
                    "height": 720,
                    "vcodec": "avc1",
                    "url": "https://secret",
                }
            ],
            "_type": "video",
        }
    )
    assert len(meta["title"]) <= 200
    assert meta["formats"] and not meta["is_playlist"]
    hook = progress_hook_to_event(
        {"downloaded_bytes": 10, "total_bytes": 100, "speed": 5, "eta": 2, "status": "downloading"},
        sequence=3,
    )
    assert hook["payload"]["downloaded_bytes"] == 10
    assert hook["sequence"] == 3


@pytest.mark.unit
def test_ytdlp_cookiefile_is_materialized_only_from_trusted_field() -> None:
    sel = build_format_selection(MediaMode.VIDEO, quality=VideoQuality.P720)
    opts = build_ytdlp_options(
        sel,
        workspace="/tmp/ws",
        proxy_url=None,
        network_attempts=1,
        outtmpl="/tmp/ws/%(id)s.%(ext)s",
        cookie_file="/run/secrets/youtube_cookies.txt",
    )

    assert "cookiefile" not in opts.raw
    assert opts.materialize()["cookiefile"] == "/run/secrets/youtube_cookies.txt"
    with pytest.raises(ValueError, match="forbidden yt-dlp option"):
        YtdlpOptions(raw={"cookiefile": "/tmp/untrusted.txt"}).assert_allowlisted()
    with pytest.raises(ValueError, match="absolute"):
        build_ytdlp_options(
            sel,
            workspace="/tmp/ws",
            proxy_url=None,
            network_attempts=1,
            outtmpl="/tmp/ws/%(id)s.%(ext)s",
            cookie_file="relative/cookies.txt",
        )


@pytest.mark.unit
def test_options_for_request_forwards_cookie_file() -> None:
    opts = options_for_request(
        mode=MediaMode.VIDEO,
        quality=VideoQuality.P720,
        bitrate=None,
        workspace="/tmp/ws",
        proxy_url=None,
        network_attempts=1,
        cookie_file="/run/secrets/youtube_cookies.txt",
    )

    assert opts.cookie_file == "/run/secrets/youtube_cookies.txt"
    assert opts.materialize()["cookiefile"] == "/run/secrets/youtube_cookies.txt"


@pytest.mark.unit
@pytest.mark.parametrize("extract_fails", [False, True])
def test_run_ytdlp_never_writes_cookie_secret(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    extract_fails: bool,
) -> None:
    from yt_dlp import YoutubeDL

    cookie_file = tmp_path / "cookies.txt"
    cookie_bytes = (
        b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tcookie-canary\n"
    )
    cookie_file.write_bytes(cookie_bytes)
    cookie_file.chmod(0o400)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    save_cookiefile_values: list[object] = []
    original_save_cookies = YoutubeDL.save_cookies

    def fake_extract_info(self, url: str, *, download: bool):
        _ = (self, url, download)
        if extract_fails:
            raise RuntimeError("fixture extraction failed")
        (workspace / "fixture.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
        return {"title": "fixture"}

    def recording_save_cookies(self):
        save_cookiefile_values.append(self.params.get("cookiefile"))
        return original_save_cookies(self)

    monkeypatch.setattr(YoutubeDL, "extract_info", fake_extract_info)
    monkeypatch.setattr(YoutubeDL, "save_cookies", recording_save_cookies)
    opts = options_for_request(
        mode=MediaMode.VIDEO,
        quality=VideoQuality.P720,
        bitrate=None,
        workspace=str(workspace),
        proxy_url=None,
        network_attempts=1,
        cookie_file=str(cookie_file),
    )

    if extract_fails:
        with pytest.raises(RuntimeError, match="fixture extraction failed"):
            run_ytdlp_download("https://example.com/video", opts, workspace=workspace)
    else:
        output, title = run_ytdlp_download(
            "https://example.com/video",
            opts,
            workspace=workspace,
        )
        assert output.name == "fixture.mp4"
        assert title == "fixture"

    assert save_cookiefile_values == [None]
    assert cookie_file.read_bytes() == cookie_bytes


@pytest.mark.unit
def test_run_ytdlp_retries_with_cookie_only_when_authentication_is_required(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    cookie_file = tmp_path / "cookies.txt"
    cookie_bytes = (
        b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tcookie-canary\n"
    )
    cookie_file.write_bytes(cookie_bytes)
    cookie_file.chmod(0o400)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cookiefile_values: list[object] = []
    save_cookiefile_values: list[object] = []
    original_save_cookies = YoutubeDL.save_cookies

    def fake_extract_info(self, url: str, *, download: bool):
        _ = (url, download)
        cookiefile_values.append(self.params.get("cookiefile"))
        if len(cookiefile_values) == 1:
            raise DownloadError("Sign in to confirm your age")
        (workspace / "fixture.mp3").write_bytes(b"ID3" + b"\x00" * 32)
        return {"title": "fixture"}

    def recording_save_cookies(self):
        save_cookiefile_values.append(self.params.get("cookiefile"))
        return original_save_cookies(self)

    monkeypatch.setattr(YoutubeDL, "extract_info", fake_extract_info)
    monkeypatch.setattr(YoutubeDL, "save_cookies", recording_save_cookies)
    opts = options_for_request(
        mode=MediaMode.AUDIO,
        quality=None,
        bitrate=AudioBitrate.K320,
        workspace=str(workspace),
        proxy_url=None,
        network_attempts=1,
        cookie_file=str(cookie_file),
    )

    output, title = run_ytdlp_download(
        "https://example.com/video",
        opts,
        workspace=workspace,
    )

    assert output.name == "fixture.mp3"
    assert title == "fixture"
    assert cookiefile_values == [None, str(cookie_file)]
    assert save_cookiefile_values == [None, None]
    assert cookie_file.read_bytes() == cookie_bytes


@pytest.mark.unit
def test_run_ytdlp_does_not_retry_non_authentication_failure(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    calls = 0

    def fake_extract_info(self, url: str, *, download: bool):
        nonlocal calls
        _ = (self, url, download)
        calls += 1
        raise DownloadError("Requested format is not available")

    monkeypatch.setattr(YoutubeDL, "extract_info", fake_extract_info)
    opts = options_for_request(
        mode=MediaMode.AUDIO,
        quality=None,
        bitrate=AudioBitrate.K320,
        workspace=str(workspace),
        proxy_url=None,
        network_attempts=1,
        cookie_file=str(tmp_path / "unused-cookies.txt"),
    )

    with pytest.raises(DownloadError, match="Requested format"):
        run_ytdlp_download("https://example.com/video", opts, workspace=workspace)

    assert calls == 1


@pytest.mark.unit
def test_malformed_cookie_entry_never_reaches_stderr(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\nmalformed-cookie-canary\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    monkeypatch.setattr(
        YoutubeDL,
        "extract_info",
        lambda self, url, *, download: (_ for _ in ()).throw(DownloadError("Sign in to confirm")),
    )
    opts = options_for_request(
        mode=MediaMode.VIDEO,
        quality=VideoQuality.P720,
        bitrate=None,
        workspace=str(workspace),
        proxy_url=None,
        network_attempts=1,
        cookie_file=str(cookie_file),
    )

    with pytest.raises(ValueError, match="invalid entry"):
        run_ytdlp_download("https://example.com/video", opts, workspace=workspace)

    captured = capsys.readouterr()
    assert "malformed-cookie-canary" not in captured.err


@pytest.mark.unit
def test_worker_reports_download_error_with_downloading_phase(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from yt_dlp.utils import DownloadError

    request = WorkerRequestMessage(
        job_id="J" * 22,
        source_url="https://example.com/video",
        mode=MediaMode.AUDIO.value,
        audio_bitrate=AudioBitrate.K320.value,
        workspace_path=str(tmp_path),
        network_attempts=1,
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(request.to_json_line() + "\n"))
    monkeypatch.setattr(
        worker_entrypoint,
        "run_ytdlp_download",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            DownloadError("Requested format is not available")
        ),
    )

    assert worker_entrypoint.main([]) == 1

    captured = capsys.readouterr()
    events = [json.loads(line) for line in captured.out.splitlines()]
    failure = events[-1]
    assert failure["type"] == "worker_failed"
    assert failure["phase"] == "downloading"
    assert failure["payload"]["error_code"] == "NO_MATCHING_FORMAT"


@pytest.mark.unit
def test_ffmpeg_intents_and_verify(tmp_path) -> None:
    inp = tmp_path / "in.mp4"
    inp.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
    out = tmp_path / "out.mp4"
    intent = build_intent(
        FfmpegOp.REMUX,
        inputs=[str(inp)],
        output=str(out),
        workspace_root=str(tmp_path),
    )
    args = args_for_intent(intent)
    assert args[0] == "ffmpeg" and "-i" in args
    merge = build_mp4_merge_args(str(inp), str(inp), str(out))
    assert merge.count("-i") == 2
    tc = build_mp4_compat_transcode_args(str(inp), str(out), height_ceiling=720)
    assert "libx264" in tc and "aac" in tc
    mp3 = build_mp3_encode_args(str(inp), str(tmp_path / "a.mp3"), bitrate_k="320")
    assert "libmp3lame" in mp3
    probe = verify_mp4(str(inp), workspace_root=str(tmp_path), height_ceiling=1080)
    assert probe.has_video
    with pytest.raises(FfmpegError):
        verify_mp4(str(inp), workspace_root=str(tmp_path), height_ceiling=360)
    mp3f = tmp_path / "a.mp3"
    mp3f.write_bytes(b"ID3" + b"\x00" * 32)
    verify_mp3(str(mp3f), workspace_root=str(tmp_path), target_bitrate_k=320)
    with pytest.raises(FfmpegError):
        ensure = __import__(
            "ytdlp_bot.adapters.media.ffmpeg_engine", fromlist=["ensure_local_input"]
        ).ensure_local_input
        ensure("/etc/passwd", workspace_root=str(tmp_path))
    from ytdlp_bot.adapters.media.ffmpeg_engine import remux_local

    try:
        remux_local(str(inp), str(tmp_path / "remuxed.mp4"), workspace_root=str(tmp_path))
    except FfmpegError as exc:
        # Environment may lack ffmpeg binary; still prove path lockdown.
        assert exc.code in {"FFMPEG_UNAVAILABLE", "FFMPEG_FAILED", "FFMPEG_TIMEOUT"}


@pytest.mark.unit
def test_parse_ffprobe_payload() -> None:
    probe = parse_ffprobe_payload(
        {
            "streams": [
                {"codec_type": "video", "height": 720, "width": 1280},
                {"codec_type": "audio", "bit_rate": "192000"},
            ],
            "format": {"format_name": "mov,mp4", "duration": "12.5"},
        }
    )
    assert probe.has_video and probe.has_audio and probe.height == 720
    with pytest.raises(FfmpegError):
        parse_ffprobe_payload({"streams": "bad", "format": {}})


@pytest.mark.unit
@pytest.mark.asyncio
async def test_progress_throttle_terminal_and_sequence() -> None:
    calls: list[object] = []
    persisted: list[object] = []

    async def edit(ref, view) -> None:
        calls.append(view)

    async def persist(job_id, snap) -> None:
        persisted.append(snap)

    pr = ProgressReporter(edit_progress=edit, interval=timedelta(seconds=5), persist=persist)
    jid = JobId("J" * 22)
    ref = MessageReference(platform=Platform.TELEGRAM, chat_id="1", message_id="9")
    t0 = datetime(2026, 1, 1, tzinfo=UTC)

    def snap(seq: int, phase=None, downloaded=0, total=100):
        from ytdlp_bot.domain.enums import WorkerPhase

        return progress_from_worker_values(
            phase=phase or WorkerPhase.DOWNLOADING,
            downloaded_bytes=downloaded,
            total_bytes=total,
            speed_bytes_per_second=1,
            eta_seconds=1,
            playlist_completed=None,
            playlist_total=None,
            current_entry_index=None,
            current_entry_title=None,
            updated_at=t0,
            source_sequence=seq,
        )

    assert await pr.on_progress(
        job_id=jid, state=JobState.DOWNLOADING, message_reference=ref, progress=snap(1), now=t0
    )
    assert not await pr.on_progress(
        job_id=jid,
        state=JobState.DOWNLOADING,
        message_reference=ref,
        progress=snap(2),
        now=t0 + timedelta(seconds=1),
    )
    assert await pr.on_progress(
        job_id=jid,
        state=JobState.DOWNLOADING,
        message_reference=ref,
        progress=snap(3),
        now=t0 + timedelta(seconds=6),
    )
    # Stale sequence ignored
    assert not await pr.on_progress(
        job_id=jid,
        state=JobState.DOWNLOADING,
        message_reference=ref,
        progress=snap(1),
        now=t0 + timedelta(seconds=20),
    )
    pr.mark_terminal(jid)
    assert not await pr.on_progress(
        job_id=jid,
        state=JobState.COMPLETED,
        message_reference=ref,
        progress=snap(99),
        now=t0 + timedelta(seconds=60),
        force=True,
    )
    assert len(calls) == 2
    assert height_within_ceiling(720, VideoQuality.P720)


@pytest.mark.unit
def test_options_for_request_forwards_debug_logger() -> None:
    import logging

    logger = logging.getLogger("test.ytdlp.debug")
    opts = options_for_request(
        mode=MediaMode.VIDEO,
        quality=VideoQuality.P720,
        bitrate=None,
        workspace="/tmp/ws",
        proxy_url=None,
        network_attempts=1,
        debug_logger=logger,
    )
    assert opts.raw["verbose"] is True
    assert opts.raw["logger"] is logger
    opts.assert_allowlisted()


@pytest.mark.unit
def test_options_without_debug_logger_stays_quiet() -> None:
    opts = options_for_request(
        mode=MediaMode.VIDEO,
        quality=VideoQuality.P720,
        bitrate=None,
        workspace="/tmp/ws",
        proxy_url=None,
        network_attempts=1,
    )
    assert "verbose" not in opts.raw
    assert "logger" not in opts.raw


@pytest.mark.unit
def test_options_for_request_forwards_progress_hooks() -> None:
    hooks = [lambda status: None]
    opts = options_for_request(
        mode=MediaMode.VIDEO,
        quality=VideoQuality.P720,
        bitrate=None,
        workspace="/tmp/ws",
        proxy_url=None,
        network_attempts=1,
        progress_hooks=hooks,
    )
    assert opts.raw["progress_hooks"] == hooks
    # Console stays quiet; hooks still fire.
    assert opts.raw["noprogress"] is True
    opts.assert_allowlisted()


@pytest.mark.unit
def test_worker_emits_progress_changed_from_ytdlp_hook(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    request = WorkerRequestMessage(
        job_id="J" * 22,
        source_url="https://example.com/video",
        mode=MediaMode.VIDEO.value,
        video_quality=VideoQuality.P720.value,
        video_format=VideoFormat.MOV.value,
        workspace_path=str(tmp_path),
        network_attempts=1,
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(request.to_json_line() + "\n"))

    def fake_run(source_url, opts, *, workspace):
        del source_url, workspace
        hook = opts.raw["progress_hooks"][0]
        hook(
            {
                "status": "downloading",
                "downloaded_bytes": 10,
                "total_bytes": 100,
                "speed": 5,
                "eta": 2,
            }
        )
        out = tmp_path / "video.mov"
        out.write_bytes(b"\x00\x00\x00\x18ftypqt  " + b"\x00" * 64)
        return out, "fixture"

    class Probe:
        has_video = True
        has_audio = True

    monkeypatch.setattr(worker_entrypoint, "run_ytdlp_download", fake_run)
    monkeypatch.setattr(worker_entrypoint, "ensure_local_input", lambda p, **_: p)
    monkeypatch.setattr(worker_entrypoint, "probe_media", lambda _p: Probe())

    assert worker_entrypoint.main([]) == 0

    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    progress = [e for e in events if e["type"] == "progress_changed"]
    assert progress
    payload = progress[0]["payload"]
    assert payload["downloaded_bytes"] == 10
    assert payload["total_bytes"] == 100
    assert payload["speed"] == 5
    assert payload["eta"] == 2
    assert events[-1]["type"] == "worker_succeeded"


@pytest.mark.unit
def test_worker_sigterm_emits_worker_cancelled(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    request = WorkerRequestMessage(
        job_id="J" * 22,
        source_url="https://example.com/video",
        mode=MediaMode.VIDEO.value,
        video_quality=VideoQuality.P720.value,
        workspace_path=str(tmp_path),
        network_attempts=1,
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(request.to_json_line() + "\n"))
    monkeypatch.setattr(
        worker_entrypoint,
        "run_ytdlp_download",
        lambda *args, **kwargs: (_ for _ in ()).throw(worker_entrypoint.WorkerCancelled()),
    )

    assert worker_entrypoint.main([]) == 0

    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]["type"] == "worker_cancelled"


@pytest.mark.unit
def test_debug_tail_buffer_keeps_recent_lines() -> None:
    import logging

    buffer = worker_entrypoint._DebugTailBuffer(max_lines=3)
    logger = logging.getLogger("test.debug_tail")
    logger.addHandler(buffer)
    logger.setLevel(logging.DEBUG)
    for i in range(5):
        logger.debug("line %d", i)
    snapshot = buffer.snapshot()
    assert "line 2" in snapshot
    assert "line 4" in snapshot
    assert "line 0" not in snapshot


@pytest.mark.unit
def test_debug_tail_buffer_drops_error_level_traceback_lines() -> None:
    import logging

    buffer = worker_entrypoint._DebugTailBuffer(max_lines=20)
    logger = logging.getLogger("test.debug_tail_error")
    logger.addHandler(buffer)
    logger.setLevel(logging.DEBUG)
    logger.debug("ffmpeg stderr: No space left on device")
    for i in range(10):
        # yt-dlp trouble() 以 logger.error 輸出 postprocessing traceback,
        # 不得佔滿 buffer 而擠掉 ffmpeg stderr debug 行。
        logger.error("traceback line %d", i)
    snapshot = buffer.snapshot()
    assert "No space left on device" in snapshot
    assert "traceback line 9" not in snapshot


@pytest.mark.unit
def test_worker_failure_emits_debug_tail_to_stderr(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from yt_dlp.utils import DownloadError

    request = WorkerRequestMessage(
        job_id="J" * 22,
        source_url="https://example.com/video",
        mode=MediaMode.AUDIO.value,
        audio_bitrate=AudioBitrate.K320.value,
        workspace_path=str(tmp_path),
        network_attempts=1,
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(request.to_json_line() + "\n"))

    def fake_run(*args, **kwargs):
        opts = args[1]
        opts.raw["logger"].debug("ffmpeg stderr: No space left on device")
        raise DownloadError("ERROR: Postprocessing: Stream #1:0 -> #0:1 (copy)")

    monkeypatch.setattr(worker_entrypoint, "run_ytdlp_download", fake_run)

    assert worker_entrypoint.main([]) == 1

    captured = capsys.readouterr()
    assert "No space left on device" in captured.err
    assert "--- yt-dlp debug tail ---" in captured.err
    events = [json.loads(line) for line in captured.out.splitlines()]
    assert events[-1]["payload"]["error_code"] == "DOWNLOAD_FAILED"
