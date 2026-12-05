import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dchatroom.server import app
from dchatroom.server.router import Router


class RoutingRefreshTests(unittest.TestCase):
    def test_older_registry_callback_cannot_overwrite_newer_mention_set(self):
        router = Router(["codex", "c1"])
        old_snapshot = threading.Event()
        continue_old = threading.Event()
        new_started = threading.Event()
        new_finished = threading.Event()
        registry = Mock()
        registry.get_bases.return_value = {"codex": {}}

        def active_names():
            if threading.current_thread() is old_refresh:
                old_snapshot.set()
                continue_old.wait(5)
                return []
            return ["c2"]

        def refresh_new():
            new_started.set()
            app._on_registry_change()
            new_finished.set()

        registry.get_active_names.side_effect = active_names
        old_refresh = threading.Thread(target=app._on_registry_change)
        new_refresh = threading.Thread(target=refresh_new)
        with patch.multiple(app, registry=registry, router=router, _event_loop=None):
            old_refresh.start()
            try:
                self.assertTrue(old_snapshot.wait(2))
                new_refresh.start()
                self.assertTrue(new_started.wait(2))
                self.assertFalse(new_finished.wait(0.2))
            finally:
                continue_old.set()
                old_refresh.join(5)
                if new_refresh.ident is not None:
                    new_refresh.join(5)

        self.assertTrue(new_finished.is_set())
        self.assertEqual(router.parse_mentions("@c2"), ["c2"])
        self.assertEqual(router.parse_mentions("@c1"), [])


