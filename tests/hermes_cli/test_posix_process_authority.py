from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import psutil
import pytest

from hermes_cli import posix_process_authority as authority

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BOOTSTRAP_DIR = PROJECT_ROOT / "hermes_cli" / "desktop_bootstrap"


def authority_env(generation: str) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            authority.AUTHORITY_MODE_ENV: authority.AUTHORITY_MODE,
            authority.GENERATION_ENV: generation,
            authority.PARENT_PID_ENV: str(os.getpid()),
            authority.PARENT_STARTED_AT_ENV: "1700000000000",
            "PYTHONPATH": os.pathsep.join(
                [str(PROJECT_ROOT), env.get("PYTHONPATH", "")]
            ).rstrip(os.pathsep),
        }
    )
    return env


def process_is_live(pid: int) -> bool:
    try:
        process = psutil.Process(pid)
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def wait_not_live(pid: int, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not process_is_live(pid):
            return True
        time.sleep(0.05)
    return not process_is_live(pid)


def read_topology(proc: subprocess.Popen[str]) -> dict[str, int]:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    assert line, proc.stderr.read() if proc.stderr else "authority process produced no topology"
    return {key: int(value) for key, value in json.loads(line).items()}


def spawn_authority(script: str, generation: str) -> subprocess.Popen[str]:
    program = "from hermes_cli.posix_process_authority import install_posix_process_authority\n"
    program += "install_posix_process_authority()\n"
    program += textwrap.dedent(script)
    return subprocess.Popen(
        [sys.executable, "-c", program],
        env=authority_env(generation),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX authority")
def test_contained_grandchild_is_reaped_and_foreign_control_is_untouched():
    control = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    proc = spawn_authority(
        """
        import json, os, subprocess, sys, time
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            start_new_session=True,
        )
        print(json.dumps({"backend": os.getpid(), "grandchild": child.pid, "pgid": os.getpgrp()}), flush=True)
        time.sleep(60)
        """,
        "generation-posix-contained-01",
    )
    try:
        topology = read_topology(proc)
        assert topology["backend"] != proc.pid, "Electron must retain the supervisor, not a bare PGID"
        assert os.getpgid(topology["backend"]) == topology["pgid"]
        assert os.getpgid(topology["grandchild"]) == topology["pgid"], (
            "an unreceipted start_new_session request must remain contained"
        )

        proc.terminate()
        proc.wait(timeout=12)
        assert wait_not_live(topology["backend"])
        assert wait_not_live(topology["grandchild"])
        assert process_is_live(control.pid), "unrelated process must not be mutated"
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGUSR2)
            proc.wait(timeout=8)
        if control.poll() is None:
            os.killpg(control.pid, signal.SIGKILL)
            control.wait(timeout=8)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX authority")
def test_generation_n_teardown_cannot_touch_generation_n_plus_one():
    script = """
        import json, os, subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        print(json.dumps({"backend": os.getpid(), "grandchild": child.pid, "pgid": os.getpgrp()}), flush=True)
        time.sleep(60)
    """
    first = spawn_authority(script, "generation-posix-fence-0001")
    second = spawn_authority(script, "generation-posix-fence-0002")
    first_topology = read_topology(first)
    second_topology = read_topology(second)
    try:
        assert first_topology["pgid"] != second_topology["pgid"]
        first.send_signal(signal.SIGUSR2)
        first.wait(timeout=8)
        assert wait_not_live(first_topology["backend"])
        assert wait_not_live(first_topology["grandchild"])
        assert process_is_live(second_topology["backend"])
        assert process_is_live(second_topology["grandchild"])
    finally:
        for proc in (first, second):
            if proc.poll() is None:
                proc.send_signal(signal.SIGUSR2)
                proc.wait(timeout=8)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX authority")
def test_receipted_transfer_survives_old_owner_and_is_explicitly_cleaned_up():
    proc = spawn_authority(
        """
        import json, os, subprocess, sys, time
        from hermes_cli.posix_process_authority import desktop_child_env
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            env=desktop_child_env(
                lifetime="transferred",
                transfer_receipt="test:external-owner-accepted",
            ),
            start_new_session=True,
        )
        print(json.dumps({"backend": os.getpid(), "transferred": child.pid, "pgid": os.getpgrp()}), flush=True)
        time.sleep(60)
        """,
        "generation-posix-transfer-01",
    )
    topology = read_topology(proc)
    try:
        assert os.getpgid(topology["transferred"]) == topology["transferred"]
        assert topology["transferred"] != topology["pgid"]
        proc.terminate()
        proc.wait(timeout=12)
        assert wait_not_live(topology["backend"])
        assert process_is_live(topology["transferred"]), (
            "a receipted transfer is outside the old owner's mutation scope"
        )
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGUSR2)
            proc.wait(timeout=8)
        if process_is_live(topology["transferred"]):
            os.killpg(topology["transferred"], signal.SIGKILL)
            wait_not_live(topology["transferred"])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX authority")
def test_natural_root_exit_reaps_contained_residue():
    proc = spawn_authority(
        """
        import json, os, subprocess, sys
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        print(json.dumps({"backend": os.getpid(), "grandchild": child.pid, "pgid": os.getpgrp()}), flush=True)
        """,
        "generation-posix-natural-01",
    )
    topology = read_topology(proc)
    proc.wait(timeout=8)
    assert wait_not_live(topology["backend"])
    assert wait_not_live(topology["grandchild"])


def test_transfer_envelope_requires_an_explicit_receipt():
    with pytest.raises(authority.ProcessAuthorityError, match="requires a transfer receipt"):
        authority.desktop_child_env(lifetime="transferred")
    with pytest.raises(authority.ProcessAuthorityError, match="requires a transfer receipt"):
        authority.desktop_child_env(lifetime="foreign")

    env = authority.desktop_child_env(
        lifetime="transferred",
        transfer_receipt="service-manager:unit-42",
        base={authority.AUTHORITY_MODE_ENV: authority.AUTHORITY_MODE},
    )
    assert env[authority.LIFETIME_ENV] == authority.LIFETIME_TRANSFERRED
    assert env[authority.TRANSFER_RECEIPT_ENV] == "service-manager:unit-42"
    assert authority.AUTHORITY_MODE_ENV not in env
