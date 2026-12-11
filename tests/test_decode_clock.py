"""Decode time (_now): the audio position in file mode, the wall clock live."""
import time

import pytest

import sparkgap


def test_file_mode_uses_audio_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sparkgap, "_file_mode", True)
    monkeypatch.setattr(sparkgap, "_file_audio_t", 123.5)
    assert sparkgap._now() == 123.5


def test_live_uses_wall_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sparkgap, "_file_mode", False)
    monkeypatch.setattr(sparkgap, "_file_audio_t", 123.5)
    assert abs(sparkgap._now() - time.time()) < 5.0
