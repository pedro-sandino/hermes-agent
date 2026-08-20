"""Regression for #88848 - a launchd restart the update never verified.

``hermes update`` on macOS printed ``Update complete!`` and exited 0 while the
``ai.hermes.gateway`` LaunchAgent sat deregistered for 36 minutes.  The restart
phase treated "``launchd_restart()`` returned without raising" as success and
appended the label to ``restarted_services``.  Both of launchd_restart's normal
outcomes are asynchronous - the ``_request_gateway_self_restart`` branch returns
the instant the running gateway is *asked* to restart, and a plist reload is
handed to a detached helper - so a helper that died before its first bootstrap
was invisible to the caller.

The systemd branch of the same phase has never drawn that inference: it polls
``_wait_for_service_active`` before recording the unit and routes a unit that
never came back into ``failed_or_stale_units``, which is what makes the update
exit non-zero.  These tests pin the same contract for launchd.

No macOS hardware is involved: every case drives the seam through mocked
``launchctl`` outcomes.
"""

from __future__ import annotations

import subprocess

import pytest

import hermes_cli.gateway as gateway_cli
from hermes_cli.update_cmd import (
    _restart_launchd_gateway_for_update,
    _warn_incomplete_gateway_fleet_restart,
)

LABEL = "ai.hermes.gateway"


class _FakeClock:
    """Monotonic clock that only advances when the code under test sleeps.

    Keeps the poll loop's wall-clock budget honest without spending it: a real
    20s verification timeout would otherwise make this file the slowest in the
    suite, and shortening the timeout would stop testing the throttle window.
    """

    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = _FakeClock()
    monkeypatch.setattr(gateway_cli.time, "monotonic", fake.monotonic)
    monkeypatch.setattr(gateway_cli.time, "sleep", fake.sleep)
    return fake


@pytest.fixture(autouse=True)
def _no_detached_fallback(monkeypatch):
    """Default every test to "launchd can manage this domain"."""
    monkeypatch.setattr(
        gateway_cli, "_launchd_unsupported_marker_exists", lambda: False
    )


def _supervision_returning(*results):
    """Fake ``_launchctl_label_supervising_process`` yielding ``results`` in order.

    The final value repeats, so a test can say "False twenty times, then True
    from then on".
    """
    seq = list(results)
    calls = []

    def probe(label):
        calls.append(label)
        return seq[min(len(calls) - 1, len(seq) - 1)]

    probe.calls = calls
    return probe


class TestWaitForLaunchdGatewaySupervision:
    def test_returns_true_when_already_supervised(self, monkeypatch, clock):
        """The common case must not cost a single sleep."""
        monkeypatch.setattr(
            gateway_cli,
            "_launchctl_label_supervising_process",
            _supervision_returning(True),
        )

        assert gateway_cli.wait_for_launchd_gateway_supervision(label=LABEL) is True
        assert clock.slept == []

    def test_waits_out_the_launchd_respawn_throttle(self, monkeypatch, clock):
        """A pid that only appears after ~10s is a SUCCESS, not a failure.

        launchd will not relaunch a KeepAlive job more than about once per 10
        seconds, so a gateway that exits promptly leaves the label registered
        with no pid for most of that window.  A one-shot check - or any budget
        shorter than the throttle - would report a perfectly healthy restart as
        a silent failure, which is a worse bug than the one being fixed.
        """
        # 0.5s poll interval: 20 misses is ~10s of throttle, then the pid lands.
        probe = _supervision_returning(*([False] * 20 + [True]))
        monkeypatch.setattr(
            gateway_cli, "_launchctl_label_supervising_process", probe
        )

        assert gateway_cli.wait_for_launchd_gateway_supervision(label=LABEL) is True
        assert sum(clock.slept) == pytest.approx(10.0)

    def test_gives_up_at_the_deadline(self, monkeypatch, clock):
        """A job that never comes back must fail, and must fail bounded."""
        probe = _supervision_returning(False)
        monkeypatch.setattr(
            gateway_cli, "_launchctl_label_supervising_process", probe
        )

        assert (
            gateway_cli.wait_for_launchd_gateway_supervision(
                label=LABEL, timeout=20.0
            )
            is False
        )
        assert sum(clock.slept) <= 20.0
        # The deadline is enforced by wall clock, not by a probe count.
        assert len(probe.calls) == 41

    def test_detached_fallback_is_not_a_failure(self, monkeypatch, clock):
        """On a host where launchd cannot manage the domain, no pid is correct.

        ``_launchd_fallback_to_detached`` is a legitimate outcome (macOS 26+
        unmanageable domains); the gateway runs unsupervised by design there.
        Reporting that as an incomplete update would fail every update on those
        hosts.
        """
        monkeypatch.setattr(
            gateway_cli, "_launchd_unsupported_marker_exists", lambda: True
        )
        probe = _supervision_returning(False)
        monkeypatch.setattr(
            gateway_cli, "_launchctl_label_supervising_process", probe
        )

        assert gateway_cli.wait_for_launchd_gateway_supervision(label=LABEL) is True
        assert probe.calls == []


