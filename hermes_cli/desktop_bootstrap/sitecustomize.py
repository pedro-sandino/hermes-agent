"""Earliest bootstrap for Desktop-owned Windows backend process authority.

Electron prepends this directory to ``PYTHONPATH`` only for a marked Windows
backend launch. Python imports ``sitecustomize`` before executing
``hermes_cli.main``, so the Job Object owns the process before Hermes imports
code that can spawn descendants. Once the Desktop authority envelope exists,
setup errors are deliberately allowed to abort startup: falling back to PID
rediscovery would recreate #89614.
"""

from hermes_cli.windows_process_authority import install_windows_process_authority

install_windows_process_authority()
