from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dchatroom.server import run
from dchatroom.server.rules import RuleStore
from dchatroom.server.startup_rules_import import MAX_RULE_BYTES, apply_rules_file
from dchatroom.server.store import MessageStore


FIXTURE = Path(__file__).with_name("fixtures") / "startup-rules-v1.txt"


class RuleStartupTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.saved_path = self.folder / "rules.json"
        self.source = self.folder / "startup & %RULES% (!).txt"
        self.rules = RuleStore(str(self.saved_path))
        self.messages = MessageStore(str(self.folder / "messages.jsonl"))
        self.events = []
        self.messages.on_message(self.events.append)

    def apply(self, text):
        self.source.write_bytes(text.encode("utf-8"))
        apply_rules_file(self.source, self.rules, self.messages)

    def test_restore_reorders_retags_removes_and_preserves_epoch_on_identical_input(self):
        self.rules.propose("Run assigned checks.", "operator", initial_status="active")
        self.rules.propose("Remove this.", "operator", initial_status="active")
        self.rules.propose("Report blockers.", "operator", initial_status="active")
        text = FIXTURE.read_text(encoding="utf-8")
        self.apply("\ufeff" + text.replace("\n", "\r\n"))
        epoch = self.rules.epoch
        self.assertEqual(text, RuleStore(str(self.saved_path)).export_text())
        self.assertEqual(dict(epoch=epoch, added=1, removed=1, changed=2),
                         self.events[-1]["system_event"]["rules_import"])
        previous = self.saved_path.read_bytes()
        self.apply(text)
        self.assertEqual(epoch, self.rules.epoch)
        self.assertEqual(previous, self.saved_path.read_bytes())
        self.assertEqual(dict(epoch=epoch, added=0, removed=0, changed=0),
                         self.events[-1]["system_event"]["rules_import"])

    def test_input_failures_keep_prior_snapshot(self):
        self.apply("#all Existing rule.\n")
        previous = self.saved_path.read_bytes()
        paths = [(self.source.name, "absolute path"), (self.folder, "regular file"),
                 (self.folder / "missing.txt", "missing or could not be read")]
        for path, message in paths:
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, message):
                apply_rules_file(Path(path), self.rules, self.messages)
        for payload, message in ((b"\xff", "not valid UTF-8"),
                                 (b"x" * (MAX_RULE_BYTES + 1), "exceeds 256 KiB"),
                                 (b"invalid\n", "text or the existing rules list is invalid")):
            self.source.write_bytes(payload)
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                apply_rules_file(self.source, self.rules, self.messages)
        with patch("dchatroom.server.startup_rules_import.os.open", side_effect=PermissionError):
            with self.assertRaisesRegex(RuntimeError, "missing or could not be read"):
                apply_rules_file(self.source, self.rules, self.messages)
        self.assertEqual(previous, self.saved_path.read_bytes())
        self.assertEqual(1, len(self.events))

    def test_write_failure_and_stale_epoch_keep_prior_snapshot(self):
        self.apply("#all Existing rule.\n")
        previous = self.saved_path.read_bytes()
        epoch = self.rules.epoch
        with patch.object(self.rules, "_write_snapshot", side_effect=OSError):
            with self.assertRaisesRegex(RuntimeError, "could not be saved"):
                self.apply("#all Different rule.\n")
        preview = self.rules.preview_text("#all Different rule.\n")
        with patch.object(self.rules, "preview_text", return_value=dict(preview, epoch=epoch - 1)):
            with self.assertRaisesRegex(RuntimeError, "changed during startup import"):
                self.apply("#all Different rule.\n")
        self.assertEqual(previous, self.saved_path.read_bytes())
        self.assertEqual(epoch, self.rules.epoch)
        self.assertEqual(1, len(self.events))

    def test_failed_audit_reports_accepted_rules(self):
        text = FIXTURE.read_text(encoding="utf-8")
        with patch.object(self.messages, "append_system_event", side_effect=OSError):
            with self.assertRaisesRegex(RuntimeError, "Rules were accepted, but the room system event"):
                self.apply(text)
        self.assertEqual(text, RuleStore(str(self.saved_path)).export_text())
        self.assertEqual([], self.events)

    @unittest.skipUnless(os.name == "nt", "Windows batch wrapper")
    def test_batch_restart_forwards_literal_path_without_losing_script_path(self):
        scripts = self.folder / "wrapper & tests"
        scripts.mkdir()
        wrapper = scripts / "restart.bat"
        shutil.copyfile(FIXTURE.parents[2] / "windows" / "restart.bat", wrapper)
        (scripts / "server_ctl.ps1").write_text(
            'param([string]$Action, [string]$RulesFile)\n'
            '[pscustomobject]@{ action = $Action; rules = $RulesFile } | ConvertTo-Json -Compress\n'
            'if ($RulesFile) { exit 7 }\n', encoding="utf-8",
        )
        rules = self.folder / "rule & ! ^ (two).txt"
        for args, expected, source in (
            ("--no-pause", 0, ""),
            (f'--no-pause --rules-file "{rules}"', 7, str(rules)),
            (f'--rules-file "{rules}" --no-pause', 7, str(rules)),
        ):
            with self.subTest(args=args):
                command = f'cmd.exe /d /s /v:off /c ""{wrapper}" {args}"'
                result = subprocess.run(command, cwd=self.folder, stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True, timeout=10,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(expected, result.returncode, result.stdout + result.stderr)
                self.assertEqual(dict(action="restart", rules=source),
                                 json.loads(result.stdout.splitlines()[0]))

    def test_cli_parses_absolute_path_as_one_value_and_rejects_removed_transport(self):
        with patch("sys.argv", ["run.py", "--rules-file", str(self.source)]):
            self.assertEqual(self.source, run._parse_args().rules_file)
        with patch("sys.argv", ["run.py"]):
            self.assertIsNone(run._parse_args().rules_file)
        with patch("sys.argv", ["run.py", "--import-rules-stdin"]), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as rejected:
                run._parse_args()
        self.assertEqual(2, rejected.exception.code)


if __name__ == "__main__":
    unittest.main()