def _patch_launchd_env(
    monkeypatch,
    *,
    plist_exists=True,
    list_rc=0,
    restart=None,
    supervised=True,
):
    """Point the update helper's function-local imports at fakes."""

    class _Plist:
        def exists(self):
            return plist_exists

    monkeypatch.setattr(gateway_cli, "get_launchd_plist_path", lambda: _Plist())
    monkeypatch.setattr(gateway_cli, "get_launchd_label", lambda: LABEL)

    calls = {"restart": 0, "verify": 0}

    def _restart():
        calls["restart"] += 1
        if restart is not None:
            raise restart

    monkeypatch.setattr(gateway_cli, "launchd_restart", _restart)

    def _verify(*, timeout, label=None, **_kw):
        calls["verify"] += 1
        calls["timeout"] = timeout
        return supervised

    monkeypatch.setattr(
        gateway_cli, "wait_for_launchd_gateway_supervision", _verify
    )

    import hermes_cli.update_cmd as update_cmd

    def _run(cmd, **_kwargs):
        assert cmd[:2] == ["launchctl", "list"]
        return subprocess.CompletedProcess(cmd, list_rc, "", "")

    monkeypatch.setattr(update_cmd.subprocess, "run", _run)
    return calls


class TestRestartLaunchdGatewayForUpdate:
    def test_reports_restarted_only_after_supervision_is_confirmed(
        self, monkeypatch
    ):
        calls = _patch_launchd_env(monkeypatch, supervised=True)

        restarted, unverified = _restart_launchd_gateway_for_update()

        assert restarted == [LABEL]
        assert unverified == []
        assert calls["restart"] == 1
        assert calls["verify"] == 1

    def test_unverified_restart_is_not_reported_as_restarted(
        self, monkeypatch, capsys
    ):
        """THE regression (#88848).

        ``launchd_restart()`` returns normally - that is the reported failure's
        exact shape, since the ``_request_gateway_self_restart`` branch returns
        without raising while the reload helper dies afterwards.  Before the
        fix this appended the label to ``restarted_services`` and the update
        reported the gateway as restarted, and exited 0, over a job that was
        deregistered from launchd.
        """
        _patch_launchd_env(monkeypatch, supervised=False)

        restarted, unverified = _restart_launchd_gateway_for_update()

        assert restarted == []
        # Routed into failed_or_stale_units, which sets
        # gateway_fleet_restart_incomplete and makes the update exit 1.
        assert unverified == [LABEL]
        assert LABEL in capsys.readouterr().out

    def test_verification_budget_clears_the_respawn_throttle(self, monkeypatch):
        """A caller-side budget under launchd's ~10s throttle would false-alarm."""
        calls = _patch_launchd_env(monkeypatch, supervised=True)

        _restart_launchd_gateway_for_update()

        assert calls["timeout"] >= 15.0

    def test_raised_restart_failure_also_fails_the_update(
        self, monkeypatch, capsys
    ):
        """A raised restart is a failed restart, not just a warning.

        Every path in ``launchd_restart`` that can still leave a working
        gateway - the detached fallback on an unmanageable domain - returns
        rather than raising, so reaching the handler means neither kickstart
        nor bootstrap brought the service back. This used to print a warning
        and let the update exit 0, which is the same complaint as the silent
        path: the update reports success over a gateway that is down.

        This matters for composition with the open PRs that add verification
        *inside* ``launchd_restart`` (#63304, #72752): they convert this exact
        failure from silent to raised, so a caller that swallows the raise
        into a warning would undo their fix at the last step.
        """
        exc = subprocess.CalledProcessError(1, ["launchctl"], stderr="boom")
        calls = _patch_launchd_env(monkeypatch, restart=exc)

        restarted, unverified = _restart_launchd_gateway_for_update()

        assert restarted == []
        assert unverified == [LABEL]
        assert calls["verify"] == 0
        assert "boom" in capsys.readouterr().out

    def test_bytes_stderr_is_decoded_not_repr_ed(self, monkeypatch, capsys):
        """`launchd_restart` raises with str in one branch and bytes in another.

        #72752 adds a `stderr=b"..."` raise next to the existing `stderr="..."`
        ones, so the operator-facing line has to handle both or it prints
        `b'launchd accepted the restart request...'` in the terminal.
        """
        exc = subprocess.CalledProcessError(1, ["launchctl"], stderr=b"boom")
        _patch_launchd_env(monkeypatch, restart=exc)

        _restart_launchd_gateway_for_update()

        out = capsys.readouterr().out
        assert "boom" in out
        assert "b'boom'" not in out

    def test_no_plist_means_the_gateway_is_not_launchd_managed(self, monkeypatch):
        calls = _patch_launchd_env(monkeypatch, plist_exists=False)

        assert _restart_launchd_gateway_for_update() == ([], [])
        assert calls["restart"] == 0

    def test_unregistered_label_is_left_alone(self, monkeypatch):
        """``launchctl list`` exit != 0 means this host has no such service."""
        calls = _patch_launchd_env(monkeypatch, list_rc=113)

        assert _restart_launchd_gateway_for_update() == ([], [])
        assert calls["restart"] == 0


class TestIncompleteFleetWarningIsPlatformCorrect:
    def test_macos_recovery_instructions_are_launchctl(self, monkeypatch, capsys):
        """A launchd label must not be handed systemctl commands."""
        monkeypatch.setattr(gateway_cli, "is_macos", lambda: True)

        _warn_incomplete_gateway_fleet_restart([LABEL])

        out = capsys.readouterr().out
        assert "launchctl bootstrap" in out
        assert "systemctl" not in out

    def test_linux_recovery_instructions_are_unchanged(self, monkeypatch, capsys):
        monkeypatch.setattr(gateway_cli, "is_macos", lambda: False)

        _warn_incomplete_gateway_fleet_restart(["hermes-gateway.service"])

        out = capsys.readouterr().out
        assert "systemctl --user restart <unit>" in out
        assert "launchctl" not in out
