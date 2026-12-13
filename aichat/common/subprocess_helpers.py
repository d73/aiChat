"""Shared options for subprocesses that should run without a console window."""

import subprocess
from aichat.paths import INSTALL_ROOT


def run_hidden(command, **options):
    options.setdefault("creationflags", getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return subprocess.run(command, **options)


def git_probe(*args: str) -> str:
    """Read stripped Git output for the aiChat checkout."""
    return run_hidden(
        ["git", *args], cwd=INSTALL_ROOT,
        capture_output=True, text=True, timeout=5,
    ).stdout.strip()
