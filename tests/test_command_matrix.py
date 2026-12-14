import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fat_fish.commands.registry import CommandRegistry, ROUTES, is_lookup
from fat_fish.commands.command_help import platform_help
from fat_fish.core.identity import Role
from fat_fish.permissions.service import Admission


class CommandMatrixTests(unittest.TestCase):
    def setUp(self):
        self.registry = CommandRegistry(dict.fromkeys(ROUTES))

    def test_all_routes_minimum_arity_and_bad_parameters(self):
        for name, routes in ROUTES.items():
            for selector, sizes in routes.items():
                with self.subTest(command=name, selector=selector):
                    args = [selector] + ["x"] * (min(sizes) - 1) if selector else []
                    self.assertIsNotNone(self.registry.proposal(name, args))
                    self.assertIsNone(self.registry.proposal(name, [*args, ""]))
                    if len(args) > 1:
                        self.assertIsNone(self.registry.proposal(name, args[:-1]))

    def test_groupmode_aliases_and_persona_parity(self):
        for mode in ("mention", "@", "@触发", "smart", "智能", "智能插话"):
            self.assertIsNotNone(self.registry.proposal("groupmode", [mode]))
        self.assertIsNone(self.registry.proposal("groupmode", ["open"]))
        for name in ("persona", "privatepersona", "grouppersona", "globalpersona"):
            self.assertEqual(ROUTES[name], ROUTES["persona"])
            self.assertTrue(is_lookup(self.registry.proposal(name, ["list"])))
            self.assertFalse(is_lookup(self.registry.proposal(name, ["undo"])))

    def test_memory_help_and_model_coverage(self):
        for platform in ("lark", "qq"):
            for private, name in [(False, "groupmemory"), (True, "memory")]:
                def menu(moderator):
                    return platform_help(private, Admission("actor", Role.MEMBER, "smart", moderator), [name],
                                         reminders=False, registry=self.registry, platform=platform)
                for action in ("status", "on", "off", "remember", "search", "update", "delete", "reset"):
                    self.assertIn("/" + name + " " + action, menu(True))
                    self.assertIn(action, ROUTES[name])
                self.assertIsNotNone(self.registry.proposal(name, ["remember", "带 空格"]))
                if not private:
                    self.assertNotIn("remember", menu(False))
                    self.assertNotIn("delete", menu(False))
