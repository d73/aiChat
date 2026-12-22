"""Import in a fresh interpreter so earlier tests cannot hide dependencies."""

from pathlib import Path
import subprocess
import sys
import unittest

from aichat.common.subprocess_helpers import run_hidden


class PackageBoundaryTests(unittest.TestCase):
    def test_wrapper_and_mail_do_not_load_the_web_server(self):
        result = run_hidden(
            [sys.executable, "-B", "-c", """
import sys
import aichat.wrappers.wrapper
import aichat.wrappers.managed
import aichat.mail.coordinator
import aichat.mail.leader_relay
loaded = [m for m in sys.modules if m == 'aichat.server' or m.startswith('aichat.server.')]
if loaded:
    raise RuntimeError(loaded)
"""],
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
