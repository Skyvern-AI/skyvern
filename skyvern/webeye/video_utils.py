from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog

from skyvern.config import settings

LOG = structlog.get_logger()

FFMPEG_BINARY = "ffmpeg"
FFPROBE_BINARY = "ffprobe"
FFMPEG_REMUX_TIMEOUT_SECONDS = 30
FFPROBE_TIMEOUT_SECONDS = 15
# Clips are re-encoded (libx264), not stream-copied; size the timeout like the full-recording
# compression since a clip is a subset of what already compresses within that budget.
FFMPEG_CUT_TIMEOUT_SECONDS = 300


@dataclass(frozen=True)
class PreparedRecordingUpload:
    path: str
    file_extension: str


def _read_file(src_path: str) -> bytes:
    with open(src_path, "rb") as f:
        return f.read()


def _read_files(paths: Sequence[Path]) -> tuple[bytes, ...]:
    return tuple(_read_file(str(path)) for path in paths)


def _local_input_args(input_format: str | None) -> list[str]:
    args = ["-protocol_whitelist", "file"]
    if input_format is not None:
        args += ["-f", input_format]
    return args


async def _kill_and_wait_for_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    # An interrupted read can leave a pipe paused. Drain it so the subprocess transport can close.
    await proc.communicate()


async def _run_ffmpeg_to_temp(
    src_path: str,
    *,
    suffix: str,
    output_args: list[str],
    timeout_seconds: float,
    operation: str,
    input_args: list[str] | None = None,
    output_dir: str | None = None,
    communicate_timing: AbstractContextManager[object] | None = None,
) -> str | None:
    # ``output_dir`` places the temp output on a chosen filesystem so a caller can later swap it in
    # with an atomic ``os.replace`` (same mount); ``None`` keeps the default system temp location.
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False, dir=output_dir) as dst_tmp:
        dst_path = dst_tmp.name

    keep_output = False
    try:
        try:
            proc = await asyncio.create_subprocess_exec(
                FFMPEG_BINARY,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                *(input_args or []),
                "-i",
                src_path,
                *output_args,
                dst_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception:
            LOG.warning("ffmpeg subprocess failed to start", operation=operation, src=src_path, exc_info=True)
            return None

        try:
            with communicate_timing if communicate_timing is not None else nullcontext():
                _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        except asyncio.CancelledError:
            await _kill_and_wait_for_process(proc)
            LOG.warning("ffmpeg subprocess cancelled", operation=operation, src=src_path)
            raise
        except TimeoutError:
            await _kill_and_wait_for_process(proc)
            LOG.warning(
                "ffmpeg subprocess timed out", operation=operation, src=src_path, timeout_seconds=timeout_seconds
            )
            return None

        if proc.returncode != 0 or not os.path.exists(dst_path) or os.path.getsize(dst_path) == 0:
            LOG.warning(
                "ffmpeg subprocess failed",
                operation=operation,
                src=src_path,
                returncode=proc.returncode,
                stderr=stderr.decode(errors="replace")[:500] if stderr else "",
            )
            return None

        keep_output = True
        return dst_path
    finally:
        if not keep_output and os.path.exists(dst_path):
            try:
                os.unlink(dst_path)
            except OSError:
                LOG.debug("failed to cleanup ffmpeg temp output", path=dst_path, exc_info=True)


async def _compress_recording_to_mp4(src_path: str) -> str | None:
    output_args = [
        "-map",
        "0:v:0",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        settings.VIDEO_COMPRESSION_PRESET,
        "-crf",
        str(settings.VIDEO_COMPRESSION_CRF),
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
    ]
    dst_path = await _run_ffmpeg_to_temp(
        src_path,
        suffix=".mp4",
        output_args=output_args,
        timeout_seconds=settings.VIDEO_COMPRESSION_TIMEOUT_SECONDS,
        operation="ffmpeg recording mp4 compression",
    )
    if dst_path is None:
        return None

    try:
        src_size = os.path.getsize(src_path)
        dst_size = os.path.getsize(dst_path)
        LOG.info(
            "Compressed recording to mp4",
            src=src_path,
            original_size_bytes=src_size,
            compressed_size_bytes=dst_size,
            compression_ratio=round(dst_size / src_size, 4) if src_size > 0 else None,
        )
    except OSError:
        LOG.debug("failed to calculate recording compression ratio", src=src_path, dst=dst_path, exc_info=True)
    return dst_path


async def _remux_webm(src_path: str) -> str | None:
    output_args = [
        "-c",
        "copy",
        "-cues_to_front",
        "1",
        "-reserve_index_space",
        "200k",
    ]
    return await _run_ffmpeg_to_temp(
        src_path,
        suffix=".webm",
        output_args=output_args,
        timeout_seconds=FFMPEG_REMUX_TIMEOUT_SECONDS,
        operation="ffmpeg webm remux",
    )


async def remux_mp4_faststart(
    src_path: str, *, input_format: str | None = None, timeout_seconds: float | None = None
) -> str | None:
    """Stream-copy an MP4 into a non-fragmented, faststart (front-``moov``) layout.

    Fragmented MP4s (``empty_moov`` + ``moof`` fragments, no ``sidx``) carry a
    zero-duration init ``moov`` and no seek index, so a native ``<video>`` must
    download and demux the whole file to read a duration or seek; a ``-c copy``
    remux rewrites one front ``moov`` with real sample tables and duration. The
    temp output is created beside the source so the caller can swap it in with an
    atomic ``os.replace`` on the same mount. Returns a temp path, or ``None`` if
    ffmpeg is missing or the remux fails. ``input_format`` pins the demuxer and
    local-file-only protocols for a source whose bytes are not trusted.
    """
    if shutil.which(FFMPEG_BINARY) is None:
        LOG.warning("ffmpeg binary not found on PATH, skipping mp4 faststart remux", src=src_path)
        return None
    return await _run_ffmpeg_to_temp(
        src_path,
        suffix=".mp4",
        output_args=["-c", "copy", "-movflags", "+faststart"],
        timeout_seconds=timeout_seconds or FFMPEG_REMUX_TIMEOUT_SECONDS,
        operation="ffmpeg mp4 faststart remux",
        input_args=_local_input_args(input_format) if input_format is not None else None,
        output_dir=os.path.dirname(src_path) or None,
    )


async def _prepare_recording_upload(src_path: str) -> PreparedRecordingUpload | None:
    if shutil.which(FFMPEG_BINARY) is None:
        LOG.warning("ffmpeg binary not found on PATH, returning raw recording", src=src_path)
        return None

    if settings.VIDEO_COMPRESSION_ENABLED:
        compressed_path = await _compress_recording_to_mp4(src_path)
        if compressed_path is not None:
            return PreparedRecordingUpload(path=compressed_path, file_extension="mp4")

        LOG.warning("ffmpeg mp4 compression failed, falling back to stream-copy webm remux", src=src_path)

    remuxed_path = await _remux_webm(src_path)
    if remuxed_path is None:
        LOG.warning("ffmpeg webm remux failed, returning raw webm", src=src_path)
        return None
    return PreparedRecordingUpload(path=remuxed_path, file_extension="webm")


@asynccontextmanager
async def prepare_recording_for_upload(src_path: str) -> AsyncIterator[PreparedRecordingUpload]:
    """Yield the best available recording path for upload."""
    if not os.path.exists(src_path):
        raise FileNotFoundError(src_path)

    source_extension = os.path.splitext(src_path)[1].lstrip(".").lower() or "webm"
    prepared = None if source_extension == "mp4" else await _prepare_recording_upload(src_path)
    upload = prepared or PreparedRecordingUpload(path=src_path, file_extension=source_extension)
    try:
        yield upload
    finally:
        if prepared and os.path.exists(prepared.path):
            try:
                os.unlink(prepared.path)
            except OSError:
                LOG.debug("failed to cleanup prepared recording temp output", path=prepared.path, exc_info=True)


@asynccontextmanager
async def prepare_webm_for_upload(src_path: str) -> AsyncIterator[str]:
    """Yield a finalized WebM path for compatibility with existing callers."""
    if not os.path.exists(src_path):
        raise FileNotFoundError(src_path)

    remuxed_path = None
    if shutil.which(FFMPEG_BINARY) is not None:
        remuxed_path = await _remux_webm(src_path)
    try:
        yield remuxed_path or src_path
    finally:
        if remuxed_path and os.path.exists(remuxed_path):
            try:
                os.unlink(remuxed_path)
            except OSError:
                LOG.debug("failed to cleanup prepared webm temp output", path=remuxed_path, exc_info=True)


async def finalize_webm(src_path: str) -> bytes:
    """Return finalized, upload-ready WebM recording bytes.

    Browser recordings can end up with an unfinalized Matroska container when
    ``browser_context.close()`` is killed mid-shutdown (close timeout, OOM,
    pod eviction). The file is left with an "unknown size" Segment, no
    ``Duration`` element, and no ``Cues`` index — so players show no end
    timestamp and can't seek.

    This path intentionally stays WebM because some artifact rows are allocated
    before the final bytes are available. Browser-session S3 uploads use
    ``prepare_recording_for_upload`` and can switch to MP4 dynamically.
    """
    async with prepare_webm_for_upload(src_path) as upload_path:
        return await asyncio.to_thread(_read_file, upload_path)


async def probe_media_duration_seconds(src_path: str, *, input_format: str | None = None) -> float | None:
    """Return the media duration in seconds via ffprobe, or None if unavailable.

    Used to anchor a session recording on the wall-clock timeline: a recording that
    finished at close time T spans ``[T - duration, T]``, which is how per-run clips
    are located within it.
    """
    if not os.path.exists(src_path):
        return None
    if shutil.which(FFPROBE_BINARY) is None:
        LOG.warning("ffprobe binary not found on PATH", src=src_path)
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            FFPROBE_BINARY,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            *_local_input_args(input_format),
            src_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception:
        LOG.warning("ffprobe failed to start", src=src_path, exc_info=True)
        return None
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=FFPROBE_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        await _kill_and_wait_for_process(proc)
        LOG.warning("ffprobe cancelled", src=src_path)
        raise
    except asyncio.TimeoutError:
        await _kill_and_wait_for_process(proc)
        LOG.warning("ffprobe timed out", src=src_path, timeout_seconds=FFPROBE_TIMEOUT_SECONDS)
        return None
    if proc.returncode != 0:
        return None
    try:
        duration = float(stdout.decode(errors="replace").strip())
    except ValueError:
        return None
    return duration if duration > 0 else None


async def probe_video_packet_duration_seconds(src_path: str, *, input_format: str | None = None) -> float | None:
    """Derive duration from video packet timestamps when a container has no Duration field."""
    if not os.path.exists(src_path):
        return None
    if shutil.which(FFPROBE_BINARY) is None:
        LOG.warning("ffprobe binary not found on PATH", src=src_path)
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            FFPROBE_BINARY,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "packet=pts_time,duration_time",
            "-of",
            "csv=p=0",
            *_local_input_args(input_format),
            src_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception:
        LOG.warning("ffprobe packet scan failed to start", src=src_path, exc_info=True)
        return None
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=FFPROBE_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        await _kill_and_wait_for_process(proc)
        LOG.warning("ffprobe packet scan cancelled", src=src_path)
        raise
    except asyncio.TimeoutError:
        await _kill_and_wait_for_process(proc)
        LOG.warning("ffprobe packet scan timed out", src=src_path, timeout_seconds=FFPROBE_TIMEOUT_SECONDS)
        return None
    if proc.returncode != 0:
        return None

    latest_packet_end = 0.0
    for raw_line in stdout.decode(errors="replace").splitlines():
        values = raw_line.split(",")
        try:
            pts_seconds = float(values[0])
        except (IndexError, ValueError):
            continue
        try:
            packet_duration_seconds = max(0.0, float(values[1]))
        except (IndexError, ValueError):
            packet_duration_seconds = 0.0
        latest_packet_end = max(latest_packet_end, pts_seconds + packet_duration_seconds)
    return latest_packet_end if latest_packet_end > 0 else None


async def extract_video_frames_jpeg(
    src_path: str,
    *,
    frames_per_second: int,
    max_duration_seconds: float,
    input_format: str | None = None,
) -> tuple[bytes, ...]:
    """Decode a bounded video timeline in one ffmpeg process."""
    if not os.path.exists(src_path):
        raise FileNotFoundError(src_path)
    if shutil.which(FFMPEG_BINARY) is None:
        LOG.warning("ffmpeg binary not found on PATH; skipping video frame extraction", src=src_path)
        return ()

    frame_dir = tempfile.mkdtemp(prefix="skyvern-video-frames-")
    output_pattern = os.path.join(frame_dir, "frame-%06d.jpg")
    try:
        try:
            proc = await asyncio.create_subprocess_exec(
                FFMPEG_BINARY,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                *_local_input_args(input_format),
                "-i",
                src_path,
                "-t",
                f"{max_duration_seconds:.3f}",
                "-map",
                "0:v:0",
                "-vf",
                (
                    f"fps={frames_per_second}:round=up,"
                    "scale=768:768:force_original_aspect_ratio=decrease,format=yuvj420p"
                ),
                "-q:v",
                "5",
                output_pattern,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception:
            LOG.warning("ffmpeg bulk frame extraction failed to start", src=src_path, exc_info=True)
            return ()
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=FFMPEG_CUT_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            await _kill_and_wait_for_process(proc)
            raise
        except TimeoutError:
            await _kill_and_wait_for_process(proc)
            LOG.warning("ffmpeg bulk frame extraction timed out", src=src_path)
            return ()
        if proc.returncode != 0:
            LOG.warning(
                "ffmpeg bulk frame extraction failed",
                src=src_path,
                returncode=proc.returncode,
                stderr=stderr.decode(errors="replace")[:500] if stderr else "",
            )
            return ()
        paths = sorted(Path(frame_dir).glob("frame-*.jpg"))
        return await asyncio.to_thread(_read_files, paths)
    finally:
        await asyncio.to_thread(shutil.rmtree, frame_dir, ignore_errors=True)


@asynccontextmanager
async def cut_recording_segment(
    src_path: str,
    *,
    start_seconds: float,
    duration_seconds: float,
    communicate_timing: AbstractContextManager[object] | None = None,
) -> AsyncIterator[str | None]:
    """Yield a path to a frame-accurate ``[start, start+duration]`` mp4 clip of ``src_path``.

    Re-encodes rather than stream-copying so the clip starts exactly at ``start_seconds``: a
    stream copy can only cut on a keyframe, and with libx264's default GOP that pulls in seconds
    of pre-roll — for a session recording shared across runs, the *previous* run's frames. Input
    ``-ss`` keeps the seek fast while the re-encode makes it accurate. Yields None (not raising)
    when ffmpeg is unavailable or the cut fails, so the caller skips one run without aborting the
    rest; the temp clip is removed on exit.
    """
    if not os.path.exists(src_path):
        raise FileNotFoundError(src_path)
    cut_path: str | None = None
    if shutil.which(FFMPEG_BINARY) is None:
        LOG.warning("ffmpeg binary not found on PATH; skipping recording cut", src=src_path)
    elif duration_seconds <= 0:
        LOG.warning("non-positive cut duration; skipping recording cut", src=src_path, duration=duration_seconds)
    else:
        cut_path = await _run_ffmpeg_to_temp(
            src_path,
            suffix=".mp4",
            input_args=["-ss", f"{max(0.0, start_seconds):.3f}"],
            output_args=[
                "-t",
                f"{duration_seconds:.3f}",
                "-map",
                "0:v:0",
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                settings.VIDEO_COMPRESSION_PRESET,
                "-crf",
                str(settings.VIDEO_COMPRESSION_CRF),
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
            ],
            timeout_seconds=FFMPEG_CUT_TIMEOUT_SECONDS,
            operation="ffmpeg recording cut",
            communicate_timing=communicate_timing,
        )
    try:
        yield cut_path
    finally:
        if cut_path and os.path.exists(cut_path):
            try:
                os.unlink(cut_path)
            except OSError:
                LOG.debug("failed to cleanup recording cut temp output", path=cut_path, exc_info=True)


def _as_utc(dt: datetime) -> datetime:
    # Naive datetimes in this codebase are UTC (see workflow.service._as_utc).
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def plan_run_segment(
    run_started_at: datetime,
    run_finished_at: datetime | None,
    video_start: datetime,
    video_duration_seconds: float,
    *,
    min_segment_seconds: float = 1.0,
) -> tuple[float, float] | None:
    """Map a run's wall-clock ``[started_at, finished_at]`` onto offsets within a session
    recording that began at ``video_start`` and ran ``video_duration_seconds``.

    Returns ``(start_seconds, duration_seconds)`` clamped to the recording, or None when the
    run does not overlap it or the overlap is shorter than ``min_segment_seconds`` (e.g. a run
    that finished before this video started, or one whose clip would be too short to be useful).
    """
    if video_duration_seconds <= 0:
        return None
    start = _as_utc(run_started_at)
    anchor = _as_utc(video_start)
    end = (
        _as_utc(run_finished_at) if run_finished_at is not None else anchor + timedelta(seconds=video_duration_seconds)
    )
    start_offset = min(max((start - anchor).total_seconds(), 0.0), video_duration_seconds)
    end_offset = min(max((end - anchor).total_seconds(), 0.0), video_duration_seconds)
    if end_offset - start_offset < min_segment_seconds:
        return None
    return start_offset, end_offset - start_offset
