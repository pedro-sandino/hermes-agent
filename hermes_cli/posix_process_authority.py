"""Retained POSIX execution-scope authority for Desktop-owned backends.

The Electron ChildProcess remains bound to a small supervisor created before
``hermes_cli.main`` imports. The backend runs as the leader of a fresh session.
The supervisor retains that leader and is the only layer allowed to signal the
owned group. A numeric PID/PGID is never accepted from a caller or persisted
record.

Descendants default to ``contained``. Spawn requests that would create a new
session/process group are folded back into the retained scope. Deliberate
``transferred`` or ``foreign`` escapes require an explicit transfer receipt and
have the Desktop authority envelope stripped before exec.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Literal, Mapping, MutableMapping

AUTHORITY_MODE = "posix-session-v1"
AUTHORITY_MODE_ENV = "HERMES_DESKTOP_PROCESS_AUTHORITY"
GENERATION_ENV = "HERMES_DESKTOP_PROCESS_GENERATION"
PARENT_PID_ENV = "HERMES_DESKTOP_PARENT_PID"
PARENT_STARTED_AT_ENV = "HERMES_DESKTOP_PARENT_STARTED_AT_MS"
ROLE_ENV = "HERMES_DESKTOP_PROCESS_ROLE"
LIFETIME_ENV = "HERMES_DESKTOP_PROCESS_LIFETIME"
TRANSFER_RECEIPT_ENV = "HERMES_DESKTOP_PROCESS_TRANSFER_RECEIPT"

LIFETIME_CONTAINED = "contained"
LIFETIME_TRANSFERRED = "transferred"
LIFETIME_FOREIGN = "foreign"
_ALLOWED_LIFETIMES = {
    LIFETIME_CONTAINED,
    LIFETIME_TRANSFERRED,
    LIFETIME_FOREIGN,
}
_GENERATION_RE = re.compile(r"^[A-Za-z0-9._-]{16,128}$")
_DEFAULT_GRACE_SECONDS = 5.0
_DEFAULT_FORCE_SECONDS = 2.0
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)
_SIGHUP = getattr(signal, "SIGHUP", None)
_SIGUSR2 = getattr(signal, "SIGUSR2", None)


class ProcessAuthorityError(RuntimeError):
    """The requested process operation could not preserve authority."""


@dataclass(frozen=True)
class AuthoritySpec:
    generation: str
    parent_pid: int
    parent_started_at_ms: int


@dataclass(frozen=True)
class InstalledPosixAuthority:
    spec: AuthoritySpec
    role: str
    scope_id: int


_install_lock = threading.Lock()
_installed: InstalledPosixAuthority | None = None
_guard_installed = False
_original_popen_init = subprocess.Popen.__init__
_original_setsid = getattr(os, "setsid", None)
_original_setpgid = getattr(os, "setpgid", None)
_original_setpgrp = getattr(os, "setpgrp", None)
_original_posix_spawn = getattr(os, "posix_spawn", None)
_original_posix_spawnp = getattr(os, "posix_spawnp", None)
_child_liveness_fds: list[int] = []


def _read_spec(environ: Mapping[str, str]) -> AuthoritySpec | None:
    mode = (environ.get(AUTHORITY_MODE_ENV) or "").strip()
    if not mode:
        return None
    if mode != AUTHORITY_MODE:
        raise ProcessAuthorityError(f"unsupported POSIX process authority mode: {mode!r}")

    generation = (environ.get(GENERATION_ENV) or "").strip()
    if not _GENERATION_RE.fullmatch(generation):
        raise ProcessAuthorityError("desktop process generation is missing or malformed")
    try:
        parent_pid = int((environ.get(PARENT_PID_ENV) or "").strip())
        parent_started_at_ms = int((environ.get(PARENT_STARTED_AT_ENV) or "").strip())
    except ValueError as exc:
        raise ProcessAuthorityError("desktop parent identity is malformed") from exc
    if parent_pid <= 0 or parent_started_at_ms <= 0:
        raise ProcessAuthorityError("desktop parent identity must be positive")
    return AuthoritySpec(generation, parent_pid, parent_started_at_ms)


def _authority_keys() -> tuple[str, ...]:
    return (
        AUTHORITY_MODE_ENV,
        GENERATION_ENV,
        PARENT_PID_ENV,
        PARENT_STARTED_AT_ENV,
        ROLE_ENV,
    )


def _strip_authority_envelope(env: MutableMapping[str, str]) -> None:
    for key in _authority_keys():
        env.pop(key, None)


def desktop_child_env(
    *,
    lifetime: Literal["contained", "transferred", "foreign"] = LIFETIME_CONTAINED,
    transfer_receipt: str | None = None,
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a child environment with an explicit lifetime classification."""

    if lifetime not in _ALLOWED_LIFETIMES:
        raise ValueError(f"unsupported process lifetime: {lifetime!r}")
    if lifetime != LIFETIME_CONTAINED and not (transfer_receipt or "").strip():
        raise ProcessAuthorityError(f"{lifetime} process lifetime requires a transfer receipt")

    env = dict(os.environ if base is None else base)
    _strip_authority_envelope(env)
    env[LIFETIME_ENV] = lifetime
    if transfer_receipt:
        env[TRANSFER_RECEIPT_ENV] = transfer_receipt.strip()
    else:
        env.pop(TRANSFER_RECEIPT_ENV, None)
    return env