class RouterMentionTests(unittest.TestCase):
    def test_empty_role_expansion_and_unavailable_broadcast_have_distinct_fallbacks(
        self,
    ):
        router = Router(
            ["codex"],
            default_mention="all",
            online_checker=lambda: set(),
            roles_checker=lambda: {"codex": "Worker", "unregistered": "Leader"},
        )
        self.assertEqual(router.get_targets("@workers", sender_is_agent=False), [])
        self.assertEqual(router.get_targets("@leaders", sender_is_agent=False), [])
        self.assertEqual(router.get_targets("@both", sender_is_agent=False), ["codex"])
        self.assertEqual(
            router.get_targets("@all", sender_is_agent=False, allow_default=False), []
        )
        self.assertEqual(router.get_targets(" /PING @all", sender_is_agent=False), [])
        self.assertEqual(router.get_targets(" /PING\t", sender_is_agent=False), [])
        self.assertEqual(router.get_targets("No mention", sender_is_agent=True), [])

    def test_online_scope_is_read_once_and_explicit_handles_can_be_offline(self):
        online = Mock(return_value={"codex", "unregistered"})
        router = Router(
            ["codex", "offline"],
            online_checker=online,
            roles_checker=lambda: {
                "CODEX": "Red Team",
                "unregistered": "Red Team",
                "offline": "Worker",
            },
        )
        self.assertEqual(router.parse_mentions("@offline"), ["offline"])
        online.assert_not_called()
        self.assertEqual(
            set(router.parse_mentions("@red team @all @offline @workers @both")),
            {"codex", "offline"},
        )
        online.assert_called_once_with()

    def test_guard_pause_and_notice_reset_are_local_to_each_channel(self):
        router = Router(["codex"], default_mention="all", max_hops=1)
        self.assertEqual(
            router.get_targets("No mention", "ops", sender_is_agent=True), []
        )
        self.assertEqual(
            router.get_targets("@codex", "ops", sender_is_agent=True), ["codex"]
        )
        self.assertEqual(router.get_targets("@codex", "ops", sender_is_agent=True), [])
        self.assertTrue(router.is_paused("ops"))
        router.set_guard_emitted("ops")
        self.assertEqual(
            router.get_targets("@codex", "other", sender_is_agent=True), ["codex"]
        )
        self.assertFalse(router.is_paused("other"))
        self.assertTrue(router.is_guard_emitted("ops"))

        self.assertEqual(
            router.get_targets(" /summary", "ops", sender_is_agent=False), ["codex"]
        )
        self.assertFalse(router.is_paused("ops"))
        self.assertFalse(router.is_guard_emitted("ops"))
        self.assertEqual(
            router.get_targets("@codex", "ops", sender_is_agent=True), ["codex"]
        )
        self.assertEqual(
            router.get_targets("@codex", "other", sender_is_agent=True), []
        )
        router.set_guard_emitted("other")
        router.continue_routing("other")
        self.assertFalse(router.is_paused("other"))
        self.assertFalse(router.is_guard_emitted("other"))

    def test_role_aliases_expand_to_active_members_and_deduplicate(self):
        roles = {"a": "Leader", "b": "LEADERS", "c": "Worker",
                 "d": "Red Team", "e": "RED TEAM", "offline": "Red Team", "retired": "Worker"}
        online = {"a", "b", "c", "d", "e"}
        router = Router(["a", "b", "c", "d", "e", "offline"], default_mention="all",
                        online_checker=lambda: online, roles_checker=lambda: roles)
        self.assertEqual(set(router.parse_mentions("@LEADERS @a @workers")), {"a", "b", "c"})
        self.assertEqual(set(router.parse_mentions("@Red Team @RED-TEAM")), {"d", "e"})
        self.assertEqual(set(router.parse_mentions("@all @red-team")), online)
        self.assertEqual(router.parse_mentions("`@leaders` @red-team-unknown"), [])
        online.remove("c")
        self.assertEqual(router.get_targets("@workers check", sender_is_agent=False), [])
        roles["c"] = "leader"
        online.add("c")
        self.assertEqual(set(router.parse_mentions("@leaders")), {"a", "b", "c"})

    def test_exact_role_and_group_use_current_memberships_and_deduplicate(self):
        roles = {"arch": "Architect", "rev": "Reviewer", "watcher": "Observer",
                 "orch": "Orchestrator", "security": "Security Lead", "ux": "UX Lead"}
        memberships = {
            role: ((role.lower().replace(" ", "-"), role), ("leaders", "Leaders"))
            for role in ("Architect", "Reviewer", "Orchestrator", "Security Lead", "UX Lead")
        }
        memberships["QA"] = (("qa", "QA"), ("workers", "Workers"))
        memberships["Observer"] = (("observer", "Observer"),)
        online = set(roles)
        router = Router(
            list(roles),
            default_mention="all",
            online_checker=lambda: online,
            roles_checker=lambda: roles,
        )
        with patch("dchatroom.server.router.role_memberships", side_effect=memberships.__getitem__):
            self.assertEqual(router.parse_mentions("@reviewer"), ["rev"])
            self.assertCountEqual(
                router.parse_mentions("@reviewer @leaders"),
                ["arch", "rev", "orch", "security", "ux"],
            )
            self.assertCountEqual(
                router.parse_mentions("@Orchestrator @security-lead @ux lead"),
                ["orch", "security", "ux"],
            )
            self.assertEqual(router.parse_mentions("@observer"), ["watcher"])
            roles["rev"] = "QA"
            self.assertCountEqual(
                router.get_targets("@leaders", sender_is_agent=False),
                ["arch", "orch", "security", "ux"],
            )
            self.assertEqual(router.parse_mentions("@workers @QA"), ["rev"])
            self.assertEqual(router.parse_mentions("@reviewer"), [])

    def test_fullwidth_built_in_roles_share_groups_and_keep_exact_aliases(self):
        roles = {
            "legacy-lead": "Leader",
            "wide-lead": "Ｌｅａｄｅｒ",
            "legacy-work": "Worker",
            "wide-work": "Ｗｏｒｋｅｒ",
        }
        router = Router(list(roles), roles_checker=lambda: roles)
        for group, ordinary, fullwidth, exact in (
            ("leaders", "legacy-lead", "wide-lead", "ｌｅａｄｅｒ"),
            ("workers", "legacy-work", "wide-work", "ｗｏｒｋｅｒ"),
        ):
            with self.subTest(group=group):
                self.assertCountEqual(router.parse_mentions(f"@{group}"), [ordinary, fullwidth])
                self.assertEqual(router.parse_mentions(f"@{exact}"), [fullwidth])
                self.assertCountEqual(
                    router.parse_mentions(f"@{exact} @{group}"), [ordinary, fullwidth]
                )

    def test_saved_custom_aliases_cannot_join_reserved_groups(self):
        roles = {
            "lead": "Leader",
            "work": "Worker",
            "custom-lead": "-Leaders-",
            "custom-work": "-Workers-",
        }
        router = Router(list(roles), roles_checker=lambda: roles)
        self.assertEqual(router.parse_mentions("@leaders"), ["lead"])
        self.assertEqual(router.parse_mentions("@workers"), ["work"])

    def test_exact_agent_handle_wins_over_role_alias(self):
        router = Router(["reviewer", "c1"], roles_checker=lambda: {"c1": "Reviewer"})
        self.assertEqual(router.parse_mentions("@reviewer"), ["reviewer"])

    def test_one_message_uses_the_same_roster_for_explicit_and_all_mentions(self):
        def online_agents():
            router.update_agents(["new"])
            return {"old", "new"}

        router = Router(["old"], online_checker=online_agents)
        self.assertEqual(router.parse_mentions("@old @all"), ["old"])
        self.assertEqual(router.parse_mentions("@new @all"), ["new"])

    def test_bare_commands_use_the_same_broadcast_as_explicit_all(self):
        for installed, online in ((["codex", "claude", "agy"], {"codex", "agy"}), ([], set())):
            router = Router(installed, default_mention="claude", online_checker=lambda: online)
            for command in ("/ping", "/status", "/summary", "/summarise"):
                with self.subTest(command=command, installed=installed):
                    explicit = router.get_targets(f"{command} @all", sender_is_agent=False)
                    self.assertEqual(set(explicit), online)
                    self.assertEqual(router.get_targets(command, sender_is_agent=False), explicit)
                    self.assertEqual(router.get_targets(f" {command.upper()}\t \n", sender_is_agent=False), explicit)

    def test_command_arguments_cannot_fall_back_or_partially_broadcast(self):
        router = Router(["codex", "agy"], default_mention="all", roles_checker=lambda: {"agy": "Red Team"})
        for command in ("/ping", "/status", "/summary", "/summarise"):
            for arguments in ("please", "@unknown", "@all @unknown", "please @all", "`@all`",
                              "@all!", "@codex@all", "@"):
                with self.subTest(command=command, arguments=arguments):
                    self.assertEqual(router.get_targets(f"{command} {arguments}", sender_is_agent=False), [])
            self.assertEqual(router.get_targets(f"{command}@all", sender_is_agent=False), [])
            self.assertEqual(router.get_targets(f"{command}: @all", sender_is_agent=False), [])
            self.assertEqual(router.get_targets(f"{command} @agy", sender_is_agent=False), ["agy"])
        self.assertEqual(router.get_targets("/summary @red team", sender_is_agent=False), ["agy"])

    def test_agent_bare_commands_use_the_existing_channel_loop_guard(self):
        router = Router(["agy"], max_hops=1)
        self.assertEqual(router.get_targets("/summary", "ops", sender_is_agent=True), ["agy"])
        self.assertEqual(router.get_targets("/summary", "ops", sender_is_agent=True), [])
        self.assertTrue(router.is_paused("ops"))
        self.assertEqual(router.get_targets("/summary @all", "other", sender_is_agent=True), ["agy"])

    def test_summary_targets_only_named_agent_even_when_default_is_all(self):
        router = Router(["agy", "c1", "c2"], default_mention="all")
        self.assertEqual(router.get_targets("/summary @agy", sender_is_agent=False), ["agy"])
        self.assertEqual(router.get_targets("/summarise @missing", sender_is_agent=False), [])

    def test_code_mentions_do_not_route_from_agent_message(self):
        router = Router(["agy", "c1", "c2"], default_mention="all")
        self.assertEqual(router.get_targets("@derek Saved summary; `@all` was updated.", sender_is_agent=True), [])
        self.assertEqual(router.get_targets("```text\n@all\n``` @c1", sender_is_agent=True), ["c1"])

    def test_hyphenated_agent_name_is_parsed_as_full_mention(self):
        router = Router(["telegram-bridge"], default_mention="none")

        self.assertEqual(
            set(router.parse_mentions("please ask @telegram-bridge to check")),
            {"telegram-bridge"},
        )

    def test_shorter_agent_name_does_not_match_prefix_of_hyphenated_unknown(self):
        router = Router(["telegram"], default_mention="none")

        self.assertEqual(router.parse_mentions("@telegram-bridge check"), [])
        self.assertEqual(router.get_targets("@telegram-bridge check", sender_is_agent=False), [])

    def test_longest_hyphenated_name_wins_when_prefix_agent_also_exists(self):
        router = Router(["telegram", "telegram-bridge"], default_mention="none")

        self.assertEqual(
            set(router.parse_mentions("@telegram-bridge check")),
            {"telegram-bridge"},
        )

    def test_unknown_exact_handle_still_does_not_route(self):
        router = Router(["telegram-bridge"], default_mention="none")

        self.assertEqual(router.parse_mentions("@telegram-bot check"), [])
        self.assertEqual(router.get_targets("@telegram-bot check", sender_is_agent=False), [])


if __name__ == "__main__":
    unittest.main()
