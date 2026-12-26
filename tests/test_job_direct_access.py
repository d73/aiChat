"""G0.1 baseline. Review additions against docs/gradual/jobs.md before updating."""
from collections import Counter
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]
BASELINE = ROOT / "aiChat/docs/gradual/direct-access.txt"
ACCESS = re.compile(
    r"jobs\.json|\b(?:JobStore|JobRepository|aichat\.jobs\.(?:jobs|repository))\b"
    r"|\b(?:require_jobs|get_jobs|_jobs)\s*\(\s*\)(?:\.\w+)?"
    r"|\b(?:(?<!aichat\.)_?jobs|_?repository|_?jobs?_store|_?job_repo(?:sitory)?|jobsStore|jobStore)\s*\.\s*\w+"
    r"|\b(?:_?store|_?repo|_?repository)\.(?:list_all|get_messages|add_message|update_status|close_as_peer|update_waiting_on|set_wait_target|assign|create_job|tick_watchdog)\b",
    re.I,
)


def inventory():
    names = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT
    ).decode().split("\0")
    for name in sorted(set(names)):
        path = ROOT / name
        if path.suffix.lower() not in {".py", ".js", ".ts", ".mjs", ".html", ".ps1", ".cs", ".sh", ".cmd", ".bat"}:
            continue
        if "tests" in path.relative_to(ROOT).parts or not path.is_file():
            continue
        pattern = ACCESS if path.suffix == ".py" else re.compile(r"jobs\.json|\b(?:JobStore|JobRepository|jobsStore|jobStore)\b", re.I)
        hits = Counter(re.sub(r"\s+", "", m[0]) for m in pattern.finditer(path.read_text(encoding="utf-8-sig")))
        for token, count in sorted(hits.items()):
            yield f"{name} {token} {count}"


class DirectAccess(unittest.TestCase):
    def test_inventory(self):
        self.maxDiff = None
        self.assertEqual(BASELINE.read_text(encoding="utf-8").splitlines(), list(inventory()))

    def test_examples(self):
        for example in ("JobStore(path)", "JobRepository(path)", "ctx.require_jobs().get(i)",
                        "self.jobs.update_title(i)", "data / 'jobs.json'", "jobs_store.list_all()"):
            self.assertRegex(example, ACCESS)
