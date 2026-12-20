import copy
import json
import unittest
from pathlib import Path

try:
    from jsonschema import Draft202012Validator, FormatChecker
except ImportError:
    Draft202012Validator = None
    FormatChecker = None


@unittest.skipIf(Draft202012Validator is None, "jsonschema is required for contract validation")
class WorkWireSchemaTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "protocol" / "work" / "v1"
        schema = json.loads((root / "envelope.schema.json").read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        self.validator = Draft202012Validator(schema, format_checker=FormatChecker())
        self.example = json.loads(
            (root / "fixtures" / "admin-effect.json").read_text(encoding="utf-8")
        )

    def test_device_sync_accepts_only_switches_and_paired_ack_fields(self):
        common = {key: self.example[key] for key in ("version", "message_id", "connection_id")}
        row = dict(key="screen.list", label="屏幕列表", group="设备", enabled=True, available=True)
        report = dict(common, type="device.settings", revision="a"*32, paused=False, features=[row])
        change = dict(common, type="device.configure", revision="a"*32, enabled=False, key="screen.list")
        self.validator.validate(report)
        self.validator.validate(change)
        self.validator.validate(dict(report, reply_to=change["message_id"], accepted=False))
        for invalid in [dict(report, accepted=True), dict(report, reply_to=change["message_id"]),
                        dict(report, features=[dict(row, path="x")]), dict(report, features=[row, row]),
                        dict(change, script="x"), dict(change, key="token"), dict(change, enabled=1),
                        dict(change, revision="A"*32), dict(change, paused=False)]:
            self.assertFalse(self.validator.is_valid(invalid))

    def test_query_result_and_project_preference(self):
        root = Path(__file__).resolve().parents[1] / "protocol" / "work" / "v1"
        packet = json.loads((root / "fixtures/query-missing.json").read_text())
        self.validator.validate(packet)
        self.validator.validate(dict(packet, found=True, state="queued", seq=0))
        self.assertFalse(self.validator.is_valid(dict(packet, found=True)))
        self.assertFalse(self.validator.is_valid(dict(packet, seq=10)))
        self.assertFalse(self.validator.is_valid(dict(packet, preference="remember_project")))

    def test_action_contract_matches_registered_actions(self):
        from fat_fish.work.protocol import ACTIONS

        root = Path(__file__).resolve().parents[1] / "protocol" / "work" / "v1"
        schema = json.loads((root / "actions.schema.json").read_text(encoding="utf8"))
        Draft202012Validator.check_schema(schema)
        self.assertEqual(ACTIONS, set(schema["properties"]["action"]["enum"]))
        validator = Draft202012Validator(schema, format_checker=FormatChecker())
        validator.validate(self.example)
        validator.validate(dict(action="file.list", params={"root": "test", "path": ""}))
        validator.validate(dict(action="project.lookup", params={
            "operation": "find", "project": "", "query": "", "extensions": [".log"], "location": "archive",
            "date_from": "2026-01-01", "date_to": "2026-02-01", "search_text": "find archived logs",
        }))
        for action, params in (("project.lookup", {"operation": "run", "query": ""}),
                               ("file.find", {"root": "test", "query": ""}),
                               ("file.get", {"root":"test", "path":""}),
                               ("agent.run", {"workspace_id":"sample"}),
                               ("effect.play", {"effect":"popup", "buttons":["a"] * 5}),
                               ("project.lookup", {"operation":"run"})):
            self.assertFalse(validator.is_valid(dict(action=action, params=params)))

    def test_canonical_fixture(self):
        self.validator.validate(self.example)

    def test_submission_requires_grant_body_and_expiry(self):
        for field in ("authorization", "params", "submit_by"):
            with self.subTest(field=field):
                invalid = copy.deepcopy(self.example)
                del invalid[field]
                self.assertFalse(self.validator.is_valid(invalid))

    def test_reject_other_roles_and_excessive_lease(self):
        for change in ({"role": "ordinary"}, {"role": "stranger"}, {"lease_seconds": 121}):
            with self.subTest(change=change):
                invalid = copy.deepcopy(self.example)
                invalid["authorization"].update(change)
                self.assertFalse(self.validator.is_valid(invalid))

    def test_version_incompatibility(self):
        self.assertFalse(self.validator.is_valid(dict(self.example, version=2)))

    def test_pending_resolutions_require_body_and_exact_preview_digest(self):
        common = {key: self.example[key] for key in ("version", "message_id", "connection_id", "task_id")}
        common["request_id"] = "3fa9cb77-9867-4ffc-bcfe-45b11eecc13a"
        answer = dict(common, type="task.answer", answer="Use the test fixture")
        approval = dict(common, type="task.approval", digest="a" * 64, approved=False)
        self.validator.validate(answer)
        self.validator.validate(approval)
        self.assertFalse(self.validator.is_valid(dict(answer, answer="")))
        self.assertFalse(self.validator.is_valid(dict(approval, digest="invalid")))
        self.assertFalse(self.validator.is_valid(dict(approval, approved="true")))

    def test_artifact_offer_validates_integrity_metadata(self):
        offer = {
            "version": 1, "type": "artifact.offer",
            "message_id": "61dd7f72-05be-4873-92a0-61373ccdec9f",
            "artifact_id": "a1", "task_id": self.example["task_id"], "filename": "report.txt",
            "transfer_id": "c2292865-705f-460b-9187-7788495e0f46",
            "content_type": "text/plain", "size": 100, "sha256": "f" * 64,
        }
        self.validator.validate(offer)
        self.assertFalse(self.validator.is_valid(dict(offer, size=268435457)))
        self.assertFalse(self.validator.is_valid(dict(offer, sha256="invalid")))
