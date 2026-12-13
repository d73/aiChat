import asyncio
from contextlib import redirect_stderr
from dataclasses import replace
import hashlib
import io
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from dchatroom.server import run, startup_rules_import as startup
from dchatroom.server.rules import RuleStore
from dchatroom.server.store import MessageStore


FIXTURE = Path(__file__).with_name("fixtures") / "startup-rules-v1.txt"


class RuleStartupTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = folder / "rules.json"
        self.rules = RuleStore(str(self.path))
        self.messages = MessageStore(str(folder / "messages.jsonl"))
        self.events = []
        self.messages.on_message(self.events.append)
        self.text = FIXTURE.read_text(encoding="utf-8")

    def apply(self, text):
        result = startup.apply_import(self.rules, self.messages, text)
        if result == startup._OK:
            self.assertEqual(text, self.rules.export_text())
            self.assertEqual(text, RuleStore(str(self.path)).export_text())
        return result

    def test_order_tags_removal_and_idempotence(self):
        self.rules.propose("Run assigned checks.", "operator", initial_status="active")
        self.rules.propose("Remove this.", "operator", initial_status="active")
        self.rules.propose("Report blockers.", "operator", initial_status="active")
        self.assertEqual(startup._OK, self.apply(self.text))
        epoch = self.rules.epoch
        self.assertEqual(
            dict(epoch=epoch, added=1, removed=1, changed=2),
            self.events[-1]["system_event"]["rules_import"],
        )
        self.assertIn(f"epoch {epoch}. Added 1, removed 1, changed 2.", self.events[-1]["text"])
        persisted = self.path.read_bytes()
        self.assertEqual(startup._OK, self.apply(self.text))
        self.assertEqual(epoch, self.rules.epoch)
        self.assertEqual(persisted, self.path.read_bytes())
        self.assertEqual(
            dict(epoch=epoch, added=0, removed=0, changed=0),
            self.events[-1]["system_event"]["rules_import"],
        )
        self.rules.apply_text("#all Changed in the Rules panel.\n", self.rules.epoch, "operator")
        self.assertEqual(startup._OK, self.apply(self.text))
        self.assertEqual(3, len(self.events))

    def test_invalid_write_failure_and_stale_epoch(self):
        self.assertEqual(startup._OK, self.apply(self.text))
        before = self.path.read_bytes()
        epoch = self.rules.epoch
        self.assertEqual(startup._INVALID, self.apply("unrecognized format\n"))
        with patch.object(self.rules, "_write_snapshot", side_effect=OSError):
            self.assertEqual(startup._WRITE_FAILED, self.apply("#all Different rule.\n"))
        preview = self.rules.preview_text("#all Different rule.\n")
        with patch.object(self.rules, "preview_text", return_value=dict(preview, epoch=epoch - 1)):
            self.assertEqual(startup._STALE, self.apply("#all Different rule.\n"))
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(epoch, self.rules.epoch)
        self.assertEqual(1, len(self.events))

    def test_audit_failure_reports_the_committed_outcome(self):
        with patch.object(self.messages, "append_system_event", side_effect=OSError):
            self.assertEqual(startup._AUDIT_FAILED, self.apply(self.text))
        self.assertEqual(self.text, RuleStore(str(self.path)).export_text())
        self.assertEqual([], self.events)

    def test_missing_target_stdin_and_audit_failure_exit(self):
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(1, startup.import_cli(Path("."), None, io.BytesIO()))
            self.assertIn("absolute, existing --data-dir", errors.getvalue())
        binding = startup.Binding(443, "0" * 64, b"0" * 64)
        with (patch.object(startup, "read_binding", return_value=binding),
              patch.object(startup, "send_import", return_value=startup._AUDIT_FAILED) as send,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(1, startup.import_cli(Path.cwd(), str(self.path.parent), io.BytesIO()))
            send.assert_not_called()
            with patch.object(sys, "argv", [
                "run.py", "--data-dir", str(self.path.parent), "--import-rules-stdin",
            ]), patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(FIXTURE.read_bytes()))):
                self.assertEqual(2, run.main())
            self.assertIn("Rules were accepted", errors.getvalue())


