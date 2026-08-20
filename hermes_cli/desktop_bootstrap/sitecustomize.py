"""Earliest process-authority bootstrap for Desktop-owned backends.

Electron prepends this directory to ``PYTHONPATH`` only for marked Desktop
backend launches. Python imports ``sitecustomize`` before ``hermes_cli.main``,
so platform authority owns the complete execution scope before Hermes imports
spawn-capable code. Marked setup failures deliberately abort startup.
"""

import os
import sys

mode = (os.environ.get("HERMES_DESKTOP_PROCESS_AUTHORITY") or "").strip()

if mode == "windows-job-v1":
    from hermes_cli.windows_process_authority import install_windows_process_authority

    install_windows_process_authority()
elif mode == "posix-session-v1":
    from hermes_cli.posix_process_authority import install_posix_process_authority

    install_posix_process_authority()
elif mode:
    raise RuntimeError(f"unsupported Desktop process authority mode: {mode!r} on {sys.platform}")
