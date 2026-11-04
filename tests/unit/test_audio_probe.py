"""The duration probe reads metadata only: WAV from its header, everything else
through ffprobe (faked here -- no binary is needed to run these)."""

from __future__ import annotations

import io
import shutil
import struct
import subprocess
import wave
from types import SimpleNamespace
from typing import Any

import pytest

from app.audio.probe import probe_duration_seconds


def _wav(seconds: int, rate: int = 8_000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(struct.pack("<h", 0) * rate * seconds)
    return buffer.getvalue()


def _fake_ffprobe(
    monkeypatch: pytest.MonkeyPatch, *, stdout: bytes, returncode: int = 0
) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(argv: list[str], **_: Any) -> Any:
        calls.append(argv)
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=b"")

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffprobe")
    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_wav_duration_comes_from_the_header_without_any_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*_: Any, **__: Any) -> Any:
        raise AssertionError("a WAV must not need ffprobe")

    monkeypatch.setattr(subprocess, "run", forbidden)

    assert probe_duration_seconds(_wav(3), "audio/wav") == pytest.approx(3.0)
    assert probe_duration_seconds(_wav(2), "audio/x-wav; charset=binary") == pytest.approx(2.0)


def test_compressed_audio_duration_is_read_by_ffprobe(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_ffprobe(monkeypatch, stdout=b"28800.512000\n")

    assert probe_duration_seconds(b"mp3-bytes", "audio/mpeg") == pytest.approx(28800.512)
    assert "format=duration" in calls[0]


def test_unknown_or_unreadable_duration_is_none_not_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_ffprobe(monkeypatch, stdout=b"N/A\n")
    assert probe_duration_seconds(b"x", "audio/mpeg") is None

    _fake_ffprobe(monkeypatch, stdout=b"", returncode=1)
    assert probe_duration_seconds(b"x", "audio/mpeg") is None


def test_missing_ffprobe_binary_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)

    assert probe_duration_seconds(b"x", "audio/mpeg") is None


def test_a_broken_wav_falls_back_to_ffprobe(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_ffprobe(monkeypatch, stdout=b"12.5\n")

    assert probe_duration_seconds(b"RIFFnot-a-real-wav", "audio/wav") == pytest.approx(12.5)
