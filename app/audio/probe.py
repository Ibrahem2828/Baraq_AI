"""Cheap audio duration probe, run before anything is decoded or paid for.

WAV is read from its header with the stdlib (no subprocess, no decode). Every
other container goes through ``ffprobe`` (shipped with the ffmpeg package the
runtime image already installs for pydub), which reads container metadata
only. A ``None`` result means "could not tell" -- the caller keeps enforcing
the limit after decode and via the provider's own size caps.
"""

from __future__ import annotations

import contextlib
import io
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path

from app.audio.chunking import _pydub_format_for
from app.core.logging import get_logger

logger = get_logger(__name__)

FFPROBE_TIMEOUT_SECONDS = 30


def _wav_duration_seconds(content: bytes) -> float | None:
    try:
        with wave.open(io.BytesIO(content), "rb") as reader:
            rate = reader.getframerate()
            if rate <= 0:
                return None
            return reader.getnframes() / rate
    except (wave.Error, EOFError):
        return None


def _ffprobe_duration_seconds(content: bytes, suffix: str) -> float | None:
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        logger.warning("audio_probe_unavailable", reason="ffprobe_not_found")
        return None
    with tempfile.TemporaryDirectory() as tmp:
        # A real file, not a pipe: mp4/m4a keep their index at the end of the
        # file and cannot be probed from a non-seekable stdin.
        path = Path(tmp) / f"probe.{suffix}"
        path.write_bytes(content)
        try:
            completed = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(path),
                ],
                capture_output=True,
                timeout=FFPROBE_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            logger.warning("audio_probe_failed", reason="ffprobe_error")
            return None
    if completed.returncode != 0:
        return None
    with contextlib.suppress(ValueError):
        duration = float(completed.stdout.decode(errors="ignore").strip().splitlines()[0])
        if duration >= 0:
            return duration
    return None


def probe_duration_seconds(content: bytes, mime_type: str) -> float | None:
    """Duration of ``content`` in seconds without decoding it, or None."""
    fmt = _pydub_format_for(mime_type)
    if fmt == "wav":
        duration = _wav_duration_seconds(content)
        if duration is not None:
            return duration
    return _ffprobe_duration_seconds(content, fmt or "bin")
