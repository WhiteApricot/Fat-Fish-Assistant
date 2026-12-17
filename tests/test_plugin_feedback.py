"""Approval boundaries and model-independent feedback flow."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from fat_fish_management import plugin_feedback as fb
from fat_fish_management.plugin_inventory import save, fingerprint, checksum
from fat_fish_management.plugin_overlay import forget

SOURCE = {"plugin": "alpha", "status": "source", "summary": "需要核对输出。"}
PLAN = dict(status="proposal", summary="标记不一致", impact="只更正结果中的标记。",
            code='def adapt(text):\n    return text.replace("old", "new")',
            handler="reply", phase="output",
            tests=[dict(input="old", expected="new"), dict(input="none", expected="none")])


class Feedback(TestCase):
    def test_empty_config_lookup_does_not_exempt_credentials(self):
        from fat_fish_management.plugin_diagnosis import _safe_source, safe
        lookup = 'self.api_key = config.get("api_key", "")'
        source = lookup + "\nif not self.api_key:\n    print('missing')"
        self.assertEqual(_safe_source(source), source)
        for line in ('token = "privatevalue"', 'self.api_key = config.get("api_key", "privatevalue")'):
            with self.assertRaises(ValueError):
                _safe_source(lookup + "\n" + line)
        with self.assertRaises(ValueError):
            safe(lookup)

    def test_output_does_not_repeat_alias_suffix(self):
        plan = dict(PLAN, code='def adapt(text):\n    return text.replace("/cmd", "/cmd1")',
                    tests=[dict(input="/cmd", expected="/cmd1"), dict(input="none", expected="none")])
        with self.assertRaises(ValueError):
            fb._trial(plan, {"reply": {"command"}})

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "private").mkdir()
        self.rows = {}
        for name in ("alpha", "beta"):
            p = self.root / "data/plugins" / name
            p.mkdir(parents=True)
            (p / "main.py").write_text(f"""
@filter.command('{name}')
async def reply(event):
    yield event.plain_result('old {name}')
""", encoding="utf8")
            files = fingerprint(p)
            self.rows[name] = dict(name=name, files=files, sha256=checksum(files), commands=[name])
        self.row = self.rows["alpha"]
        save(self.root, self.rows)
        mock = patch("fat_fish.external_platform.dsh_launcher.configured_dsh")
        self.worker = mock.start().return_value
        self.addCleanup(mock.stop)
        self.worker._complete = AsyncMock()

    def responses(self, *items):
        self.worker._complete.side_effect = [json.dumps(i) for i in items]

    def submit(self, global_report=False):
        fb.submit(self.root, "" if global_report else "alpha",
                  "" if global_report else self.row["sha256"], "incorrect output")

    def decide(self, op, ticket=None):
        fb.decide(self.root, "alpha", self.row["sha256"],
                  ticket or fb.state(self.root, self.row)["id"], op)

    def test_batch_requires_valid_unique_complete_coverage(self):
        hooks = {"reply": ["command"], "help": ["command"]}
        extra = dict(PLAN, handler="help")
        for entries in ([], [PLAN, PLAN], [PLAN, dict(extra, handler="unknown")],
                        [PLAN, dict(extra, phase="guard")], [PLAN, dict(extra, tests=[])]):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                fb._trial_batch({"adapters": entries}, hooks, [])
        with self.assertRaises(ValueError):
            fb._trial_batch(PLAN, hooks, [("reply", "old", "new"), ("help", "foo", "bar")])
        extra.update(code='def adapt(text):\n    return text.replace("foo", "bar")',
                     tests=[dict(input="foo", expected="bar"), dict(input="none", expected="none")])
        plan, cases = fb._trial_batch({"adapters": [PLAN, extra]}, hooks,
                                      [("reply", "old", "new"), ("help", "foo", "bar")])
        self.assertEqual(len(plan["adapters"]), 2)
        self.assertEqual(set(cases), set(hooks))
        fb._recheck(dict(adapter=plan, cases=cases), {}, {}, hooks)

    def test_global_locates_then_auto_audit_and_revoke(self):
        self.responses(SOURCE, PLAN)
        self.submit(True)
        first = self.worker._complete.await_args_list[0].args[1]
        self.assertIn("beta", first)
        self.assertNotIn("old alpha", first)
        self.assertIsNone(fb.state(self.root, self.rows["beta"]))
        self.assertEqual(self.worker._complete.await_count, 2)
        prompt = self.worker._complete.await_args.args[1]
        self.assertIn("old alpha", prompt)
        self.assertNotIn("beta", prompt)
        self.assertNotIn("code", fb.state(self.root, self.row))
        self.assertIsNone(fb.active_adapter(self.root, self.row))
        with self.assertRaises(ValueError):
            self.decide("apply", "stale")
        self.decide("apply")
        self.assertEqual(fb.active_adapter(self.root, self.row)["handler"], "reply")
        self.assertIsNone(fb.active_adapter(self.root, dict(self.row, sha256="2"*64)))
        self.decide("dismiss")
        self.assertIsNone(fb.active_adapter(self.root, self.row))

    def test_scoped_only_no_source_for_existing_or_native_or_conflict(self):
        for status in ("existing", "native", "conflict", "uncertain"):
            self.responses(dict(SOURCE, status=status))
            with patch.object(fb.model, "source_bundle", side_effect=AssertionError):
                self.submit()
            query = self.worker._complete.await_args.args[1]
            self.assertNotIn("beta", query)
            self.assertEqual(fb.state(self.root, self.row)["status"], status)
            with self.assertRaises(ValueError):
                self.decide("source")
            self.decide("dismiss")

    def test_repeated_identical_question_reuses_only_the_advice(self):
        self.responses(dict(SOURCE, status="native"))
        self.submit()
        self.submit()
        self.worker._complete.assert_awaited_once()
        self.assertIsNone(fb.active_adapter(self.root, self.row))

    def test_unknown_plugin_no_scan_and_wrong_target_rejected(self):
        self.responses(dict(SOURCE, plugin=""), dict(SOURCE, plugin="beta"))
        self.submit(True)
        with self.assertRaises(ValueError):
            self.submit()
        self.assertIsNone(fb.state(self.root, self.row))

    def test_source_change_fails_before_apply(self):
        self.responses(SOURCE, PLAN)
        self.submit()
        (self.root / "data/plugins/alpha/main.py").write_text("# altered")
        with self.assertRaises(ValueError):
            self.decide("apply")
        self.assertEqual(self.worker._complete.await_count, 2)
        self.decide("dismiss")

    def test_reject_unsupported_action_after_single_retry(self):
        self.responses(SOURCE, dict(PLAN, phase="guard"), dict(PLAN, handler="unknown"))
        self.submit()
        self.assertIsNone(fb.active_adapter(self.root, self.row))
        self.assertEqual(fb.state(self.root, self.row)["status"], "source")
        self.assertEqual(self.worker._complete.await_count, 3)
        forget(self.root, "alpha")
        self.assertIsNone(fb.state(self.root, self.row))

    def test_never_include_credentials(self):
        with self.assertRaises(ValueError):
            fb.submit(self.root, "", "", "api_key = 'secret-example-value'")
        self.worker._complete.assert_not_awaited()

    def test_large_source_excerpts_keep_thread_within_transport_limit(self):
        path = self.root / "data/plugins/alpha"
        file = path / "main.py"
        file.write_text("#" * 70000 + file.read_text())
        self.row["files"] = fingerprint(path)
        sources, hooks = fb.model.source_bundle(self.root, self.row)
        self.assertEqual(hooks, {"reply": ["command"]})
        self.assertLess(len(json.dumps(sources)), 1024)

    def test_large_plugin_related_lifecycle_code_read_only(self):
        path = self.root / "data/plugins/alpha"
        (path / "main.py").write_text("#" * 18000 + """