def _normalize_child_env(raw: Mapping[str, str] | None) -> tuple[dict[str, str], str, str]:
    env = dict(os.environ if raw is None else raw)
    lifetime = (env.get(LIFETIME_ENV) or LIFETIME_CONTAINED).strip()
    receipt = (env.get(TRANSFER_RECEIPT_ENV) or "").strip()
    if lifetime not in _ALLOWED_LIFETIMES:
        raise ProcessAuthorityError(f"unsupported descendant process lifetime: {lifetime!r}")
    if lifetime != LIFETIME_CONTAINED and not receipt:
        raise ProcessAuthorityError(f"{lifetime} descendant requires a transfer receipt")
    _strip_authority_envelope(env)
    env[LIFETIME_ENV] = lifetime
    if receipt:
        env[TRANSFER_RECEIPT_ENV] = receipt
    return env, lifetime, receipt


def _install_descendant_guard() -> None:
    global _guard_installed
    if _guard_installed:
        return

    with _install_lock:
        if _guard_installed:
            return

        def guarded_popen_init(self, *args: Any, **kwargs: Any) -> None:
            env, lifetime, _receipt = _normalize_child_env(kwargs.get("env"))
            requests_new_scope = bool(kwargs.get("start_new_session"))
            requests_new_scope |= kwargs.get("process_group") == 0
            requests_new_scope |= kwargs.get("preexec_fn") is _original_setsid

            if lifetime == LIFETIME_CONTAINED and requests_new_scope:
                # Keep Desktop descendants in the retained execution scope.
                kwargs["start_new_session"] = False
                if kwargs.get("process_group") == 0:
                    kwargs["process_group"] = None
                if kwargs.get("preexec_fn") is _original_setsid:
                    kwargs["preexec_fn"] = None

            kwargs["env"] = env
            _original_popen_init(self, *args, **kwargs)

        subprocess.Popen.__init__ = guarded_popen_init  # type: ignore[assignment]

        if _original_setsid is not None:
            def guarded_setsid() -> int:
                raise ProcessAuthorityError(
                    "direct setsid() escapes retained Desktop authority; use a receipted child transfer"
                )

            setattr(os, "setsid", guarded_setsid)
        if _original_setpgid is not None:
            def guarded_setpgid(_pid: int, _pgid: int) -> None:
                raise ProcessAuthorityError(
                    "direct setpgid() escapes retained Desktop authority; use a receipted child transfer"
                )

            setattr(os, "setpgid", guarded_setpgid)
        if _original_setpgrp is not None:
            def guarded_setpgrp() -> None:
                raise ProcessAuthorityError(
                    "direct setpgrp() escapes retained Desktop authority; use a receipted child transfer"
                )

            setattr(os, "setpgrp", guarded_setpgrp)

        def wrap_posix_spawn(original):
            if original is None:
                return None

            def guarded(path, argv, env, *args: Any, **kwargs: Any):
                child_env, lifetime, _receipt = _normalize_child_env(env)
                if lifetime == LIFETIME_CONTAINED:
                    if kwargs.get("setsid"):
                        kwargs["setsid"] = False
                    if kwargs.get("setpgroup") == 0:
                        kwargs.pop("setpgroup")
                return original(path, argv, child_env, *args, **kwargs)

            return guarded

        if _original_posix_spawn is not None:
            setattr(os, "posix_spawn", wrap_posix_spawn(_original_posix_spawn))
        if _original_posix_spawnp is not None:
            setattr(os, "posix_spawnp", wrap_posix_spawn(_original_posix_spawnp))

        _guard_installed = True


def _signal_group(pgid: int, sig: int) -> None:
    try:
        getattr(os, "killpg")(pgid, sig)
    except ProcessLookupError:
        return
    except PermissionError as exc:
        raise ProcessAuthorityError(f"permission denied signalling owned process group: {exc}") from exc


def _wait_child(pid: int, timeout: float) -> int | None:
    deadline = time.monotonic() + max(timeout, 0.0)
    while True:
        try:
            waited, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return 0
        if waited == pid:
            return status
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


