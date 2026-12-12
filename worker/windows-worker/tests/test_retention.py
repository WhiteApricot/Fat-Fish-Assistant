from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fat_fish_worker.artifacts import Artifacts
from fat_fish_worker.store import Store
from fat_fish_worker.retention import inventory


class Retention(unittest.TestCase):
    def test_remove_only_confirmed_unreferenced_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp).resolve()
            cache = Artifacts(state / "artifacts")
            store = Store(state / "worker.sqlite3")
            reports = []
            try:
                for kind in ("expired", "pending", "session", "patch", "changed"):
                    task = str(uuid4())
                    folder = state / "agent-results" / task
                    folder.mkdir(parents=True)
                    report = folder / "agent-reply.md"
                    reports.append(report)
                    report.write_bytes(kind.encode())
                    artifact = cache.publish(report)
                    store.admit(task, "demo")
                    store.event(task, "succeeded", result={"artifact": artifact})
                    if kind == "session":
                        store.native(task, "codex", "demo", True)
                    if kind == "patch":
                        (folder / "workspace.patch").write_bytes(b"patch")
                    if kind == "changed":
                        report.write_text("changed user data")
                    if kind != "pending":
                        transfer = str(uuid4())
                        ack = dict(task_id=task, artifact_id=artifact["artifact_id"], state="ready",
                                   offset=artifact["size"], transfer_id=transfer)
                        cache.confirm(task, artifact, ack, transfer, cache.inspect_outgoing(artifact))
                workspace = state / "app-workspaces" / "old-copy"
                workspace.mkdir(parents=True)
                with patch("time.time", return_value=time.time() + 32 * 86400):
                    cache._prune()
                    self.assertEqual(sum(row["eligible"] for row in inventory(state)), 1)
                    self.assertTrue(reports[0].exists())
                    inventory(state, delete=True)
                    inventory(state, delete=True)
                self.assertFalse(reports[0].exists())
                self.assertTrue(all(report.exists() for report in reports[1:]))
                self.assertTrue(workspace.exists())
                self.assertTrue(store.native_session(reports[2].parent.name)["can_continue"])
            finally:
                store.close()
