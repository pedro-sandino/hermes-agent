"""Regression tests: a failed quarantine restore must never brick `hermes`.

On Windows the updater renames live ``hermes*.exe`` shims aside
(``hermes.exe.old.<unix-ms>``) so uv can write replacements. Two gaps in that
dance ended with ``hermes`` gone from PATH — and, because the repair command IS
``hermes update``, unrecoverable without a manual reinstall:

1. ``_restore_quarantined_exes`` gave the rename-back a single attempt and
   swallowed its ``OSError`` in silence. The transient AV-scanner handle that
   makes the outbound quarantine rename fail blocks the inbound one just as
   often, so the shim stayed renamed aside with no diagnostic at all.

2. ``_cleanup_quarantined_exes`` unlinked every ``*.exe.old.*`` on every hermes
   invocation. When the original shim was already missing, that .old file was
   the ONLY surviving copy — deleting it turned a one-rename recovery into a
   full reinstall. It also raced a concurrent in-flight update, destroying the
   quarantine that update's own restore step was about to rename back.

These tests pin the hardened behavior: retry, rescue, warn, and leave a live
quarantine alone.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import patch

from hermes_cli import _install_repair as ir
from hermes_cli import main as cli_main


def _make_scripts_dir(tmp_path: Path) -> Path:
    scripts = tmp_path / "venv" / "Scripts"
    scripts.mkdir(parents=True)
    return scripts


def _stamp(ms_ago: int = 0) -> int:
    return int(time.time() * 1000) - ms_ago


# ---------------------------------------------------------------------------
# _cleanup_quarantined_exes — orphan rescue
# ---------------------------------------------------------------------------


def test_cleanup_rescues_orphan_when_original_missing(tmp_path):
    """The .old file is the last copy of the shim — put it back, don't delete."""
    scripts = _make_scripts_dir(tmp_path)
    orphan = scripts / f"hermes.exe.old.{_stamp()}"
    orphan.write_bytes(b"MZ-orphan")

    with patch.object(cli_main, "_is_windows", lambda: True):
        cli_main._cleanup_quarantined_exes(scripts)

    assert (scripts / "hermes.exe").read_bytes() == b"MZ-orphan"
    assert not orphan.exists()


def test_cleanup_rescues_newest_orphan_when_several_exist(tmp_path):
    """Several .old copies for one shim: the most recent is the one to rescue."""
    scripts = _make_scripts_dir(tmp_path)
    now = _stamp()
    (scripts / f"hermes.exe.old.{now - 90_000}").write_bytes(b"MZ-older")
    (scripts / f"hermes.exe.old.{now - 60_000}").write_bytes(b"MZ-newest")

    with patch.object(cli_main, "_is_windows", lambda: True):
        cli_main._cleanup_quarantined_exes(scripts)

    assert (scripts / "hermes.exe").read_bytes() == b"MZ-newest"


def test_cleanup_leaves_fresh_quarantine_for_concurrent_update(tmp_path):
    """A young .old may belong to an update in flight elsewhere — hands off."""
    scripts = _make_scripts_dir(tmp_path)
    (scripts / "hermes.exe").write_bytes(b"MZ-live")
    fresh = scripts / f"hermes.exe.old.{_stamp()}"
    fresh.write_bytes(b"MZ-inflight")

    with patch.object(cli_main, "_is_windows", lambda: True):
        cli_main._cleanup_quarantined_exes(scripts)

    assert fresh.exists(), "a live quarantine must survive another process's sweep"


def test_cleanup_still_sweeps_genuinely_stale_quarantine(tmp_path):
    """Past the grace window, with the shim present, it's garbage — sweep it."""
    scripts = _make_scripts_dir(tmp_path)
    (scripts / "hermes.exe").write_bytes(b"MZ-live")
    ancient_ms = (cli_main._QUARANTINE_GRACE_SECONDS + 60) * 1000
    stale = scripts / f"hermes.exe.old.{_stamp(ancient_ms)}"
    stale.write_bytes(b"MZ-stale")

    with patch.object(cli_main, "_is_windows", lambda: True):
        cli_main._cleanup_quarantined_exes(scripts)

    assert not stale.exists()
    assert (scripts / "hermes.exe").read_bytes() == b"MZ-live"


def test_cleanup_age_comes_from_filename_not_mtime(tmp_path):
    """rename() preserves mtime, so only the name records the quarantine time."""
    scripts = _make_scripts_dir(tmp_path)
    (scripts / "hermes.exe").write_bytes(b"MZ-live")
    fresh = scripts / f"hermes.exe.old.{_stamp()}"
    fresh.write_bytes(b"MZ-inflight")
    # Backdate mtime by a week: an mtime-based check would wrongly sweep this.
    week_ago = time.time() - 7 * 24 * 3600
    import os

    os.utime(fresh, (week_ago, week_ago))

    with patch.object(cli_main, "_is_windows", lambda: True):
        cli_main._cleanup_quarantined_exes(scripts)

    assert fresh.exists(), "grace window must key off the .old.<ms> stamp"


# ---------------------------------------------------------------------------
# _restore_quarantined_exes — retry + loud failure
# ---------------------------------------------------------------------------


def test_main_restore_retries_then_succeeds(tmp_path):
    """A transient lock on the first attempt must not lose the shim."""
    scripts = _make_scripts_dir(tmp_path)
    quarantined = scripts / "hermes.exe.old.123"
    quarantined.write_bytes(b"MZ-old-hermes")
    original = scripts / "hermes.exe"

    real_rename = Path.rename
    calls = {"n": 0}

    def flaky_rename(self, target):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(32, "being used by another process")
        return real_rename(self, target)

    with patch.object(Path, "rename", flaky_rename):
        cli_main._restore_quarantined_exes([(original, quarantined)])

    assert original.read_bytes() == b"MZ-old-hermes"
    assert calls["n"] >= 2, "must retry after a transient PermissionError"


def test_main_restore_warns_loudly_when_it_cannot_recover(tmp_path, capsys):
    """Never fail silently: losing this rename means no `hermes` on PATH."""
    scripts = _make_scripts_dir(tmp_path)
    quarantined = scripts / "hermes.exe.old.123"
    quarantined.write_bytes(b"MZ-old-hermes")
    original = scripts / "hermes.exe"

    def always_locked(self, target):
        raise PermissionError(32, "being used by another process")

    with patch.object(Path, "rename", always_locked):
        cli_main._restore_quarantined_exes([(original, quarantined)])

    out = capsys.readouterr().out
    assert "FAILED to restore hermes.exe" in out
    assert "hermes.exe.old.123" in out
    assert "move" in out, "must print the literal recovery command"


def test_repair_restore_warns_on_stderr(tmp_path, capsys):
    """The early-recovery path must warn on stderr (acp speaks JSON-RPC on stdout)."""
    scripts = _make_scripts_dir(tmp_path)
    quarantined = scripts / "hermes.exe.old.123"
    quarantined.write_bytes(b"MZ-old-hermes")
    original = scripts / "hermes.exe"

    def always_locked(src, dst):
        raise PermissionError(32, "being used by another process")

    with patch.object(ir.os, "rename", always_locked):
        ir._restore_quarantined_exes([(original, quarantined)])

    captured = capsys.readouterr()
    assert "FAILED to restore hermes.exe" in captured.err
    assert captured.out == "", "stdout must stay clean for JSON-RPC"
