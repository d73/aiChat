"""Review Python writer sites alongside the lexical, cross-language inventory."""
import ast
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]
MAP = ROOT / "aiChat/docs/gradual/writer-sites.txt"
SPECIFIC = set("""
review create_job update_title update_status update_assignee update_waiting_on set_wait_target
request_reopen decide_reopen close_as_peer transition_job update_handoff_policy
quota_handoff_action reconcile_quota_pauses configure_quota_handoffs save_quota_grace
resolve_restart_waits bind_wait_wake finish_wait_wake tick_watchdog watchdog_action
deliver_watchdog_wake set_decision_cards decision_answer_guard reconcile_decision_cards
set_message_pin delete_message resolve_message add_message rename_channel expire_archives
record_guard_review post_message_sync restore_job restore_message restore_updated_at
""".split())
GENERIC = set("create delete assign accept decline reorder rotate _save _jobs post_message".split())
FILES = set("write_text write_bytes rename replace unlink open save copyfile move atomic_write_text".split())


def key(node):
    return ast.unparse(node)


def sites(source):
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    aliases = {"jobs", "_jobs", "job_store", "jobs_store", "_repository", "job_repo",
               "job_service", "JobStore", "JobRepository", "require_jobs", "get_jobs",
               "job_gateway", "gateway", "_store", "_job_store", "_posts", "commands",
               "maintenance", "JobGateway", "LegacyWriterCommands", "LegacyWaitCommands",
               "LegacyLifecycleCommands"}
    paths = set()
    bindings = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for item in node.names:
                if item.name in aliases:
                    aliases.add(item.asname or item.name)
        elif isinstance(node, ast.Assign):
            bindings.extend((target, node.value) for target in node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr, ast.For, ast.AsyncFor)):
            bindings.append((node.target, node.iter if isinstance(node, (ast.For, ast.AsyncFor)) else node.value))

    def related(expr, names):
        return any((isinstance(part, ast.Name) and part.id in names)
                   or (isinstance(part, ast.Attribute) and part.attr in names)
                   for part in ast.walk(expr))

    def job_path(expr):
        return related(expr, paths) or any(isinstance(part, ast.Constant)
            and isinstance(part.value, str) and "jobs.json" in part.value for part in ast.walk(expr))

    # Conservative across scopes. Catch chained assignments and mixed rotation loops.
    while True:
        before = len(aliases), len(paths)
        for target, value in bindings:
            if value is None:
                continue
            name = target.attr if isinstance(target, ast.Attribute) else key(target)
            if related(value, aliases):
                aliases.add(name)
            if job_path(value):
                paths.add(name)
        if before == (len(aliases), len(paths)):
            break

    for node in ast.walk(tree):
        parent = parents.get(node)
        if isinstance(node, ast.Attribute):
            if node.attr not in SPECIFIC and not (node.attr in GENERIC and related(node.value, aliases)):
                continue
            site = parent if isinstance(parent, ast.Call) and parent.func is node else node
        elif isinstance(node, ast.Call):
            name = key(node.func).split(".")[-1]
            if not (name in {"_copy_verified", "JobStore", "JobRepository"} or (name in FILES and job_path(node)) or
                    (name in aliases and isinstance(node.func, ast.Name)) or
                    (name == "getattr" and node.args and related(node.args[0], aliases))):
                continue
            site = node
        else:
            continue
        scope = []
        current = site
        while current in parents:
            current = parents[current]
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scope.append(current.name)
        yield ".".join(reversed(scope)) + " " + key(site)


def inventory():
    files = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.py"],
        cwd=ROOT).decode().split("\0")
    for name in sorted(set(files)):
        path = ROOT / name
        if "tests" in Path(name).parts or not path.is_file():
            continue
        for entry in sorted(sites(path.read_text(encoding="utf-8-sig"))):
            yield name + " " + entry


class WriterSites(unittest.TestCase):
    def test_snapshot(self):
        self.maxDiff = None
        self.assertEqual(MAP.read_text(encoding="utf-8").splitlines(), list(inventory()))

    def test_aliases_and_callbacks(self):
        source = """
from aichat.jobs.jobs import JobStore as Backend
def write(path):
    first = Backend(path)
    second = first
    callback = second.delete
    for item in (messages, second):
        item.rotate(limits, now)
    second._jobs[0]['title'] = 'edit'
    getattr(second, action)()
    dst = root / 'jobs.json'
    dst.write_text(payload)
"""
        found = list(sites(source))
        for token in ("Backend(path)", "second.delete", "item.rotate(limits, now)",
                      "second._jobs", "getattr(second, action)", "dst.write_text(payload)"):
            self.assertIn("write " + token, found)

    def test_generic_writer_receivers(self):
        for receiver in ("app.state.job_gateway", "self._store", "self._job_store",
                         "self._posts", "maintenance", "LegacyWriterCommands(source)"):
            for operation in ("create", "delete", "reorder", "rotate", "post_message"):
                with self.subTest(receiver=receiver, operation=operation):
                    source = f"def apply(): lazy = {receiver}; callback = lazy.{operation}"
                    self.assertIn(f"apply lazy.{operation}", list(sites(source)))

    def test_same_count_substitution(self):
        original = "def restore(): jobs.delete(one)"
        for change in (original.replace("restore", "other"), original.replace("one", "two")):
            self.assertNotEqual(list(sites(original)), list(sites(change)))

    def test_offline_site_boundaries(self):
        # Inspect syntax only. Never import or run an installation migration.
        def function(path, name):
            tree = ast.parse((ROOT / path).read_text(encoding="utf-8-sig"))
            return next(node for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == name)

        def under(fn, manager):
            return next(node for node in ast.walk(fn) if isinstance(node, ast.With)
                        and any(key(item.context_expr).startswith(manager) for item in node.items))

        split = function("TermGrid/backend/migrate_chat.py", "migrate")
        staged = under(split, "tempfile.TemporaryDirectory")
        self.assertTrue(any(isinstance(node, ast.If) and key(node.test) == "target.exists()"
                            and isinstance(node.body[0], ast.Raise) and node.lineno < staged.lineno
                            for node in split.body))
        self.assertIn("home = Path(temp) / 'aiChat'", key(staged))
        self.assertIn("data = home / 'data'", key(staged))
        self.assertIn("save(data / 'jobs.json', jobs)", key(staged))
        self.assertIn("jobs.json.next-id", key(staged))

        harness = function("TermGrid/tooling/managed_team_check.py", "main")
        temporary = under(harness, "tempfile.TemporaryDirectory")
        self.assertIn("root = Path(folder)", key(temporary))
        self.assertIn("room = Room(root,", key(temporary))

        layout = function("aiChat/tools/migrate_install_layout.py", "migrate")
        locked = under(layout, "installation_control_lock")
        self.assertEqual(key(locked.body[0]), "check_offline(root, name)")
        self.assertIn("archive(original, name, stage)", key(locked))
        self.assertIn("_copy_verified(original, stage, backup)", key(locked))
