import asyncio
from pathlib import Path
import os
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fat_fish_worker.policy import WorkError
from fat_fish_worker.project_search import lookup
from fat_fish_worker.scripts import run_script


class ProjectSearchTest(unittest.IsolatedAsyncioTestCase):
    async def test_same_name_selection_remembers_project_and_epoch_matches_exactly(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            state = base / "state"
            state.mkdir()
            first = base / "A" / "Training"
            second = base / "B" / "Training"
            for folder in (first, second):
                folder.mkdir(parents=True)
                (folder / "epoch200.log").write_text("wrong epoch")
                (folder / "epoch20.log").write_text(folder.parent.name)
            stamp = (second / "epoch20.log").stat().st_mtime + 10
            os.utime(second / "epoch20.log", (stamp, stamp))
            prompts = []

            async def answer(state, payload):
                prompts.append((state, payload["prompt"]))
                return "1 记住"

            runtime = SimpleNamespace(
                config={"project_search": {"roots": [str(base)]}}, state=state, _thread=asyncio.to_thread,
                artifacts=SimpleNamespace(publish_stream=lambda stream, *_: stream.read().decode()),
            )
            context = SimpleNamespace(live=lambda: True, params={"operation": "get", "project": "Training", "query": "epoch20"},
                                      request=answer)
            self.assertEqual(await lookup(runtime, context, 100), {"artifact": "B", "project_ref": "Training"})
            self.assertIn("A/Training/epoch20.log", prompts[0][1])
            self.assertIn("B/Training/epoch20.log", prompts[0][1])
            self.assertNotIn("epoch200", prompts[0][1])
            self.assertEqual(await lookup(runtime, context, 100), {"artifact": "B", "project_ref": "Training"})
            self.assertEqual(len(prompts), 1)

    async def test_lesson_filename_hint_preserves_type_and_number_boundaries(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            state, project = base / "state", base / "Course"
            state.mkdir()
            project.mkdir()
            (project / "lesson_009_iterator.py").write_bytes(b"lesson nine")
            (project / "lesson90.py").write_bytes(b"lesson ninety")
            (project / "lesson9.md").write_bytes(b"notes only")
            (project / "第九课.md").write_bytes(b"readme only")
            runtime = SimpleNamespace(
                config={"project_search": {"projects": {"course": str(project)}, "semantic_search": True}},
                state=state, _thread=asyncio.to_thread,
                artifacts=SimpleNamespace(publish_stream=lambda stream, *_: stream.read()),
            )
            context = SimpleNamespace(live=lambda: True, request=AsyncMock(), params={
                "operation": "get", "project": "course", "query": "第九课", "filename_hint": "lesson9.py",
            })
            self.assertEqual((await lookup(runtime, context, 1000))["artifact"], b"lesson nine")
            context.request.assert_not_awaited()

    async def test_module_filename_hint_preserves_type_and_number_boundaries(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            state, project = base / "state", base / "Course"
            state.mkdir()
            project.mkdir()
            (project / "module_009_iterator.js").write_bytes(b"module nine")
            (project / "module90.js").write_bytes(b"module ninety")
            (project / "module9.md").write_bytes(b"notes only")
            (project / "第九单元.md").write_bytes(b"readme only")
            runtime = SimpleNamespace(
                config={"project_search": {"projects": {"course": str(project)}, "semantic_search": True}},
                state=state, _thread=asyncio.to_thread,
                artifacts=SimpleNamespace(publish_stream=lambda stream, *_: stream.read()),
            )
            context = SimpleNamespace(live=lambda: True, request=AsyncMock(), params={
                "operation": "get", "project": "course", "query": "第九单元", "filename_hint": "module9.js",
            })
            self.assertEqual((await lookup(runtime, context, 1000))["artifact"], b"module nine")
            context.request.assert_not_awaited()

    async def test_single_new_script_supports_direct_approval(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            state = base / "state"
            state.mkdir()
            project = base / "Demo"
            project.mkdir()
            (project / "train.py").write_text("print('PROJECT_TRAIN')\n")
            prompts = []

            async def answer(state, payload):
                prompts.append(payload["prompt"])
                self.assertEqual(state, "waiting_approval")
                return True

            async def execute(config, params, _context, output):
                return await run_script(config, params, output)

            runtime = SimpleNamespace(config={"project_search": {"projects": {"Demo": str(project)},
                                       "interpreters": {".py": {"executable": sys.executable}}}},
                                      state=state, _thread=asyncio.to_thread, run_project_script=execute)
            context = SimpleNamespace(live=lambda: True, params={"operation": "run", "project": "Demo", "query": "训练脚本"},
                                      request=answer)
            self.assertIn("PROJECT_TRAIN", (await lookup(runtime, context, 1000))["stdout"])
            self.assertIn("train.py", prompts[0])
            self.assertEqual(len(prompts), 1)

    async def test_utf8_content_fallback_requires_topic_and_exact_code_terms(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            state, project = base / "state", base / "Course"
            state.mkdir()
            lesson = project / "Python" / "lesson11_iterator.py"
            lesson.parent.mkdir(parents=True)
            body = '"""迭代器"""\nvalues = iter([1, 2])\nnext(values)\n'
            lesson.write_bytes(body.encode("utf-8-sig"))
            (project / "similar.py").write_text("迭代器 iterate next_value", encoding="utf-8")
            (project / "different_topic.py").write_text("iter([1]); next(obj)", encoding="utf-8")
            (project / "wrong_suffix.bin").write_text(body, encoding="utf-8")
            (project / "invalid_text.py").write_bytes(body.encode() + b"\xff")
            runtime = SimpleNamespace(
                config={"project_search": {"projects": {"course": str(project)}}}, state=state,
                _thread=asyncio.to_thread,
                artifacts=SimpleNamespace(publish_stream=lambda stream, *_: stream.read().decode("utf-8-sig")),
            )

            async def unnecessary(*_args):
                self.fail("A unique authorized result should not ask for selection")

            context = SimpleNamespace(live=lambda: True, request=unnecessary, params={
                "operation": "get", "project": "course", "query": "迭代器", "terms": ["iter", "next"],
            })
            self.assertEqual(await lookup(runtime, context, 1000), {"artifact": body, "project_ref": "course"})
            expected_name = project / "迭代器.py"
            expected_name.write_text("exact filename is always first", encoding="utf-8")
            with patch("fat_fish_worker.search_catalog.Catalog.read", side_effect=AssertionError):
                self.assertEqual((await lookup(runtime, context, 1000))["artifact"],
                                 "exact filename is always first")

    async def test_content_candidates_are_scoped_and_equal_matches_ask_for_selection(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            state, project, outside = (base / name for name in ("state", "allowed", "outside"))
            for folder in (state, project, outside):
                folder.mkdir()
            specific = "迭代器 iter next"
            for path in (project / "one.py", project / "two.py", outside / "other.py"):
                path.write_text(specific + f" private-marker-{path.name}", encoding="utf-8")
            runtime = SimpleNamespace(
                config={"project_search": {"projects": {"course": str(project)}}}, state=state,
                _thread=asyncio.to_thread,
                artifacts=SimpleNamespace(publish_stream=lambda stream, *_: stream.read().decode()),
            )
            prompts = []

            async def choose(kind, payload):
                self.assertEqual(kind, "waiting_input")
                prompts.append(payload["prompt"])
                return "1"

            context = SimpleNamespace(live=lambda: True, request=choose, params={
                "operation": "get", "project": "course", "query": specific,
            })
            result = await lookup(runtime, context, 1000)
            self.assertIn("private-marker-", result["artifact"])
            self.assertIn("one.py", prompts[0])
            self.assertIn("two.py", prompts[0])
            self.assertNotIn("private-marker-", prompts[0])

            for query, name in ((specific, str(outside)), ("epoch20", "course")):
                context.params.update(project=name, query=query)
                with self.assertRaisesRegex(WorkError, "target_missing"):
                    await lookup(runtime, context, 1000)
            self.assertEqual(len(prompts), 1)

class ExtendedLookup(unittest.IsolatedAsyncioTestCase):
    async def test_epoch_body_requires_whole_number(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            runtime = SimpleNamespace(config={"project_search": {"projects": {"demo": folder}}},
                state=project, _thread=asyncio.to_thread,
                artifacts=SimpleNamespace(publish_stream=lambda stream, *_: stream.read()))
            context = SimpleNamespace(live=lambda: True, params={"operation": "get", "project": "demo",
                                      "query": "epoch20"})
            (project / "a.log").write_bytes(b"epoch: 200")
            (project / "b.log").write_bytes(b"Epoch: 20")
            self.assertEqual((await lookup(runtime, context, 100))["artifact"], b"Epoch: 20")