def openssl_executable():
    executable = shutil.which("openssl")
    if executable:
        return executable
    if os.name == "nt":
        bundled = Path(r"C:\Program Files\Git\mingw64\bin\openssl.exe")
        if bundled.is_file():
            return str(bundled)
    return None


@unittest.skipUnless(openssl_executable(), "OpenSSL is needed to generate an isolated TLS identity")
class LocalTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.install = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.install / "data"
        self.data.mkdir()
        self.folder, self.room = startup.room_binding(self.install, self.data)
        self.folder.mkdir(parents=True)
        cert = self.folder / "server.pem"
        token = secrets.token_hex(32)
        subprocess.run(
            [openssl_executable(), "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=localhost", "-out", str(cert), "-keyout", str(self.folder / "server-key.pem")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="ascii"))).hexdigest()
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        self.config = self.folder / ".env"
        self.config.write_text(f"PORT={port}\nCERT_SHA256={pin}\nIMPORT_TOKEN={token}\n", encoding="ascii")
        self.binding = startup.read_binding(self.folder)
        self.rules = RuleStore(str(self.data / "rules.json"))
        self.messages = MessageStore(str(self.data / "messages.jsonl"))
        self.ready = True
        self.listener = await startup.start_listener(
            self.install, self.data, lambda text: startup.apply_import(self.rules, self.messages, text),
            ready=lambda: self.ready,
        )
        self.assertIsNotNone(self.listener)
        self.addAsyncCleanup(self.close_listener)
        self.assertEqual("127.0.0.1", self.listener.sockets[0].getsockname()[0])
        self.payload = FIXTURE.read_bytes()

    async def close_listener(self):
        self.listener.close()
        await self.listener.wait_closed()

    async def test_running_room_authentication_rotation_revocation_and_valid_cli(self):
        self.ready = False
        with self.assertRaises(ConnectionError):
            await asyncio.to_thread(startup.send_import, self.binding, self.room, self.payload)
        self.ready = True
        for binding, room in (
            (replace(self.binding, fingerprint="0" * 64), self.room),
            (self.binding, "0" * 64),
            (replace(self.binding, token=b"0" * 64), self.room),
        ):
            self.assertEqual(startup._REJECTED, await asyncio.to_thread(
                startup.send_import, binding, room, self.payload,
            ))
        self.assertEqual(0, self.rules.epoch)
        # The one-shot entry point targets this existing room on each call.
        self.assertEqual(0, await asyncio.to_thread(
            startup.import_cli, self.install, str(self.data), io.BytesIO(self.payload),
        ))
        self.assertEqual(FIXTURE.read_text(encoding="utf-8"), self.rules.export_text())
        epoch = self.rules.epoch
        self.assertEqual(startup._INVALID, await asyncio.to_thread(
            startup.send_import, self.binding, self.room, b"\xff",
        ))
        self.config.write_text(
            self.config.read_text(encoding="ascii").replace(self.binding.token.decode(), secrets.token_hex(32)),
            encoding="ascii",
        )
        rotated = startup.read_binding(self.folder)
        self.assertEqual(startup._REJECTED, await asyncio.to_thread(
            startup.send_import, self.binding, self.room, self.payload,
        ))
        self.assertEqual(startup._OK, await asyncio.to_thread(startup.send_import, rotated, self.room, self.payload))
        self.assertEqual(epoch, self.rules.epoch)
        self.config.unlink()
        self.assertEqual(startup._REJECTED, await asyncio.to_thread(
            startup.send_import, rotated, self.room, b"#all Rejected.\n",
        ))
        self.assertEqual(epoch, self.rules.epoch)

    def test_client_sends_nothing_on_pin_or_room_mismatch(self):
        greeting = startup.PROTOCOL + b"0" * 64
        for cert, response in ((b"untrusted", b""), (b"pinned", greeting)):
            binding = replace(self.binding, fingerprint=hashlib.sha256(b"pinned").hexdigest())
            with (patch.object(startup.socket, "create_connection"),
                  patch.object(startup.ssl, "SSLContext") as tls):
                connection = tls.return_value.wrap_socket.return_value.__enter__.return_value
                connection.getpeercert.return_value = cert
                connection.recv.return_value = response
                self.assertEqual(startup._REJECTED, startup.send_import(binding, self.room, self.payload))
                connection.sendall.assert_not_called()


if __name__ == "__main__":
    unittest.main()
