import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fat_fish.commands.confirmation import PendingActions


class ConfirmationPolicyTests(unittest.TestCase):
    def test_actor_thread_and_multiple_preview_isolation(self):
        clock = [0]
        actions = PendingActions(lambda: clock[0])
        a = actions.issue("actor", "thread1", "unlink", (1,))
        b = actions.issue("actor", "thread1", "reset-memory", (2,))
        actions.issue("actor", "thread2", "unlink", (3,))
        self.assertEqual(set(actions.choices("actor", "thread1")), {a, b})
        self.assertIsNone(actions.peek("other", "thread1", a))
        self.assertIsNone(actions.peek("actor", "thread2", a))
        self.assertEqual(actions.consume_latest("actor", "thread1", b), ("reset-memory", (2,)))
        self.assertIsNone(actions.consume_latest("actor", "thread1", b))
        self.assertIn(a, actions.choices("actor", "thread1"))
        self.assertEqual(actions.consume_latest("actor", "thread2"), ("unlink", (3,)))
        clock[0] = 90
        self.assertFalse(actions.choices("actor", "thread1"))
        self.assertIsNone(actions.peek("actor", "thread1"))

    def test_new_revision_and_delivery_window(self):
        clock = [0]
        actions = PendingActions(lambda: clock[0])
        class Event(dict):
            set_extra = dict.__setitem__
            get_extra = dict.get
        old, new = Event(), Event()
        actions.stage(old, "actor", "scope", "unlink", (1,))
        actions.stage(new, "actor", "scope", "unlink", (2,))
        actions.delivered(old)
        self.assertTrue(actions.peek("actor", "scope")[1].endswith("-preparing"))
        clock[0] = 70
        actions.delivered(new)
        clock[0] = 159
        self.assertEqual(actions.peek("actor", "scope")[1:3], ("unlink", (2,)))
        clock[0] = 160
        self.assertIsNone(actions.peek("actor", "scope"))