@filter.on_llm_request()
async def observe(event):
    # observe mode skips this step
    return False
@filter.command("alpha")
async def reply(event):
    yield event.plain_result("ok")
""")
        self.row["files"] = fingerprint(path)
        sources, hooks = fb.model.source_bundle(self.root, self.row, "observe mode")
        self.assertIn("async def observe", sources["main.py"])
        self.assertNotIn("observe", hooks)

    def test_activation_revalidates_integrity(self):
        self.responses(SOURCE, PLAN)
        self.submit()
        file = fb.path_for(self.root, "alpha", self.row["sha256"])
        plan = json.loads(file.read_bytes())
        plan["status"] = "active"
        file.write_text(json.dumps(plan))
        self.assertIsNone(fb.active_adapter(self.root, self.row))

    def test_staged_feedback_cannot_replace_installed_adapter_or_approve_install(self):
        from fat_fish_management import plugin_autoreview, plugin_overlay, plugin_review

        self.responses(SOURCE, PLAN, SOURCE, PLAN)
        self.submit()
        self.decide("apply")
        (self.root / "instance.json").write_text(json.dumps({"release": str(self.root)}))
        (self.root / "payload-manifest.json").write_text("test")
        staged = self.root / "new"
        staged.mkdir()
        (staged / "main.py").write_bytes((self.root / "data/plugins/alpha/main.py").read_bytes() + b"# upgrade")
        draft = dict(self.row, sha256=checksum(fingerprint(staged)), version="2", host="host",
                     aliases={}, review=[{"capability": "test"}])
        plugin_review.remember(self.root, draft)
        proposal = plugin_overlay.draft(self.root, draft)
        plugin_autoreview.cache(self.root, staged, proposal, "", "alpha")
        fb.submit(self.root, "alpha", draft["sha256"], "report")
        for step in ("apply",):
            fb.decide(self.root, "alpha", draft["sha256"], fb.state(self.root, draft)["id"], step)
        with self.assertRaises(ValueError):
            plugin_overlay.require_review(self.root, draft)
        self.decide("dismiss")
        self.assertTrue(fb.state(self.root, draft))
        self.assertFalse(fb.state(self.root, self.row))

    def test_same_version_other_alias_no_reuse(self):
        self.responses(SOURCE, PLAN)
        self.submit()
        self.decide("apply")
        self.assertIsNone(fb.active_adapter(self.root, dict(self.row, aliases={"alpha":"alpha1"})))
