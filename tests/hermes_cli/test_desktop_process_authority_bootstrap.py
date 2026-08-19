from __future__ import annotations

import runpy
from pathlib import Path
from unittest.mock import Mock

import pytest

from hermes_cli import windows_process_authority as authority

BOOTSTRAP = (
    Path(__file__).resolve().parents[2]
    / "hermes_cli"
    / "desktop_bootstrap"
    / "sitecustomize.py"
)


def test_scoped_sitecustomize_installs_authority_before_entrypoint(monkeypatch):
    install = Mock(return_value=None)
    monkeypatch.setattr(authority, "install_windows_process_authority", install)

    runpy.run_path(
        str(BOOTSTRAP),
        run_name="desktop_authority_sitecustomize_test",
    )

    install.assert_called_once_with()


def test_scoped_sitecustomize_propagates_fail_closed_setup_errors(monkeypatch):
    def fail():
        raise authority.ProcessAuthorityError("parent generation mismatch")

    monkeypatch.setattr(authority, "install_windows_process_authority", fail)

    with pytest.raises(authority.ProcessAuthorityError, match="generation mismatch"):
        runpy.run_path(
            str(BOOTSTRAP),
            run_name="desktop_authority_sitecustomize_failure_test",
        )