def _exit_from_status(status: int) -> None:
    if os.WIFEXITED(status):
        os._exit(os.WEXITSTATUS(status))
    if os.WIFSIGNALED(status):
        sig = os.WTERMSIG(status)
        try:
            signal.signal(sig, signal.SIG_DFL)
            os.kill(os.getpid(), sig)
        except (OSError, ValueError):
            os._exit(128 + sig)
    os._exit(1)


def _stop_scope(child_pid: int, *, force: bool) -> int:
    if force:
        _signal_group(child_pid, _SIGKILL)
        status = _wait_child(child_pid, _DEFAULT_FORCE_SECONDS)
    else:
        _signal_group(child_pid, signal.SIGTERM)
        status = _wait_child(child_pid, _DEFAULT_GRACE_SECONDS)
        if status is None:
            _signal_group(child_pid, _SIGKILL)
            status = _wait_child(child_pid, _DEFAULT_FORCE_SECONDS)

    if status is None:
        # The root is still retained, so this second mutation remains bound to
        # the same process group generation.
        _signal_group(child_pid, _SIGKILL)
        status = _wait_child(child_pid, _DEFAULT_FORCE_SECONDS)
    return 1 if status is None else status


def _run_supervisor(spec: AuthoritySpec, child_pid: int) -> None:
    requested: list[str] = []

    def request_graceful(_sig, _frame) -> None:
        requested[:] = ["graceful"]

    def request_force(_sig, _frame) -> None:
        requested[:] = ["force"]

    signal.signal(signal.SIGTERM, request_graceful)
    signal.signal(signal.SIGINT, request_graceful)
    for force_signal in (_SIGHUP, _SIGUSR2):
        if force_signal is not None:
            signal.signal(force_signal, request_force)

    while True:
        try:
            waited, status = os.waitpid(child_pid, os.WNOHANG)
        except ChildProcessError:
            waited, status = child_pid, 0

        if waited == child_pid:
            # A process group cannot be reused while it still has members. Kill
            # any contained descendants before releasing the terminal receipt.
            _signal_group(child_pid, _SIGKILL)
            _exit_from_status(status)

        if os.getppid() != spec.parent_pid:
            status = _stop_scope(child_pid, force=True)
            _exit_from_status(status)

        if requested:
            status = _stop_scope(child_pid, force=requested[-1] == "force")
            _signal_group(child_pid, _SIGKILL)
            _exit_from_status(status)

        time.sleep(0.05)


def install_posix_process_authority(
    *,
    environ: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> InstalledPosixAuthority | None:
    """Install the marked POSIX authority; unmarked processes are untouched."""

    global _installed
    actual_platform = sys.platform if platform is None else platform
    source = os.environ if environ is None else environ
    spec = _read_spec(source)
    if spec is None:
        return None
    if actual_platform == "win32":
        raise ProcessAuthorityError("POSIX process authority requested on Windows")

    with _install_lock:
        if _installed is not None:
            if _installed.spec == spec:
                return _installed
            raise ProcessAuthorityError("a different Desktop generation already owns this process")

    if os.getppid() != spec.parent_pid:
        raise ProcessAuthorityError(
            f"Desktop parent mismatch before POSIX authority installation: expected {spec.parent_pid}, "
            f"observed {os.getppid()}"
        )

    fork = getattr(os, "fork", None)
    if fork is None:
        raise ProcessAuthorityError("POSIX process authority requires fork()")
    child_pid = fork()
    if child_pid == 0:
        try:
            if _original_setsid is None:
                raise ProcessAuthorityError("POSIX process authority requires setsid()")
            pgid = _original_setsid()
            if pgid is None:
                pgid = os.getpgrp()
        except Exception:
            os._exit(126)
        os.environ[ROLE_ENV] = "posix-backend"
        _install_descendant_guard()
        installed = InstalledPosixAuthority(spec, "posix-backend", int(pgid))
        with _install_lock:
            _installed = installed
        return installed

    os.environ[ROLE_ENV] = "posix-supervisor"
    _run_supervisor(spec, child_pid)
    raise AssertionError("POSIX process supervisor returned unexpectedly")


def _reset_process_authority_for_tests() -> None:
    global _installed, _guard_installed
    with _install_lock:
        _installed = None
        if _guard_installed:
            subprocess.Popen.__init__ = _original_popen_init  # type: ignore[assignment]
            if _original_setsid is not None:
                setattr(os, "setsid", _original_setsid)
            if _original_setpgid is not None:
                setattr(os, "setpgid", _original_setpgid)
            if _original_setpgrp is not None:
                setattr(os, "setpgrp", _original_setpgrp)
            if _original_posix_spawn is not None:
                setattr(os, "posix_spawn", _original_posix_spawn)
            if _original_posix_spawnp is not None:
                setattr(os, "posix_spawnp", _original_posix_spawnp)
            _guard_installed = False
    while _child_liveness_fds:
        fd = _child_liveness_fds.pop()
        try:
            os.close(fd)
        except OSError:
            pass
