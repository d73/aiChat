import asyncio
import copy
import json
import sys
import tempfile
import unittest
from starlette.datastructures import Headers
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from fastapi import WebSocketDisconnect

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aichat.server import app
from aichat.server.store import MessageStore


class SettingsLoadTests(unittest.TestCase):
    def setUp(self):
        self._saved = copy.deepcopy(app.room_settings)
        self.addCleanup(setattr, app, "_loaded_pill_order_names", app._loaded_pill_order_names)
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "settings.json"
        patcher = mock.patch.object(app, "_settings_path", return_value=self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        app.room_settings.clear()
        app.room_settings.update(self._saved)
        self._tmp.cleanup()

    def test_saved_limits_use_live_bounds_and_fallbacks(self):
        for raw, expected in [
            (["oops", None, {}], [50, None, None]),
            ([" 3 ", "4", "0"], [3, 4, 0]),
            ([10001, 100, 101], [10000, 50, 100]),
            ([-1, 0, -1], [1, 1, 0]),
            (["all", 4, 10], ["all", 4, 10]),
        ]:
            with self.subTest(raw=raw):
                keys = ("history_limit", "max_agent_hops", "rules_refresh_interval")
                saved = dict(zip(keys, raw), history_default_v2=True)
                self.path.write_text(json.dumps(saved), "utf-8")
                app._load_settings()
                self.assertEqual([app.room_settings.get(k) for k in keys], expected)

    def test_legacy_all_history_still_migrates(self):
        app.room_settings.pop("history_default_v2", None)
        self.path.write_text('{"history_limit":"all"}', "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["history_limit"], 50)
        self.assertTrue(app.room_settings["history_default_v2"])

    def corrupt_copies(self):
        return sorted(p.name for p in Path(self._tmp.name).glob("settings.json.corrupt-*"))

    def test_hidden_controls_loads_allowlisted_ids_and_resets_to_visible(self):
        self.path.write_text(json.dumps({
            "hidden_controls": ["jobs-toggle", "room-menu-button", {"id": "mic"}, "jobs-toggle", "add-channel"],
        }), "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["hidden_controls"], ["jobs-toggle", "add-channel"])
        self.path.write_text(json.dumps({"hidden_controls": "jobs-toggle"}), "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["hidden_controls"], [])
        self.path.write_text(json.dumps({"hidden_controls": ["settings-toggle"]}), "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["hidden_controls"], [])
        self.path.unlink()
        app._load_settings()
        self.assertEqual(app.room_settings["hidden_controls"], [])

    def test_hidden_controls_only_accepts_operator_updates_and_keeps_other_preferences(self):
        app.room_settings.update(channels=["general"], hidden_controls=["mic"], font_size=19,
                                 ui_prefs={"attention_style": "highlight"})

        def edit(value, request_id):
            return {
                "type": "update_settings", "data": {"hidden_controls": value},
                "typography_request_id": request_id,
            }

        with mock.patch.object(app, "_away_operator", return_value=False):
            rejected = self.exchange_settings_frames([edit(["jobs-toggle"], "reject")])
        self.assertEqual(rejected[-1], {
            "type": "error", "action": "update_settings", "error": "Operator authorization required.",
        })
        self.assertEqual(app.room_settings["hidden_controls"], ["mic"])
        self.assertFalse(self.path.exists())

        with mock.patch.object(app, "_away_operator", return_value=True):
            frames = self.exchange_settings_frames([
                edit(["settings-toggle", "room-menu-button", "jobs-toggle", "jobs-toggle", 2], "hide"),
                edit("mic", "bad"),
                edit([], "show-all"),
            ])
        updates = [frame for frame in frames if frame.get("typography_request_id")]
        self.assertEqual([frame["data"]["hidden_controls"] for frame in updates],
                         [["jobs-toggle"], ["jobs-toggle"], []])
        saved = json.loads(self.path.read_text("utf-8"))
        self.assertEqual((saved["hidden_controls"], saved["font_size"]), ([], 19))
        self.assertEqual(saved["ui_prefs"], {"attention_style": "highlight"})

    def test_corrupt_file_is_kept_and_defaults_are_used(self):
        self.path.write_text('{"title": "mine", "channels": ["general", "x"', "utf-8")
        with self.assertLogs(app.log, level="WARNING"):
            app._load_settings()
        self.assertEqual(len(self.corrupt_copies()), 1)
        self.assertEqual(self.path.read_text("utf-8"), '{"title": "mine", "channels": ["general", "x"')
        self.assertEqual(app.room_settings["channels"][0], "general")

    def test_non_object_json_is_quarantined(self):
        self.path.write_text("[1, 2]", "utf-8")
        with self.assertLogs(app.log, level="WARNING"):
            app._load_settings()
        self.assertEqual(len(self.corrupt_copies()), 1)

    def test_valid_file_is_loaded_without_a_backup(self):
        self.path.write_text(json.dumps({"title": "mine", "channels": ["general", "b"]}), "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["title"], "mine")
        self.assertEqual(self.corrupt_copies(), [])

    def test_chat_font_is_restored_or_migrated(self):
        for value, expected in (
            ("open-sans", "open-sans"),
            ("roboto", "roboto"),
            ("helvetica", "helvetica"),
            ("montserrat", "montserrat"),
            ("avenir", "avenir"),
            ("mono", "mono"),
            ("sans", "open-sans"),
            ("serif", "open-sans"),
            ("unknown", "open-sans"),
            ([], "open-sans"),
            (None, "open-sans"),
        ):
            with self.subTest(value=value):
                self.path.write_text(json.dumps({"font": value}), "utf-8")
                app._load_settings()
                self.assertEqual(app.room_settings["font"], expected)

    def test_toolbar_order_loads_new_and_legacy_permutations(self):
        default = ["settings-toggle", "jobs-toggle", "inbox-toggle", "rules-toggle", "schedules-toggle",
                   "pins-toggle", "away-toggle", "help-btn"]
        custom = list(reversed(default))
        legacy = [button for button in custom if button != "away-toggle"]
        self.assertEqual(list(app.DEFAULT_TOOLBAR_ORDER), default)
        for saved, expected in (
            (custom, custom),
            ([key for key in default if key != "inbox-toggle"], default),
            (["rules-toggle", "jobs-toggle", "settings-toggle", "schedules-toggle", "pins-toggle", "help-btn"],
             ["rules-toggle", "jobs-toggle", "inbox-toggle", "settings-toggle", "schedules-toggle",
              "pins-toggle", "help-btn", "away-toggle"]),
            (legacy, [*legacy, "away-toggle"]),
            (default[:-1], default),
            ([default[0]] * len(default), default),
            ([None, *default[1:]], default),
            (["unknown", *default[1:]], default),
        ):
            with self.subTest(saved=saved):
                self.path.write_text(json.dumps({"toolbar_order": saved}), "utf-8")
                app._load_settings()
                self.assertEqual(app.room_settings["toolbar_order"], expected)

    def test_toolbar_default_returns_when_saved_order_is_removed(self):
        default = list(app.DEFAULT_TOOLBAR_ORDER)
        self.assertEqual(app.room_settings["toolbar_order"], default)
        self.path.write_text(json.dumps({"toolbar_order": list(reversed(default))}), "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["toolbar_order"], list(reversed(default)))
        self.path.write_text("{}", "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["toolbar_order"], default)

    def test_chat_font_size_is_restored_or_defaults(self):
        for stored, expected in (
            ({}, 13),
            ({"font_size": 10}, 10),
            ({"font_size": 14}, 14),
            ({"font_size": 18}, 18),
            ({"font_size": 32}, 32),
            ({"font_size": 9}, 13),
            ({"font_size": 33}, 13),
            ({"font_size": "18"}, 13),
            ({"font_size": True}, 13),
        ):
            with self.subTest(stored=stored):
                app.room_settings.pop("font_size", None)
                self.path.write_text(json.dumps(stored), "utf-8")
                app._load_settings()
                self.assertEqual(app.room_settings["font_size"], expected)

    def test_synced_options_are_validated_on_load(self):
        self.path.write_text(json.dumps({
            "agent_colors": {"claude": "#ff0000", "bad": "red", "worse": 5},
            "ui_prefs": {"attention_style": "nope", "sidebar_mode": "sidebar", "user_color": "#12345"},
        }), "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["agent_colors"], {"claude": "#ff0000"})
        self.assertEqual(app.room_settings["ui_prefs"], {})

    def test_wrong_typed_synced_options_return_to_uninitialized(self):
        self.path.write_text(json.dumps({"agent_colors": "x", "ui_prefs": []}), "utf-8")
        app._load_settings()
        self.assertNotIn("agent_colors", app.room_settings)
        self.assertNotIn("ui_prefs", app.room_settings)

    def test_attention_modes_survive_save_and_reload(self):
        for mode in ("highlight", "full-highlight", "flash"):
            with self.subTest(mode=mode):
                prefs = {"attention_style": mode, "channel_attention": "off",
                         "attention_color": "#ab0123", "composer_shortcuts": "Alt+Enter|Enter"}
                app.room_settings["ui_prefs"] = app._clean_ui_prefs(prefs)
                app._save_settings()
                app.room_settings.pop("ui_prefs")
                app._load_settings()
                self.assertEqual(app.room_settings["ui_prefs"], prefs)

    def test_per_agent_updates_keep_other_changes_and_ignore_stale_seed(self):
        app.room_settings["agent_colors"] = {"claude": "#333333", "codex": "#222222"}
        colors = app._save_agent_color_changes(
            {"codex": "#444444", "invalid": "red"}, {"claude": "#111111"},
        )
        self.assertEqual(colors, {"claude": "#333333", "codex": "#444444"})
        self.assertEqual(app._save_agent_color_changes({"codex": None}, None), {"claude": "#333333"})
        self.assertEqual(json.loads(self.path.read_text("utf-8"))["agent_colors"], {"claude": "#333333"})

    def test_uninitialized_colors_seed_once_and_apply_pending_reset(self):
        app.room_settings.pop("agent_colors", None)
        self.assertEqual(app._save_agent_color_changes(
            {"codex": None}, {"claude": "#333333", "codex": "#222222"},
        ), {"claude": "#333333"})

    def test_failed_color_write_keeps_previous_settings(self):
        previous = {"codex": "#222222"}
        app.room_settings["agent_colors"] = previous
        with mock.patch.object(app, "_save_settings", side_effect=OSError("fixture")):
            with self.assertRaises(OSError):
                app._save_agent_color_changes({"codex": "#444444"}, None)
        self.assertIs(app.room_settings["agent_colors"], previous)

    def test_theme_is_restored_or_defaults(self):
        for stored, expected in (
            ({}, ("dark", "indigo")),
            ({"theme_mode": "auto", "theme_palette": "green"}, ("auto", "green")),
            ({"theme_mode": ["light"], "theme_palette": "unknown"}, ("dark", "indigo")),
        ):
            with self.subTest(stored=stored):
                room = app.room_settings
                room.pop("theme_mode", None)
                room.pop("theme_palette", None)
                self.path.write_text(json.dumps(stored), "utf-8")
                app._load_settings()
                self.assertEqual((room["theme_mode"], room["theme_palette"]), expected)

    def exchange_settings_frames(self, events):
        frames = []
        incoming = iter(events)

        class Socket:
            query_params = {"token": "test"}
            headers = Headers({"host": "127.0.0.1:8338"})
            client = SimpleNamespace(host="127.0.0.1")

            async def accept(self):
                pass

            async def receive_text(self):
                event = next(incoming, None)
                if event is None:
                    raise WebSocketDisconnect()
                return event if isinstance(event, str) else json.dumps(event)

            async def send_text(self, data):
                frames.append(json.loads(data))

        empty = mock.Mock()
        empty.channel_activity.return_value = {}
        empty.list_all.return_value = []
        agents = mock.Mock()
        agents.get_status.return_value = {}
        router = mock.Mock()
        router.is_paused.return_value = False
        with mock.patch.multiple(
            app, session_token="test", ws_clients=set(), registry=None, config={},
            store=MessageStore(str(self.path.with_name("messages.jsonl"))),
            rules=empty, jobs=empty, schedules=empty, agents=agents, router=router,
        ):
            asyncio.run(app.websocket_endpoint(Socket()))

        return frames

    def test_color_delta_is_acknowledged_and_broadcast_over_the_socket(self):
        app.room_settings.clear()
        app.room_settings.update(channels=["general"], agent_colors={"claude": "#333333"})
        frames = self.exchange_settings_frames([
            {"type": "agent_color_changes", "request_id": 1, "changes": {"codex": "#444444"}},
        ])

        expected = {"claude": "#333333", "codex": "#444444"}
        self.assertIn({"type": "agent_colors_saved", "request_id": 1, "data": expected, "revision": 1}, frames)
        latest_settings = [f for f in frames if f["type"] == "settings"][-1]["data"]
        self.assertEqual(latest_settings["agent_colors"], expected)
        self.assertEqual(latest_settings["agent_colors_revision"], 1)

    def test_malformed_frames_do_not_drop_the_next_edit(self):
        frames = self.exchange_settings_frames([
            "{", "[" * 3000 + "]" * 3000, "1" * 9000, {"type": []},
            {"type": "update_settings", "typography_request_id": "valid", "data": {"font": "mono"}},
        ])
        self.assertEqual(frames[-1].get("typography_request_id"), "valid")
        self.assertEqual(json.loads(self.path.read_text("utf-8"))["font"], "mono")

    def test_invalid_fields_do_not_disconnect_the_operator(self):
        for bad in (
            {"type": "message", "text": None},
            {"type": "message", "text": "reply", "reply_to": []},
            {"type": "message", "text": "reply", "reply_to": 1.5},
            {"type": "message", "attachments": [False]},
            {"type": "message", "text": "bad", "channel": {}},
            {"type": "name_pending", "name": 42},
            {"type": "name_pending", "name": "agent", "label": True},
            {"type": "rule_propose", "text": "proposal", "channel": []},
        ):
            with self.subTest(bad=bad):
                frames = self.exchange_settings_frames([
                    bad, {"type": "update_settings", "typography_request_id": "ok", "data": {"font": "mono"}},
                ])
                self.assertEqual(frames[-1].get("typography_request_id"), "ok")
                self.assertTrue(any(f.get("type") == "error" and f.get("action") == bad["type"] for f in frames))

    def test_failed_edit_responds_with_saved_state_then_accepts_retry(self):
        app.room_settings["title"] = "Original"
        with mock.patch.object(app, "_save_settings", side_effect=[OSError("disk full"), None]):
            frames = self.exchange_settings_frames([
                {"type": "update_settings", "typography_request_id": "first", "data": {"title": "Failed"}},
                {"type": "update_settings", "typography_request_id": "retry", "data": {"title": "Saved"}},
            ])
        self.assertIn({"type": "error", "action": "update_settings", "error": "Could not save settings."}, frames)
        self.assertEqual([f["data"]["title"] for f in frames if "typography_request_id" in f],
                         ["Original", "Saved"])

    def test_sidebar_width_migrates_once_and_survives_restart(self):
        app.room_settings.pop("channel_sidebar_width", None)
        self.exchange_settings_frames([
            {"type": "update_settings", "data": {"seed_channel_sidebar_width": 215}},
            {"type": "update_settings", "data": {"seed_channel_sidebar_width": 333}},
        ])
        self.assertEqual(app.room_settings["channel_sidebar_width"], 215)
        self.exchange_settings_frames([
            {"type": "update_settings", "data": {"channel_sidebar_width": 270}},
            {"type": "update_settings", "data": {"ui_prefs": {"sidebar_mode": "top"}}},
            {"type": "update_settings", "data": {"seed_channel_sidebar_width": 350}},
        ])
        saved = json.loads(self.path.read_text("utf-8"))
        self.assertNotIn("seed_channel_sidebar_width", saved)
        self.assertEqual(saved["channel_sidebar_width"], 270)
        app.room_settings.pop("channel_sidebar_width")
        app._load_settings()
        self.assertEqual(app.room_settings["channel_sidebar_width"], 270)

    def test_invalid_widths_never_replace_valid_edits_or_survive_loading(self):
        for value in (None, True, 139, 401, "270", 271.5, [], {}):
            with self.subTest(value=value):
                self.path.write_text(json.dumps({"channel_sidebar_width": value}), "utf-8")
                app._load_settings()
                self.assertNotIn("channel_sidebar_width", app.room_settings)
                app.room_settings["channel_sidebar_width"] = 140
                app._update_room_settings({"channel_sidebar_width": value})
                self.assertEqual(app.room_settings["channel_sidebar_width"], 140)

    def test_chat_typography_is_persisted_and_acknowledged_over_the_socket(self):
        frames = self.exchange_settings_frames([
            {"type": "update_settings", "typography_request_id": "1-1", "data": {"font": "mono"}},
            {"type": "update_settings", "typography_request_id": "1-2", "data": {"font_size": 20}},
            {"type": "update_settings", "typography_request_id": "1-3", "data": {"font_size": 99}},
        ])

        responses = [frame for frame in frames if "typography_request_id" in frame]
        self.assertEqual([frame["typography_request_id"] for frame in responses], ["1-1", "1-2", "1-3"])
        self.assertEqual(responses[0]["data"]["font"], "mono")
        self.assertEqual(responses[1]["data"]["font_size"], 20)
        self.assertEqual(responses[2]["data"]["font_size"], 20)
        saved = json.loads(self.path.read_text("utf-8"))
        self.assertEqual((saved["font"], saved["font_size"]), ("mono", 20))

    def test_theme_edits_save_independently_and_reject_invalid_values(self):
        frames = self.exchange_settings_frames([
            {"type": "update_settings", "data": {"theme_mode": "light"}, "typography_request_id": "2-1"},
            {"type": "update_settings", "data": {"theme_palette": "amber"}, "typography_request_id": "2-2"},
            {"type": "update_settings", "data": {"theme_mode": "bad", "theme_palette": []}},
        ])

        responses = [frame for frame in frames if "typography_request_id" in frame]
        self.assertEqual([frame["typography_request_id"] for frame in responses], ["2-1", "2-2"])
        self.assertEqual(responses[0]["data"]["theme_mode"], "light")
        self.assertEqual(responses[1]["data"]["theme_palette"], "amber")
        saved = json.loads(self.path.read_text("utf-8"))
        self.assertEqual((saved["theme_mode"], saved["theme_palette"]), ("light", "amber"))

    def test_toolbar_order_writes_and_validates_without_changing_other_settings(self):
        default = list(app.DEFAULT_TOOLBAR_ORDER)
        custom = list(reversed(default))
        legacy = [button for button in custom if button != "away-toggle"]
        app.room_settings.update(font_size=19, theme_mode="light")
        frames = self.exchange_settings_frames([
            {"type": "update_settings", "data": {"toolbar_order": legacy}, "typography_request_id": "toolbar-legacy"},
            {"type": "update_settings", "data": {"toolbar_order": custom}, "typography_request_id": "toolbar-1"},
            {"type": "update_settings", "data": {"toolbar_order": []}, "typography_request_id": "toolbar-2"},
        ])
        responses = [frame for frame in frames if "typography_request_id" in frame]
        self.assertEqual(
            [frame["data"]["toolbar_order"] for frame in responses],
            [[*legacy, "away-toggle"], custom, custom],
        )
        saved = json.loads(self.path.read_text("utf-8"))
        self.assertEqual((saved["toolbar_order"], saved["font_size"], saved["theme_mode"]), (custom, 19, "light"))
        app.room_settings["toolbar_order"] = default
        app._load_settings()
        self.assertEqual(app.room_settings["toolbar_order"], custom)

    def test_approved_chat_fonts_round_trip_and_invalid_fonts_keep_the_selection(self):
        fonts = ("roboto", "helvetica", "montserrat", "avenir", "mono", "sans", "open-sans", "montserrat")
        frames = self.exchange_settings_frames([
            {"type": "update_settings", "typography_request_id": str(index), "data": {"font": font}}
            for index, font in enumerate((*fonts, "unknown", ["not-a-font"]))
        ])
        choices = [frame["data"]["font"] for frame in frames if "typography_request_id" in frame]
        self.assertEqual(choices, [
            "roboto", "helvetica", "montserrat", "avenir", "mono", "open-sans",
            "open-sans", "montserrat", "montserrat", "montserrat",
        ])
        self.assertEqual(json.loads(self.path.read_text("utf-8"))["font"], "montserrat")
        app.room_settings["font"] = "open-sans"
        app._load_settings()
        self.assertEqual(app.room_settings["font"], "montserrat")

    def test_agent_pill_order_validates_and_persists_stable_ids(self):
        left, right = "a" * 32, "b" * 32
        self.path.write_text(json.dumps({"agent_pill_order": [left, "bad"], "font_size": 19}), "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["agent_pill_order"], [])
        frames = self.exchange_settings_frames([
            {"type": "update_settings", "data": {"agent_pill_order": [right, left, right]},
             "typography_request_id": "3-1"},
            {"type": "update_settings", "data": {"agent_pill_order": {"0": left}}},
            {"type": "update_settings", "data": {"agent_pill_order": [left, 7]}},
        ])
        acknowledged = next(frame for frame in frames if frame.get("typography_request_id") == "3-1")
        self.assertEqual(acknowledged["data"]["agent_pill_order"], [right, left])
        saved = json.loads(self.path.read_text("utf-8"))
        self.assertEqual(saved["agent_pill_order"], [right, left])
        self.assertEqual(saved["font_size"], 19)
        app.room_settings.pop("agent_pill_order")
        app._load_settings()
        self.assertEqual(app.room_settings["agent_pill_order"], [right, left])

    def test_load_keeps_agent_pill_order_after_removing_retired_virtual_pills(self):
        left, right = "a" * 32, "b" * 32
        saved = json.dumps({"agent_pill_order": [left, "legacy:helper", right]})
        self.path.write_text(saved, "utf-8")
        app._load_settings()
        self.assertEqual(app.room_settings["agent_pill_order"], [left, right])
        self.assertEqual(self.path.read_text("utf-8"), saved)


    def test_legacy_pill_order_recovers_names_without_rewriting_settings(self):
        old, unknown = "a" * 32, "b" * 32
        messages = MessageStore(str(self.path.with_name("messages.jsonl")))
        messages.append_system_event(f"agent:{old}:registered", category="agents",
                                     action="registered", actor="agent", agent="old-pane")
        legacy = {"agent_pill_order": [unknown, old]}
        self.path.write_text(json.dumps(legacy), "utf-8")
        with mock.patch.multiple(app, registry=None, store=messages):
            app._load_settings()
            self.assertEqual(app._pill_order_names(app.room_settings["agent_pill_order"]), {old: "old-pane"})
        self.assertEqual(app.room_settings["agent_pill_order"], [unknown, old])
        self.assertNotIn("agent_pill_order_names", app.room_settings)
        self.assertEqual(json.loads(self.path.read_text("utf-8")), legacy)

    def test_legacy_pill_order_prefers_newest_registration_for_each_pane(self):
        old, newer = "a" * 32, "b" * 32
        messages = MessageStore(str(self.path.with_name("messages.jsonl")))
        for identity in (old, newer):
            messages.append_system_event(f"agent:{identity}:registered", category="agents",
                                         action="registered", actor="agent", agent="same-pane")
        order = [newer, old]
        self.path.write_text(json.dumps({"agent_pill_order": order}), "utf-8")
        with mock.patch.multiple(app, registry=None, store=messages):
            app._load_settings()
            self.assertEqual(app._pill_order_names(order), {newer: "same-pane"})
            self.assertEqual(app._pill_order_names(order, {old: "same-pane"}), {old: "same-pane"})
            self.assertEqual(app._pill_order_names(order, {newer: "renamed-pane"}), {newer: "renamed-pane"})
        self.assertEqual(app.room_settings["agent_pill_order"], order)

    def test_pill_order_hint_yields_to_a_newer_saved_registration_with_journal_evidence(self):
        old, newer = "a" * 32, "b" * 32
        order = [old, newer]
        stored = {"agent_pill_order": order, "agent_pill_order_names": {old: "same-pane"}}
        self.path.write_text(json.dumps(stored), "utf-8")
        messages = MessageStore(str(self.path.with_name("messages.jsonl")))
        messages.append_system_event(f"agent:{newer}:registered", category="agents",
                                     action="registered", actor="agent", agent="same-pane")
        with mock.patch.multiple(app, registry=None, store=messages):
            app._load_settings()
            self.assertEqual(app._pill_order_names(order), {old: "same-pane"})
            # Reload in a separate store that still has both registrations, in
            # their original order, rather than appending the old event late.
            complete = MessageStore(str(self.path.with_name("complete.jsonl")))
            for identity in order:
                complete.append_system_event(f"agent:{identity}:registered", category="agents",
                                             action="registered", actor="agent", agent="same-pane")
        with mock.patch.multiple(app, registry=None, store=complete):
            app._load_settings()
            self.assertEqual(app._pill_order_names(order), {newer: "same-pane"})
        self.assertEqual(json.loads(self.path.read_text("utf-8")), stored)

    def test_pill_order_hints_round_trip_for_absent_panes_and_ignore_extra_keys(self):
        old, other, invalid, extra = (character * 32 for character in "abcd")
        order = [old, other, invalid]
        self.path.write_text(json.dumps({
            "agent_pill_order": order,
            "agent_pill_order_names": {old: "absent-pane", invalid: "Bad Name", extra: "extra-pane"},
        }), "utf-8")
        with mock.patch.multiple(app, registry=None, store=None):
            app._load_settings()
            self.assertEqual(app._pill_order_names(app.room_settings["agent_pill_order"]), {old: "absent-pane"})
            app._save_settings()
            app._load_settings()
        saved = json.loads(self.path.read_text("utf-8"))
        self.assertEqual(saved["agent_pill_order"], order)
        self.assertEqual(saved["agent_pill_order_names"], {old: "absent-pane"})


if __name__ == "__main__":
    unittest.main()
