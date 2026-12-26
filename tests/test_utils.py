"""Tests for the shared file helpers."""
import os
import sys
import threading

import pytest

from context_engine import utils
from context_engine.utils import atomic_write_text


@pytest.mark.skipif(sys.platform != "win32", reason="Windows refuses to replace an open file")
def test_atomic_write_waits_for_a_reader_on_windows(tmp_path):
    target = tmp_path / "manifest.json"
    target.write_text("old")
    reader = target.open()
    closer = threading.Timer(0.1, reader.close)
    closer.start()
    try:
        atomic_write_text(target, "new")
    finally:
        closer.join()
    assert target.read_text() == "new"
    assert os.listdir(tmp_path) == ["manifest.json"]


def _refuse_replace(monkeypatch, platform, times):
    """Make the first *times* renames fail as Windows does; returns the calls made."""
    calls = []
    real_replace = os.replace

    def replace(src, dst):
        calls.append(dst)
        if len(calls) <= times:
            raise PermissionError(5, "Access is denied")
        real_replace(src, dst)

    monkeypatch.setattr(utils.sys, "platform", platform)
    monkeypatch.setattr(utils.os, "replace", replace)
    monkeypatch.setattr(utils.time, "sleep", lambda _seconds: None)
    return calls


def test_atomic_write_retries_a_refused_replace_on_windows(tmp_path, monkeypatch):
    target = tmp_path / "manifest.json"
    calls = _refuse_replace(monkeypatch, "win32", times=2)
    atomic_write_text(target, "new")
    assert target.read_text() == "new"
    assert len(calls) == 3


def test_atomic_write_gives_up_and_keeps_the_old_file(tmp_path, monkeypatch):
    target = tmp_path / "manifest.json"
    target.write_text("old")
    calls = _refuse_replace(monkeypatch, "win32", times=1000)
    with pytest.raises(PermissionError):
        atomic_write_text(target, "new")
    assert len(calls) == len(utils._REPLACE_RETRY_DELAYS) + 1
    assert target.read_text() == "old"
    assert os.listdir(tmp_path) == ["manifest.json"]


def test_atomic_write_does_not_retry_on_other_systems(tmp_path, monkeypatch):
    calls = _refuse_replace(monkeypatch, "linux", times=1)
    with pytest.raises(PermissionError):
        atomic_write_text(tmp_path / "manifest.json", "new")
    assert len(calls) == 1
