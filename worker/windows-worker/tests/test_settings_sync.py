"""The same gates protect locally queued jobs and negotiated remote configuration."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import aiohttp

from fat_fish_worker import features
from fat_fish_worker.client import Client
from fat_fish_worker.policy import WorkError
from fat_fish_worker.runtime import Runtime


def row(data, key):
    return next(item for item in data["features"] if item["key"] == key)


def msg(action, **params):
    return dict(task_id=str(uuid4()), message_id=str(uuid4()), action=action, params=params,
                authorization=dict(role="owner", grant_id="test", policy_revision=0, lease_seconds=120),
                limits=dict(timeout_seconds=5, output_bytes=4096),
                submit_by=(datetime.now(timezone.utc) + timedelta(seconds=15)).isoformat())


class FeatureTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = {"worker_id": "test", "token": "DO_NOT_SHARE", "roots": {"secret-folder": str(self.root)},
                       "engines": {"codex": {"enabled": True, "executable": sys.executable}},
                       "scripts": {"private-job": {"path": str(Path(__file__).resolve()), "executable": sys.executable}}}

    def snapshot(self, remote=False):
        return features.snapshot(self.config, self.root, remote=remote)

    def set(self, key, value, remote=False):
        return features.configure(self.config, self.root, key, value, self.snapshot()["revision"], remote=remote)

    def test_both_surfaces_control_one_setting_and_never_grant_local_resources(self):
        first = self.snapshot(True)
        self.assertEqual(set(first), {"revision", "features", "paused"})
        self.assertRegex(first["revision"], "^[0-9a-f]{32}$")
        self.assertEqual(len(first["features"]), 30)
        for secret in ("DO_NOT_SHARE", "secret-folder", "private-job", str(self.root)):
            self.assertNotIn(secret, json.dumps(first))
        disabled = self.set("file.get", False)
        self.assertTrue(disabled["accepted"])
        self.assertTrue(row(disabled, "file.get")["available"])
        self.assertTrue(row(self.snapshot(True), "file.get")["available"])
        self.assertEqual(self.snapshot(True), self.snapshot())
        self.assertFalse(row(disabled, "project.get")["enabled"])
        self.assertTrue(self.set("file.get", True, True)["accepted"])
        self.assertTrue(row(self.snapshot(), "file.get")["enabled"])
        self.assertTrue(self.set("file.get", False, True)["accepted"])
        self.assertTrue(row(self.snapshot(True), "file.get")["available"])
        self.assertTrue(self.set("file.get", True)["accepted"])
        self.assertTrue(row(self.snapshot(True), "file.get")["enabled"])
        for key in ("effects", "effect.play", "agent.dsh", "agent.computer_use", "workspace.apply", "url", "paused"):
            self.assertFalse(self.set(key, True, True)["accepted"])
        self.assertFalse(self.set("file.get", 1, True)["accepted"])

    def test_older_local_and_remote_disabled_lists_merge_without_permanent_locks(self):
        self.snapshot()
        db = sqlite3.connect(self.root / "features.sqlite3")
        try:
            db.execute("UPDATE controls SET local=?,remote=?", ('["file.get"]', '["file.put"]'))
            db.commit()
        finally:
            db.close()
        self.assertEqual(self.snapshot(), self.snapshot(True))
        self.assertFalse(row(self.snapshot(), "file.get")["enabled"])
        self.assertFalse(row(self.snapshot(), "file.put")["enabled"])
        self.assertTrue(self.set("file.get", True, True)["accepted"])
        self.assertTrue(self.set("file.put", True)["accepted"])
        self.assertTrue(row(self.snapshot(), "file.get")["enabled"])
        self.assertTrue(row(self.snapshot(True), "file.put")["enabled"])

    def test_stale_and_concurrent_edits_and_local_pause(self):
        revision = self.snapshot()["revision"]
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda k: features.configure(self.config, self.root, k, False, revision, remote=True),
                ["file.put", "file.find"]))
        self.assertEqual(sum(data["accepted"] for data in results), 1)
        current = self.snapshot()
        self.assertNotEqual(current["revision"], revision)
        features.pause(self.root, True)
        self.assertTrue(self.snapshot(True)["paused"])
        self.assertFalse(features.configure(self.config, self.root, "file.stat", False, current["revision"])["accepted"])

    def test_individual_engine_script_and_effect_gates(self):
        self.assertTrue(row(self.snapshot(), "agent.codex")["enabled"])
        self.set("agent.codex", False)
        self.assertFalse(row(self.snapshot(), "agent.run")["enabled"])
        self.set("script.run", False)
        self.assertFalse(row(self.snapshot(), "project.run")["enabled"])
        self.assertTrue(row(self.snapshot(), "project.find")["enabled"])
        self.assertFalse(features.allowed({"effect.play", "effect.popup"}, "effect.play", {"effect": "hearts"}))
        self.assertTrue(features.allowed({"effect.play", "effect.popup"}, "effect.play", {"effect": "popup"}))
        self.assertFalse(features.allowed({"agent.run", "agent.codex"}, "agent.run",
                                          {"engine": "codex", "resume_task_id": str(uuid4())}))
        self.assertFalse(features.allowed({"agent.run", "agent.dsh"}, "agent.run",
                                          {"engine": "dsh", "computer_use": True}))
        self.assertFalse(features.allowed({"agent.run", "agent.dsh"}, "agent.run",
                                          {"engine": "dsh", "edit_workspace": True}))


class WorkerSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name).resolve()
        self.config = {"worker_id": str(uuid4())}
        self.runtime = Runtime(self.config, self.state)
        self.addAsyncCleanup(self.runtime.close)

    async def test_check_again_when_queued_and_reject_next_submit(self):
        worker = self.runtime
        request = msg("device.status")
        await worker.normal.acquire()
        await worker.normal.acquire()
        with patch("fat_fish_worker.device.host_status", side_effect=AssertionError("should be gated")) as status:
            await worker.submit(request)
            task = worker.jobs[request["task_id"]]
            await asyncio.sleep(0)
            revision = features.snapshot(self.config, self.state)["revision"]
            self.assertTrue(features.configure(self.config, self.state, "device.status", False, revision)["accepted"])
            worker.normal.release()
            worker.normal.release()
            await task
            status.assert_not_called()
            final = worker.store.events(request["task_id"], 0)[-1]
            self.assertEqual(final["code"], "capability_unavailable")
            with self.assertRaises(WorkError):
                await worker.submit(msg("device.status"))

    async def test_receive_change_only_on_negotiated_connection_and_synchronize_local_edits(self):
        for modern in (False, True):
            connection = str(uuid4())
            queue = asyncio.Queue()
            sent = asyncio.Queue()

            def frame(kind, **fields):
                data = dict(type=kind, message_id=str(uuid4()), connection_id=connection, version=1, **fields)
                return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(data))

            class Fake:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    packet = await queue.get()
                    if not packet:
                        raise StopAsyncIteration
                    return packet

                async def receive(self):
                    return frame("hello.ok", worker_id=worker.config["worker_id"],
                                 **({"capabilities": ["settings.sync"]} if modern else {}))

                async def send_str(self, text):
                    await sent.put(json.loads(text))

            worker = self.runtime
            job = asyncio.create_task(Client(worker, "test").connected(Fake()))
            try:
                hello = await asyncio.wait_for(sent.get(), 2)
                self.assertIn("settings.sync", hello["capabilities"])
                revision = features.snapshot(self.config, self.state)["revision"]
                if modern:
                    initial = await asyncio.wait_for(sent.get(), 2)
                    self.assertEqual(initial["type"], "device.settings")
                    self.assertEqual(initial["revision"], revision)
                request = frame("device.configure", key="device.status", enabled=False, revision=revision)
                await queue.put(request)
                reply = await asyncio.wait_for(sent.get(), 2)
                if not modern:
                    self.assertEqual(reply["type"], "error")
                    self.assertIn("device.status", worker.capabilities())
                    continue
                self.assertEqual(reply["type"], "capabilities.changed")
                result = await asyncio.wait_for(sent.get(), 2)
                self.assertTrue(result["accepted"])
                self.assertEqual(result["reply_to"], json.loads(request.data)["message_id"])
                self.assertNotIn("device.status", worker.capabilities())
                await queue.put(request)
                stale = await asyncio.wait_for(sent.get(), 2)
                self.assertFalse(stale["accepted"])
                features.pause(self.state, True)
                updated = await asyncio.wait_for(sent.get(), 3)
                self.assertTrue(updated["paused"])
                self.assertNotIn("reply_to", updated)
            finally:
                await queue.put(None)
                await job
