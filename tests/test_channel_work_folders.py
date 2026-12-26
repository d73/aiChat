"""Channel folder lifecycle, authorization and read-only Git validation."""

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

from aichat.common.subprocess_helpers import run_hidden
from aichat.server import app, channel_work_folders as folders, mcp_bridge


class ChannelWorkFolderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings_file = self.root / "settings.json"
        self.settings = {"channels": ["general", "system", "ops", "release"], "archived_channels": []}
        self.headers = {"X-Session-Token": "fixture-session"}
        store = Mock()
        store.channel_activity.return_value = {}
        self.enterContext(patch.multiple(
            app, room_settings=self.settings, session_token="fixture-session", config={},
            store=store, agents=None, _broadcast=AsyncMock(), _rename_channel_references=Mock(),
            _settings_path=lambda: self.settings_file,
        ))
        self.enterContext(patch.multiple(mcp_bridge, room_settings=self.settings, registry=None))
        app._channel_work_folders.load()
        self.real_launcher = folders.launch_explorer
        self.launcher = self.enterContext(patch.object(folders, "launch_explorer"))

    async def asyncSetUp(self):
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.app, client=("127.0.0.1", 12345)),
            base_url="http://127.0.0.1:8338",
        ))

    async def test_creation_links_only_matching_git_roots(self):
        root = self.root / "Documents" / "Github"
        repo = root / "LoL"
        repo.mkdir(parents=True)
        run_hidden(["git", "init", "-q", str(repo)], check=True, timeout=10)
        (root / "plain").mkdir()
        (root / "broken" / ".git").mkdir(parents=True)
        self.settings["work_folder"] = {"ops": str(self.root)}
        with patch.object(Path, "home", return_value=self.root):
            for name in ("lol", "plain", "broken", "lo", "ops"):
                await app._handle_channel_event({"type": "channel_create", "name": name})
                self.assertIn(name, self.settings["channels"])
        saved = json.loads(self.settings_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["work_folder"], {"ops": str(self.root), "lol": str(repo.resolve())})

    async def entries(self):
        response = await self.client.get("/api/channel-work-folders", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.json()["channels"]

    async def payload(self, path, channel="ops"):
        return {"channel": channel, "revision": (await self.entries())[channel]["revision"], "path": path}

    async def edit(self, path, *, save=False, channel="ops"):
        method, suffix = ("PUT", "") if save else ("POST", "/validate")
        return await self.client.request(
            method, "/api/channel-work-folders" + suffix, json=await self.payload(path, channel), headers=self.headers,
        )

    async def test_operator_gate_refuses_agents_and_unverified_clients_before_validation(self):
        body = await self.payload(str(self.root))
        for headers in ({}, {"X-Session-Token": "wrong"},
                        self.headers | {"Authorization": "Bearer fixture-agent"},
                        self.headers | {"X-Agent-Token": "fixture-agent"},
                        self.headers | {"Origin": "http://example.invalid"},
                        self.headers | {"X-Forwarded-For": "127.0.0.1"}):
            with self.subTest(headers=tuple(headers)), patch.object(folders, "inspect_folder") as inspect:
                for method, suffix in (("POST", "/validate"), ("PUT", "")):
                    response = await self.client.request(
                        method, "/api/channel-work-folders" + suffix, json=body, headers=headers,
                    )
                    self.assertEqual(response.status_code, 403)
                denied = await self.client.get("/api/channel-work-folders", headers=headers)
                self.assertEqual(denied.status_code, 403)
                inspect.assert_not_called()
        self.assertNotIn("work_folder", self.settings)

    async def open_link(self, body, headers=None):
        return await self.client.post(
            "/api/channel-work-folders/open", json=body,
            headers=self.headers if headers is None else headers,
        )

    async def open_payload(self, path=None):
        if path is not None:
            self.settings["work_folder"] = {"ops": str(path)}
        return {"channel": "ops", "revision": (await self.entries())["ops"]["revision"]}

    async def test_picker_defaults_to_github_and_preserves_unicode(self):
        home = self.root
        github = home / "Documents" / "Github"
        github.mkdir(parents=True)
        with patch.object(Path, "home", return_value=home), patch.object(folders, "run_hidden") as run:
            run.return_value.stdout = "café".encode()
            self.assertEqual(folders.pick_folder(), "café")
            self.assertEqual(run.call_args.args[0][-1], str(github))
            run.return_value.stdout = b""
            self.assertEqual(folders.pick_folder(), "")

    async def test_picker_checks_operator_revision_and_never_saves(self):
        url = "/api/channel-work-folders/pick"
        body = await self.payload("")
        del body["path"]
        with patch.object(folders, "pick_folder") as pick:
            self.assertEqual((await self.client.post(url, json=body)).status_code, 403)
            async def post(payload):
                return await self.client.post(url, json=payload, headers=self.headers)

            self.assertEqual((await post(body | {"path": "extra"})).status_code, 400)
            self.assertEqual((await post(body | {"revision": "old"})).status_code, 409)
            pick.assert_not_called()
            pick.return_value = ""
            self.assertIsNone((await post(body)).json()["path"])
            pick.return_value = str(self.root)
            self.assertEqual((await post(body)).json()["path"], str(self.root.resolve()))
            self.assertIsNone((await self.entries())["ops"]["path"])
            pick.side_effect = OSError
            self.assertEqual((await post(body)).status_code, 503)
            pick.side_effect = lambda: app._channel_work_folders.delete("ops") or ""
            self.assertEqual((await post(body)).status_code, 409)

    async def test_open_checks_operator_before_lookup(self):
        body = await self.open_payload(self.root)
        for headers in ({}, {"X-Session-Token": "wrong"},
                        self.headers | {"Authorization": "Bearer fixture-agent"},
                        self.headers | {"X-Agent-Token": "fixture-agent"},
                        self.headers | {"Origin": "http://example.invalid"},
                        self.headers | {"X-Forwarded-For": "127.0.0.1"}):
            with self.subTest(headers=tuple(headers)), patch.object(app._channel_work_folders, "matches") as matches:
                response = await self.open_link(body, headers)
                self.assertEqual(response.status_code, 403)
                matches.assert_not_called()
        self.launcher.assert_not_called()

    async def test_open_requires_exact_schema_and_current_link(self):
        body = await self.open_payload()
        for invalid in ([], {}, body | {"path": str(self.root)}, body | {"revision": 1},
                        body | {"channel": ""}):
            with self.subTest(body=invalid):
                response = await self.open_link(invalid)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], folders.INVALID_OPEN)
        for stale in (body, body | {"channel": "system"}, body | {"revision": "old"}):
            response = await self.open_link(stale)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["error"], folders.STALE)
        self.launcher.assert_not_called()

    async def test_open_rechecks_authority_channel_link_and_revision_after_validation(self):
        for change, code in (("revoke", 403), ("unlink", 409), ("replace", 409),
                             ("retarget", 409), ("recreate", 409)):
            with self.subTest(change=change):
                body = await self.open_payload(self.root)
                entered, completed = asyncio.Event(), asyncio.Event()

                async def resolve(_, path):
                    self.assertEqual(path, str(self.root))
                    entered.set()
                    await completed.wait()
                    return {"status": "local", "path": path}

                with patch.object(folders.asyncio, "to_thread", side_effect=resolve):
                    with patch.object(app, "session_token", "fixture-session"):
                        pending = asyncio.create_task(self.open_link(body))
                        try:
                            await asyncio.wait_for(entered.wait(), 2)
                            if change == "revoke":
                                app.session_token = "rotated-session"
                            elif change == "unlink":
                                app._channel_work_folders.save("ops", None)
                            elif change == "replace":
                                app._channel_work_folders.save("ops", str(self.root / "other"))
                            elif change == "retarget":
                                self.settings["work_folder"]["ops"] = str(self.root / "other")
                            else:
                                app._channel_work_folders.delete("ops")
                                await self.entries()
                        finally:
                            completed.set()
                            response = await pending
                self.assertEqual(response.status_code, code)
                self.launcher.assert_not_called()

    async def test_open_rejects_remote_invalid_and_missing_folders(self):
        for path, code, message in (
            ("relative", 400, folders.INVALID),
            (r"\\server\share", 400, folders.INVALID),
            (r"\\?\C:\Windows", 400, folders.INVALID),
            (self.root / "missing", 404, folders.MISSING),
        ):
            with self.subTest(path=path):
                response = await self.open_link(await self.open_payload(path))
                self.assertEqual(response.status_code, code)
                self.assertEqual(response.json()["error"], message)
        for remote_drive in ((True,), (False, True)):
            with patch.object(folders, "_is_remote_drive", side_effect=remote_drive):
                response = await self.open_link(await self.open_payload(self.root))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], folders.INVALID)
        self.launcher.assert_not_called()

    async def test_open_passes_canonical_path_as_one_literal_argument(self):
        literal = self.root / "Folder with spaces, & (punctuation) %TEMP%"
        intermediate = self.root / "intermediate"
        literal.mkdir()
        intermediate.mkdir()
        body = await self.open_payload(intermediate / ".." / literal.name)
        before = self.settings["work_folder"].copy()
        self.launcher.side_effect = self.real_launcher
        executable = r"C:\Windows\explorer.exe"
        with (patch.object(folders, "windows_explorer", return_value=executable),
              patch.object(folders.subprocess, "Popen") as process):
            response = await self.open_link(body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "opened"})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.launcher.assert_called_once_with(str(literal.resolve()))
        process.assert_called_once_with(
            [executable, str(literal.resolve())], executable=executable, shell=False,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(self.settings["work_folder"], before)
        self.assertFalse(self.settings_file.exists())
        self.assertEqual((await self.entries())["ops"]["revision"], body["revision"])

    async def test_failed_dispatch_has_its_own_error_and_never_retries(self):
        body = await self.open_payload(self.root)
        self.launcher.side_effect = OSError("fixture failure")
        response = await self.open_link(body)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], folders.OPEN_FAILED)
        self.launcher.assert_called_once_with(str(self.root.resolve()))

    async def test_operator_snapshot_includes_double_click_interval(self):
        with patch.object(folders, "double_click_time_ms", return_value=700):
            response = await self.client.get("/api/channel-work-folders", headers=self.headers)
        self.assertEqual(response.json()["double_click_ms"], 700)

    async def test_rejects_nonlocal_missing_and_nondirectory_paths(self):
        file = self.root / "file.txt"
        file.write_text("literal", encoding="utf-8")
        for value, message in (
            ("relative", folders.INVALID), (r"C:relative", folders.INVALID),
            (r"\\server\share", folders.INVALID), ("//server/share", folders.INVALID),
            (r"\\?\C:\Windows", folders.INVALID), (r"\\.\NUL", folders.INVALID),
            (str(self.root / "missing"), folders.MISSING), (str(file), folders.INVALID),
        ):
            for save in (False, True):
                with self.subTest(value=value, save=save):
                    response = await self.edit(value, save=save)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json()["error"], message)
        self.assertNotIn("work_folder", self.settings)

    async def test_load_save_rename_archive_delete_and_unlink_with_private_settings(self):
        self.settings_file.write_text(json.dumps(self.settings), encoding="utf-8")
        self.settings["work_folder"] = {"ops": "stale-data-from-prior-load"}
        app._load_settings()
        self.assertIsNone((await self.entries())["ops"]["path"])
        self.assertNotIn("system", await self.entries())
        self.assertIn("general", await self.entries())

        plain = self.root / "flat $(literal)"
        plain.mkdir()
        file = plain / "keep.txt"
        file.write_text("unchanged", encoding="utf-8")
        before = (hashlib.sha256(file.read_bytes()).digest(), file.stat().st_mtime_ns, plain.stat().st_mtime_ns)
        response = await self.edit(str(plain), save=True)
        self.assertEqual(response.json()["status"], "local")
        self.assertEqual(response.json()["path"], str(plain.resolve()))
        self.assertEqual(json.loads(self.settings_file.read_text("utf-8"))["work_folder"], {"ops": str(plain.resolve())})
        self.assertEqual(before, (hashlib.sha256(file.read_bytes()).digest(), file.stat().st_mtime_ns,
                                  plain.stat().st_mtime_ns))
        self.assertNotIn("work_folder", app._settings_payload())
        self.assertNotIn("work_folder", (await self.client.get("/api/settings", headers=self.headers)).json())

        await app._handle_channel_event({"type": "channel_rename", "old_name": "ops", "new_name": "renamed"})
        self.assertEqual((await self.entries())["renamed"]["path"], str(plain.resolve()))
        await app._handle_channel_event({"type": "channel_archive", "name": "renamed"})
        self.assertEqual((await self.entries())["renamed"]["path"], str(plain.resolve()))
        file.unlink()
        plain.rmdir()
        missing = await self.edit(str(plain), channel="renamed")
        self.assertEqual(missing.json()["error"], folders.MISSING)
        self.assertEqual((await self.entries())["renamed"]["path"], str(plain.resolve()))

        self.assertEqual((await self.edit("", save=True, channel="renamed")).json()["status"], "empty")
        self.assertIsNone((await self.entries())["renamed"]["path"])
        self.assertNotIn("work_folder", json.loads(self.settings_file.read_text("utf-8")))
        await self.edit(str(self.root), save=True, channel="renamed")
        await app._handle_channel_event({"type": "channel_delete", "name": "renamed"})
        self.assertNotIn("renamed", await self.entries())
        self.assertNotIn("work_folder", json.loads(self.settings_file.read_text("utf-8")))

    async def test_rename_delete_and_recreate_fence_in_flight_validation_and_save(self):
        for save, change in ((False, "rename"), (True, "delete")):
            with self.subTest(save=save, change=change):
                entered, completed = asyncio.Event(), asyncio.Event()
                body = await self.payload(str(self.root))
                async def inspect_in_flight(func, *args):
                    if func is not folders.inspect_folder:
                        return func(*args)
                    entered.set()
                    await completed.wait()
                    return {"status": "local", "path": str(self.root)}

                method, suffix = ("PUT", "") if save else ("POST", "/validate")
                with patch.object(folders.asyncio, "to_thread", side_effect=inspect_in_flight):
                    pending = asyncio.create_task(self.client.request(
                        method, "/api/channel-work-folders" + suffix, json=body, headers=self.headers,
                    ))
                    try:
                        await asyncio.wait_for(entered.wait(), 2)
                        if change == "rename":
                            await app._handle_channel_event(
                                {"type": "channel_rename", "old_name": "ops", "new_name": "other"},
                            )
                        else:
                            await app._handle_channel_event({"type": "channel_delete", "name": "ops"})
                        await app._handle_channel_event({"type": "channel_create", "name": "ops"})
                        self.assertNotEqual((await self.entries())["ops"]["revision"], body["revision"])
                    finally:
                        completed.set()
                        response = await pending
                self.assertEqual(response.status_code, 409)
                self.assertIsNone((await self.entries())["ops"]["path"])
                self.assertNotIn("work_folder", self.settings)

    async def test_save_revalidates_folder_and_preserves_path_after_failed_write(self):
        plain = self.root / "flat"
        plain.mkdir()
        valid = await self.edit(str(plain))
        self.assertEqual(valid.status_code, 200)
        plain.rmdir()
        self.assertEqual((await self.edit(str(plain), save=True)).status_code, 400)

        await self.edit(str(self.root), save=True)
        with patch.object(app, "_save_settings", side_effect=OSError("fixture write failure")):
            self.assertEqual((await self.edit("", save=True)).status_code, 503)
        self.assertEqual((await self.entries())["ops"]["path"], str(self.root.resolve()))

    async def test_git_branch_and_detached_worktree_keep_contents_and_mtimes(self):
        git = shutil.which("git")
        self.assertIsNotNone(git, "Git is required for worktree parity")
        repo = self.root / "repo"
        detached = self.root / "detached"
        repo.mkdir()

        def run(*args):
            return run_hidden(
                [git, "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgsign=false", *args],
                # Preserve empty Git config values after patch.dict restores os.environ on Windows.
                env=os.environ.copy(),
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15,
            )

        run("init", "-b", "topic")
        run("commit", "--allow-empty", "-m", "fixture")
        run("worktree", "add", "--detach", str(detached), "HEAD")

        def snapshot(path):
            return {entry.relative_to(path): (entry.stat().st_mtime_ns,
                                              hashlib.sha256(entry.read_bytes()).digest() if entry.is_file() else None)
                    for entry in (path, *path.rglob("*"))}

        before = snapshot(self.root)
        first = await self.edit(str(repo), save=True)
        self.assertEqual((first.json()["status"], first.json()["branch"]), ("git", "topic"))
        second = await self.edit(str(detached), save=True)
        self.assertEqual((second.json()["status"], second.json()["detached"]), ("git", True))
        after = snapshot(self.root)
        # The room writes settings beside the folders. Filter that file and its parent timestamp.
        for name in (Path("."), Path("settings.json")):
            before.pop(name, None)
            after.pop(name, None)
        self.assertEqual(before, after)

        with patch.object(folders.shutil, "which", return_value=None):
            self.assertEqual((await self.edit(str(repo), save=True)).json()["status"], "local")
        with patch.object(folders, "run_hidden", side_effect=subprocess.TimeoutExpired("git", 1.5)):
            self.assertEqual((await self.edit(str(repo), save=True)).json()["status"], "local")

    async def test_multiple_links_and_independent_markdown(self):
        url = "/api/channel-work-folders"
        second = self.root / "second"
        second.mkdir()
        paths = [str(self.root.resolve()), str(second.resolve())]
        text = "# Review\nUse both folders. ✓"
        body = {"channel": "ops", "revision": (await self.entries())["ops"]["revision"],
                "paths": paths, "instructions": text}
        self.assertEqual((await self.client.put(url + "/context", json=body)).status_code, 403)
        for invalid in ([paths[0], paths[0]], [paths[0], "relative"], "not an array"):
            response = await self.client.put(url + "/context", headers=self.headers, json=body | {"paths": invalid})
            self.assertEqual(response.status_code, 400)
        self.assertEqual((await self.client.put(url + "/context", json=body, headers=self.headers)).status_code, 200)
        self.assertEqual((await self.client.put(url + "/context", json=body, headers=self.headers)).status_code, 409)
        app._load_settings()
        entry = (await self.entries())["ops"]
        self.assertEqual(entry["paths"], paths)
        self.assertTrue(entry["has_instructions"])
        self.assertNotIn("work_folder", app._settings_payload())
        files = list((self.root / "channel-instructions").glob("*.md"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_text(encoding="utf-8"), text)
        params = {"channel": "ops", "revision": entry["revision"]}
        self.assertEqual((await self.client.get(url + "/instructions", params=params)).status_code, 403)
        response = await self.client.get(url + "/instructions", params=params, headers=self.headers)
        self.assertEqual(response.json()["instructions"], text)
        self.assertEqual((await self.open_link(params | {"index": 1})).status_code, 200)
        self.launcher.assert_called_once_with(paths[1])
        self.assertEqual((await self.open_link(params | {"index": -1})).status_code, 400)
        self.assertEqual((await self.open_link(params | {"index": 2})).status_code, 409)
        with patch.object(mcp_bridge, "_authenticated_instance", return_value={"name": "agent"}), \
                patch("aichat.paths.config_dir", return_value=self.root):
            result = json.loads(mcp_bridge.chat_channel_work_folder("ops"))
            self.assertEqual(result["work_folders"], paths)
            self.assertEqual(result["work_folder"], paths[0])
            self.assertEqual(result["instructions"], text)
        await app._handle_channel_event({"type": "channel_rename", "old_name": "ops", "new_name": "renamed"})
        entry = (await self.entries())["renamed"]
        self.assertEqual(entry["paths"], paths)
        body.update(channel="renamed", revision=entry["revision"], paths=[])
        response = await self.client.put(url + "/context", headers=self.headers, json=body)
        self.assertEqual(response.status_code, 200)
        entry = (await self.entries())["renamed"]
        self.assertTrue(entry["has_instructions"])
        self.assertEqual(entry["paths"], [])
        body.update(revision=entry["revision"], instructions="Updated")
        with patch.object(app._channel_work_folders, "save_settings", side_effect=OSError()):
            self.assertEqual((await self.client.put(url + "/context", headers=self.headers, json=body)).status_code, 503)
        self.assertEqual(files[0].read_text(encoding="utf-8"), text)
        await app._handle_channel_event({"type": "channel_delete", "name": "renamed"})
        self.assertFalse(files[0].exists())
        self.assertTrue(second.is_dir())

    async def test_mcp_requires_auth_and_reads_only_explicit_channel_metadata(self):
        await self.edit(str(self.root), save=True)
        self.assertIn("authenticated", mcp_bridge.chat_channel_work_folder("ops"))
        with patch.object(mcp_bridge, "_authenticated_instance", return_value={"name": "fixture-agent"}):
            self.assertEqual(json.loads(mcp_bridge.chat_channel_work_folder("Ops")),
                             {"channel": "ops", "work_folder": str(self.root.resolve())})
            self.assertEqual(json.loads(mcp_bridge.chat_channel_work_folder("release")),
                             {"channel": "release", "work_folder": None})
            self.assertIn("unknown channel", mcp_bridge.chat_channel_work_folder("unknown"))
            self.assertEqual(json.loads(mcp_bridge.chat_channels()), self.settings["channels"])
