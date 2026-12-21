"""Batch 1 management regressions using isolated synthetic instances."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fat_fish_management import controller as c, windows
from fat_fish_management.components import communication_health, lifecycle, llbot_status
from fat_fish_management.configure_onebot import configure
from fat_fish_management.instance import require_verified_instance, initialize
from fat_fish_management.lifecycle_lock import exclusive

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from fat_fish.adapters.connection_health import probe


class ManagementTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.installation = c.owned_root(self.root / 'install', create=True)
        self.instance = self.installation / 'instance'
        (self.instance / 'private').mkdir(parents=True)
        (self.instance / 'data').mkdir()
        self.token = 'synthetic-test-secret'
        self.platform = dict(id='feiyu-onebot', type='aiocqhttp', enable=True,
                             ws_reverse_host='127.0.0.1', ws_reverse_port=6199,
                             ws_reverse_token=self.token)
        self.config = self.instance / 'data/cmd_config.json'
        c.atomic(self.config, {'platform': [self.platform]})
        (self.instance / 'private/onebot-token.txt').write_text(self.token)

    def dispatch(self, *args):
        return c.dispatch(c.parser().parse_args(['--root', str(self.installation), *args]))

    def official_layout(self):
        path = self.root / 'official'
        (path/'bin/llbot').mkdir(parents=True)
        (path / 'bin/llbot/llbot.js').write_text('exit /b 99\n')
        c.atomic(path / 'bin/llbot/package.json', {'version': '9.0.13', 'name': 'llonebot-dist'})
        return path

    def test_component_selection_preserves_dependencies(self):
        self.assertEqual(c.selection('chat,llbot'), {'core', 'plugins', 'astrbot', 'python', 'llbot'})
        self.assertIn('embedding', c.selection('embedding'))
        with self.assertRaises(c.Fault):
            c.selection('work')

    def test_memory_cutover_keeps_control_state_without_copying_old_memories(self):
        from contextlib import closing

        from fat_fish.core.identity import IdentityDirectory
        from fat_fish.communication.model import Account, ProviderId
        from fat_fish_management.data_integrity import validate
        from fat_fish_management.memory_cutover import complete_memory_cutover, discard_retired_memory
        from fat_fish.tasks.store import TaskStore

        private = self.instance / "private"
        original = IdentityDirectory(private / "ffa-mem0-identities.sqlite3")
        owner = Account(ProviderId("qq", "test"), "42")
        original.confirm_owner_challenge(owner, original.issue_owner_challenge(owner))
        principal = original.principal_id(owner)
        c.atomic(private / "ffa-mem0.json", {"enabled": True, "content_cards": True, "retired": "old"})
        legacy = private / "ffa-mem0"
        legacy.mkdir()
        with closing(sqlite3.connect(legacy / "governance.sqlite3")) as db, db:
            db.execute("CREATE TABLE policy (scope TEXT, enabled INTEGER, revision INTEGER)")
            db.execute("INSERT INTO policy VALUES ('configured-scope', 0, 99)")
            db.execute("CREATE TABLE job (body TEXT)")
            db.execute("INSERT INTO job VALUES ('discard this old memory')")
        store = TaskStore(private / "ffa-external-reads.db")
        target = "https://www.bilibili.com/opus/1234"
        offer = store.claim_recommendation(principal, target)
        store.settle_recommendation(principal, target, offer, submitted=True, share_evidence={
            "bot": "42", "memory_id": "old-memory", "event_id": "old-event", "revision": 99,
            "card_id": "old-card", "card_version": 1,
        })
        epoch = 1_800_000_000
        complete_memory_cutover(self.instance, epoch)
        complete_memory_cutover(self.instance, epoch)
        self.assertEqual(IdentityDirectory(private / "ffa-identities-v2.sqlite3").principal_id(owner), principal)
        self.assertEqual(json.loads((private / "ffa-living-memory.json").read_text(encoding="utf-8")),
                         {"enabled": True, "content_cards": True, "cutover_at": epoch})
        with closing(sqlite3.connect(private / "ffa-living-memory/governance.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT scope,enabled,revision FROM policy").fetchall(),
                             [("configured-scope", 0, 0)])
            for table in ("job", "publication", "content_card", "tombstone"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone(), (0,))
        self.assertEqual(store.share_offer(offer, principal)["evidence"], {"bot": "42", "retired_card": True})
        self.assertIn(target, store.recommendation_exclusions(principal))
        self.assertFalse(legacy.exists())
        self.assertFalse((private / "ffa-mem0.json").exists())
        self.assertFalse((private / "ffa-mem0-identities.sqlite3").exists())

        plugin_db = self.instance / "data/plugin_data/astrbot_plugin_livingmemory/memory.db"
        plugin_db.parent.mkdir(parents=True)
        with closing(sqlite3.connect(plugin_db)) as db, db:
            db.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY)")
        self.assertIn(plugin_db.relative_to(self.instance).as_posix(), validate(self.instance, None)["sqlite"])

        discard_retired_memory(self.instance)
        self.assertFalse((self.instance / ".memory-retirement").exists())

    def test_completed_memory_cutover_disallows_old_release_activation(self):
        from fat_fish_management.manage import activate

        retired = self.root / "retired-release"
        retired.mkdir()
        c.atomic(retired / "release.json", {"schema": 1, "vendor": []})
        pointer = self.instance / "instance.json"
        current = {"schema": 1, "release": str(self.root / "active-release"), "memory_engine": "living_memory"}
        c.atomic(pointer, current)
        with patch("fat_fish_management.manage.process", return_value=None), \
                patch("fat_fish_management.manage.verify_release"):
            with self.assertRaisesRegex(ValueError, "Cannot activate a retired memory backend"):
                activate(self.instance, retired)
        self.assertEqual(json.loads(pointer.read_text(encoding="utf-8")), current)

    def test_snapshot_excludes_latency_probe_and_its_outputs(self):
        from fat_fish_management.instance import backup

        release = self.root / 'release'
        release.mkdir()
        c.atomic(release / 'release.json', {'vendor': []})
        c.atomic(release / 'payload-manifest.json', [])
        c.atomic(self.instance / 'instance.json', {'release': str(release)})
        for name in ('private/ffa-lark-latency', 'private/latency-traces.jsonl',
                     'latency-client.jsonl', 'diagnostics/latency_probe/probe.py',
                     'private/ffa-dsh-abc/work/temporary', 'private/ffa-public-audio/tmp',
                     'private/xhs/venv/bin/python', 'private/xhs/account.json',
                     'private/xhs/venv.previous/pyvenv.cfg', 'private/xhs/links/secret',
                     'private/ffa-public-vision/tmp', 'diagnostics/keep.txt'):
            path = self.instance / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('fixture', encoding='utf-8')
        snapshot = self.root / 'snapshot'
        with patch('fat_fish_management.data_integrity.validate', return_value={}):
            backup(self.instance, snapshot)
        manifest = json.loads((snapshot / 'manifest.json').read_text())
        self.assertEqual({item['path'] for item in manifest['files']},
                         {'private/onebot-token.txt', 'data/cmd_config.json', 'diagnostics/keep.txt'})

    def test_restore_reopens_read_tasks_but_disarms_old_external_authority(self):
        from fat_fish.core.identity import IdentityDirectory
        from fat_fish.external_platform.bili_access import BiliAccessStore
        from fat_fish.external_platform.interaction_settings import InteractionSettings
        from fat_fish.external_platform.policy import Admission
        from fat_fish.external_platform.publication import PublicationStore
        from fat_fish.tasks.store import TaskStore
        from fat_fish_management.instance import backup, restore

        release = self.root / "release"
        (release / "plugins").mkdir(parents=True)
        c.atomic(release / "release.json", {"vendor": []})
        c.atomic(release / "payload-manifest.json", [])
        c.atomic(self.instance / "instance.json", {"schema": 1, "release": str(release)})
        private = self.instance / "private"
        c.atomic(private / "instance-identity.json", {"schema": 2, "mode": "verified"})
        from fat_fish.communication.model import Account, ProviderId

        identities = IdentityDirectory(private / "ffa-identities-v2.sqlite3")
        issuer = Account(ProviderId("qq", "fixture"), "10")
        identities.confirm_owner_challenge(issuer, identities.issue_owner_challenge(issuer))
        target_account = Account(ProviderId("bilibili", "fixture"), "456")
        identities.invite(issuer, issuer, target_account, context="fixture-bot")
        from hashlib import sha256
        bound = Account(ProviderId("bilibili", "fixture"), "457")
        token = identities.invite(issuer, issuer, bound, context="fixture-receipt")
        digest = sha256(token.encode()).hexdigest()
        identities.confirm_scoped_invitation(bound, digest, "fixture-receipt", identities.clock(),
                                            authorize=lambda: True, acknowledge=True)

        owner = Admission(authenticated=True, owner=True)
        policy = InteractionSettings(private / "ffa-external-policy.db")
        self.assertTrue(policy.apply(owner, True).enabled)
        access = BiliAccessStore(policy.path, "42")
        access.change("99", "grant-dm", authorize_owner=lambda: True)
        access.sync_chat_bindings({"457": "owner-link"})
        access.observe_relationship("457", authenticated_bot="42", bot_follows=True, peer_follows=True,
                                    revision=access.revision("457"))
        access.change("458", "revoke-dm", authorize_owner=lambda: True)
        prior_revision = access.dm_revision("457")
        c.atomic(private / "ffa-bilibili-runtime.json", {
            "FFA_BILI_WHALE_PROFILE_DIR": str(self.root / "old-profile"),
            "FFA_BILI_ENABLE_PRIVATE_CHAT": "1",
        })
        ledger = PublicationStore(private / "ffa-external-operations.db")
        queue = TaskStore(private / "ffa-external-reads.db")
        now = time.time()
        self.assertIsNotNone(ledger.configure_daily("owner", authorize_owner=lambda: True, scopes=("summary",),
                                                   timezone="UTC", expires=now+3600))
        content = {"body": "fixture", "audience": "public", "media": []}

        def approve(operation):
            version, digest = ledger.save("owner", operation, content, previous_version=0)
            args = ("owner", operation, version, digest)
            self.assertTrue(ledger.previewed(*args, artifact=("text", "d"*64)))
            self.assertTrue(ledger.approve(*args, operation, expires=now+240))
            return args

        approval = approve("past-approval")
        from fat_fish.external_platform.xhs_interaction import InteractionLedger
        from fat_fish.tasks.xhs_publication import XhsPublication

        bot = "a"*24
        native_id = "b"*24
        work = private / "xhs" / bot
        work.mkdir(parents=True)
        (work.parent / "account.json").write_text("fixture-credential")
        (work / "settings.json").write_text("fixture-autonomous-policy")
        interaction = InteractionLedger(work / "xhs-interaction.sqlite3", bot)
        with interaction.transaction() as db:
            db.execute("INSERT INTO xhs_policy VALUES (?,?)", (bot, "fixture-policy"))
            db.execute("""INSERT INTO xhs_action(bot,op,action,note,started,scope)
                          VALUES (?,?,?,?,?,?)""", (bot, "private-op", "reply", native_id, 10, "private-scope"))
        XhsPublication(ledger, None, lambda *_: False)
        with ledger._transaction() as db:
            body = json.dumps({"kind": "xhs_note", "body": "private-xhs-draft"})
            for op, state in (("xhs1", "approved"), ("xhs2", "unknown")):
                db.execute("INSERT INTO publication VALUES (?,?,1,?,?,?,?,99,NULL)",
                           (op, op, body, "digest", state, "approval-" + op))
                db.execute("INSERT INTO publication_version VALUES (?,1,?,?)", (op, body, "digest"))
                db.execute("INSERT INTO publication_image_asset VALUES (?,1,?,99)", (op, b"private-xhs-image"))
            db.execute("INSERT INTO xhs_dispatch VALUES ('xhs2',10,'private-uploads',?,'submitted')", (native_id,))
        pending = approve("sent-pending")
        self.assertIsNotNone(ledger.claim(*pending, authorize=lambda: True))
        self.assertTrue(ledger.remember_submission(*pending, native_id="321", account="42", submitted_at=now))
        read = queue.submit("room", "read", {"target": "fixture"}, priority=2, expires=now+600)
        audio = queue.submit("room", "audio", {"audio_transcription": {}}, priority=2, expires=now+600)
        queue.set_recommendation_plan("owner", {"bot": "42"}, authorize=lambda: True)
        recommendation = queue.submit("room", "recommendation", {"recommendation": {}},
                                      priority=3, expires=now+600)
        account_reply = queue.submit("room", "account-reply", {"account_reply": 1},
                                     priority=3, expires=now+600)
        batch = queue.submit("room", "batch", {"exploration": {"deliver_on_complete": True}},
                             priority=3, expires=now+600)
        child = queue.submit("room", "batch-child", {"exploration": {"batch_parent": batch}},
                             priority=3, expires=now+600)
        self.assertIsNotNone(queue.claim_recommendation("owner", "fixture", "2030-01-01"))

        snapshot, target = self.root / "snapshot", self.root / "restored"
        ffmpeg = self.root / "ffmpeg-executable"
        ffmpeg.write_bytes(b"test fixture")
        with patch.dict(sys.modules, {"imageio_ffmpeg": SimpleNamespace(get_ffmpeg_exe=lambda: str(ffmpeg))}):
            backup(self.instance, snapshot)
            restore(snapshot, target, release)
        restored = target / "private"
        recovered = PublicationStore(restored / ledger.path.name)
        self.assertEqual(ledger.operation_state("xhs1", "xhs1", 1, "digest"), "approved")
        for directory in (snapshot / "payload/private", restored):
            self.assertFalse((directory / "xhs").exists())
            copied = directory / ledger.path.name
            for marker in (b"private-xhs-draft", b"private-xhs-image", b"private-uploads", b"private-scope"):
                self.assertNotIn(marker, copied.read_bytes())
            with PublicationStore(copied)._transaction() as db:
                self.assertIsNone(db.execute("SELECT id FROM publication WHERE id IN ('xhs1','xhs2')").fetchone())
                self.assertEqual({tuple(row) for row in db.execute(
                    "SELECT action,note,state FROM xhs_detached_history")},
                    {("publish", native_id, "submitted"), ("reply", native_id, "unknown")})
        self.assertIsNone(recovered.claim(*approval, authorize=lambda: True))
        self.assertTrue(recovered.previewed(*approval, artifact=("text", "e"*64)))
        self.assertFalse(recovered.daily_policy("owner")["enabled"])
        self.assertEqual(recovered.pending_submission(*pending)[1], "321")
        copied = InteractionSettings(restored / policy.path.name)
        self.assertFalse(copied.apply(owner).enabled)
        restored_access = BiliAccessStore(copied.path, "42")
        self.assertFalse(restored_access.resolve("99", authenticated=True, reachable=True)["may_reply"])
        self.assertFalse(restored_access.resolve("457", authenticated=True)["bot_follows"])
        self.assertEqual(restored_access.closed_dm_revision("457"), prior_revision + 1)
        restored_access.sync_chat_bindings({"457": "owner-link", "458": "blocked-link"})
        self.assertIsNotNone(restored_access.dm_revision("457"))
        self.assertIsNone(restored_access.dm_revision("458"))
        from fat_fish_management.desktop_controls import runtime_environment
        runtime = {"FFA_BILI_ENABLE_PRIVATE_CHAT": "1"}
        runtime_environment(target, runtime)
        self.assertEqual(runtime["FFA_BILI_ENABLE_PRIVATE_CHAT"], "0")
        self.assertNotIn("FFA_BILI_WHALE_PROFILE_DIR", runtime)
        copied_queue = TaskStore(restored / queue.path.name)
        copied_identities = IdentityDirectory(restored / "ffa-identities-v2.sqlite3")
        self.assertFalse(copied_identities.scoped_invitation_peers("fixture-bot"))
        self.assertTrue(identities.pending_binding_receipts("fixture-receipt"))
        self.assertFalse(copied_identities.pending_binding_receipts("fixture-receipt"))
        self.assertEqual(copied_identities.principal_id(bound), identities.principal_id(bound))
        self.assertEqual(identities.scoped_invitation_peers("fixture-bot"), ("456",))
        self.assertEqual(copied_queue.status("room", read)["state"], "queued")
        self.assertEqual(copied_queue.status("room", audio)["state"], "cancelled")
        self.assertEqual(copied_queue.status("room", recommendation)["state"], "cancelled")
        for task in (account_reply, batch, child):
            self.assertEqual(copied_queue.status("room", task)["state"], "cancelled")
        self.assertFalse(copied_queue.recommendation_plans("owner"))
        self.assertIsNone(copied_queue.claim_recommendation("owner", "fixture"))
        self.assertTrue(queue.recommendation_plans("owner"))
        self.assertEqual(ledger.operation_state(*approval), "approved")
        self.assertTrue(policy.apply(owner).enabled)

    def test_health_before_install_is_diagnostic(self):
        result = self.dispatch('health')
        self.assertEqual(result['connection']['model_call'], 'not_checked')
        self.assertFalse(result['connection']['onebot']['connected'])
        self.assertIsNone(result['connection']['qq_login'])
        self.assertEqual({row['id']: row['state'] for row in result['components']}['astrbot'],
                         'not_installed')

    def test_unregistered_transport_is_unknown(self):
        result = llbot_status({})
        self.assertEqual(result['state'], 'waiting_for_user')
        self.assertIsNone(result['program_present'])
        self.assertIsNone(result['running'])

    @unittest.skipUnless(os.name == 'nt', 'Windows official release layout')
    def test_register_and_recheck_official_program(self):
        official = self.official_layout()
        before = {p.name: p.read_bytes() for p in official.rglob('*') if p.is_file()}
        self.assertIsNone(windows.llbot_launcher(official, '0.0.0'))
        self.assertTrue(self.dispatch('register-external', 'llbot', '--path', str(official),
                                      '--version', '9.0.13')['registered_read_only'])
        status = self.dispatch('component', 'llbot', 'health')
        self.assertTrue(status['program_present'])
        self.assertEqual(status['ownership'], 'official-external')
        self.assertIsNone(status['running'])
        for action in ('start', 'stop', 'restart'):
            result = self.dispatch('component', 'llbot', action)
            self.assertFalse(result['complete'])
            self.assertEqual(result['operations'][0]['requested_action'], action)
        self.assertEqual(before, {p.name: p.read_bytes() for p in official.rglob('*') if p.is_file()})
        (official / 'bin/llbot/llbot.js').unlink()
        self.assertEqual(self.dispatch('component', 'llbot', 'status')['state'], 'unhealthy')

    def test_registration_rejects_managed_directory(self):
        with self.assertRaises(c.Fault) as exc:
            self.dispatch('register-external', 'llbot', '--path', str(self.installation),
                          '--version', '9.0.13')
        self.assertEqual(exc.exception.kind, 'read_only')

    def test_llbot_install_requests_official_flow_without_creating_root(self):
        target = self.root / 'not-created'
        options = c.parser().parse_args(['--root', str(target), 'install', '--components', 'llbot'])
        with self.assertRaises(c.Fault) as exc:
            c.dispatch(options)
        self.assertEqual(exc.exception.kind, 'needs_input')
        self.assertFalse(target.exists())

    def test_unknown_installation_components_are_refused_without_mutation(self):
        metadata = self.installation / 'installation.json'
        c.atomic(metadata, {'schema_version': 1, 'components': {'unsupported': {'installed': True}}})
        before = metadata.read_bytes()
        with self.assertRaises(c.Fault) as exc:
            self.dispatch('status')
        self.assertEqual(exc.exception.kind, 'incompatible')
        self.assertEqual(metadata.read_bytes(), before)

    def test_lifecycle_distinguishes_install_init_process_and_fault(self):
        component = dict(installed=True, program_present=True, running=None)
        self.assertEqual(lifecycle(component)['state'], 'installed')
        self.assertEqual(lifecycle(component, initialized=False)['state'], 'not_initialized')
        self.assertEqual(lifecycle(dict(component, running=True))['state'], 'running')
        self.assertEqual(lifecycle(dict(component, running=False))['state'], 'stopped')
        self.assertEqual(lifecycle(dict(component, running=True, dirty=True))['state'], 'unhealthy')
        self.assertEqual(lifecycle(dict(component, program_present=False))['state'], 'unhealthy')

    def test_runtime_binding_is_idempotent_and_keeps_private_token(self):
        original = self.config.read_bytes()
        for _ in range(2):
            result = configure(self.instance, '100000001')
            self.assertEqual(result['reverse_ws_url'], 'ws://127.0.0.1:6199/ws')
            self.assertNotIn(self.token, json.dumps(result))
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(c.read(self.instance / 'private/bot-identity.json'), {'bot_id': '100000001'})
        with self.assertRaisesRegex(ValueError, 'differs'):
            configure(self.instance, '100000002')

    def test_verified_instance_initializes_local_databases_and_registers_bound_bot(self):
        from fat_fish.communication.model import ProviderId
        from fat_fish_management.instance import require_platform_gateway_release, require_verified_instance
        from fat_fish.communication.registry import ProviderRegistry
        from fat_fish.core.identity import IdentityDirectory
        from fat_fish.memory.gateway_runtime import IDENTITY_DATABASE

        target = self.root / 'verified'
        release = self.root / 'release'
        (release / 'plugins').mkdir(parents=True)
        c.atomic(release / 'release.json', {'vendor': []})
        (release / 'payload-manifest.json').write_text('[]')
        ffmpeg = SimpleNamespace(get_ffmpeg_exe=lambda: 'fixture')
        with patch.dict(sys.modules, {'imageio_ffmpeg': ffmpeg}), patch(
            'fat_fish_management.instance.link_or_copy'
        ), patch('fat_fish_management.instance.protect_boundary'), patch(
            'fat_fish_management.instance.subprocess.run'
        ):
            initialize(target, release, seed_persona=False)
        require_verified_instance(target)
        gateway_entry = release / 'astrbot/astrbot/core/fat_fish_gateway.py'
        gateway_entry.parent.mkdir(parents=True)
        gateway_entry.write_text('from fat_fish.gateway.scoped_gateway import ScopedGateway')
        with self.assertRaisesRegex(ValueError, 'retired gateway'):
            require_platform_gateway_release(release)
        gateway_entry.write_text('from fat_fish.gateway.platform_gateway import PlatformGateway')
        require_platform_gateway_release(release)
        private = target / 'private'
        self.assertFalse((private / 'p2c-access.json').exists())
        with self.assertRaises(c.Fault):
            c.parser().parse_args(['install', '--owner', '12345'])
        self.assertEqual(IdentityDirectory(private / IDENTITY_DATABASE).owner_account(), None)
        self.assertFalse((private / "ffa-memory.sqlite3").exists())
        self.assertFalse((private / "ffa-mem0/governance.sqlite3").exists())
        from fat_fish_management.data_integrity import validate
        self.assertIn("private/" + IDENTITY_DATABASE, validate(target, release)["sqlite"])
        legacy = private / "ffa-identities.sqlite3"
        legacy.touch()
        with self.assertRaisesRegex(ValueError, "Legacy memory or identity data"):
            validate(target, release)
        legacy.unlink()
        registry = ProviderRegistry(private / 'ffa-communication.json')
        self.assertEqual(registry.configured(), {})
        c.atomic(target / 'data/cmd_config.json', {'platform': [self.platform]})
        (private / 'onebot-token.txt').write_text(self.token)
        for _ in range(2):
            configure(target, '100000001')
        self.assertEqual(list(registry.configured()), [ProviderId('qq', 'feiyu-onebot')])

    def test_binding_rejects_bad_listener_and_token(self):
        for field, value in [('ws_reverse_host', '0.0.0.0'), ('ws_reverse_port', True),
                             ('ws_reverse_token', 'wrong-token'), ('enable', False)]:
            with self.subTest(field=field):
                c.atomic(self.config, {'platform': [dict(self.platform, **{field: value})]})
                with self.assertRaises(ValueError):
                    configure(self.instance, '100000001')
        self.assertFalse((self.instance / 'private/bot-identity.json').exists())

    def test_second_qq_adapter_is_refused(self):
        for other in ({'type': 'qq_official'}, {'type': 'qq_official_webhook'},
                      dict(self.platform, id='another-onebot')):
            with self.subTest(other=other['type']):
                c.atomic(self.config, {'platform': [self.platform, dict(other, enable=True)]})
                with self.assertRaisesRegex(ValueError, 'only the managed OneBot'):
                    configure(self.instance, '100000001')
        self.assertFalse((self.instance / 'private/bot-identity.json').exists())

    def test_binding_respects_live_writer_lock_and_dirty_marker(self):
        with exclusive(self.instance):
            with self.assertRaises(RuntimeError):
                configure(self.instance, '100000001')
        (self.instance / 'private/DIRTY').touch()
        with self.assertRaisesRegex(ValueError, '请先正常停止肥鱼助手'):
            configure(self.instance, '100000001')

    def test_lock_released_after_error_and_does_not_append(self):
        lock = self.instance / 'private/.instance-lock'
        lock.write_bytes(b'0')
        with self.assertRaisesRegex(ValueError, 'test exception'):
            with exclusive(self.instance):
                raise ValueError('test exception')
        for _ in range(3):
            with exclusive(self.instance):
                with self.assertRaises(RuntimeError):
                    with exclusive(self.instance):
                        self.fail('lock unexpectedly acquired')
        self.assertEqual(lock.read_bytes(), b'0')

    def test_installation_lock_reports_busy(self):
        with c.installation_lock(self.installation):
            with self.assertRaises(c.Fault) as exc:
                with c.installation_lock(self.installation):
                    self.fail('installation lock unexpectedly acquired')
        self.assertEqual(exc.exception.kind, 'busy')

    def test_public_cli_returns_pending_without_launching_external_process(self):
        completed = subprocess.run(
            [sys.executable, '-B', '-I', 'ffa.py', '--root', str(self.installation), 'restart'],
            capture_output=True, text=True, check=True,
        )
        result = json.loads(completed.stdout)
        self.assertFalse(result['data']['complete'])
        self.assertEqual(result['data']['operations'][0]['id'], 'llbot')

    def test_windows_diagnostics_routes_core_interpreter(self):
        chat = self.root / 'chat-python.exe'
        record = {'schema_version': 1, 'components': {'python': {'installed': True}},
                  'chat_python': str(chat)}
        c.atomic(self.installation / 'installation.json', record)
        with patch.object(windows, 'verify_environment', return_value={'checked': True}) as verify:
            self.assertTrue(self.dispatch('component', 'python', 'integrity')['checked'])
            verify.assert_called_once_with(self.installation, chat)

    def test_migration_plan_accepts_only_ffa_components_and_current_schema(self):
        try:
            from fat_fish_management.migration import LOCKS, validate_snapshot
        except ModuleNotFoundError as exc:
            if exc.name == 'cryptography':
                self.skipTest('Run with FFA runtime dependencies to check migration plans')
            raise
        snapshot = self.root / 'snapshot'
        c.atomic(snapshot / 'manifest.json', {'schema': 2, 'files': []})
        plan = {'schema': 2, 'components': ['python', 'astrbot', 'plugins'],
                'locks': {name: c.digest(c.PROJECT / 'manifests' / name) for name in LOCKS}}
        path = snapshot / 'installation-plan.json'
        c.atomic(path, plan)
        self.assertEqual(validate_snapshot(snapshot)[1], plan)
        c.atomic(path, dict(plan, components=plan['components'] + ['llbot']))
        with self.assertRaisesRegex(ValueError, 'Unsupported components'):
            validate_snapshot(snapshot)
        c.atomic(path, dict(plan, schema=1))
        with self.assertRaisesRegex(ValueError, 'Unsupported installation plan'):
            validate_snapshot(snapshot)


class ProtocolTest(unittest.IsolatedAsyncioTestCase):
    def context(self, result=None, identity=None, *, connected=True):
        bot = SimpleNamespace(
            _wsr_api_clients={'100000001': object()} if connected else {},
            _wsr_event_clients={object()},
            call_action=AsyncMock(side_effect=[
                {'online': True, 'good': True} if result is None else result,
                {'user_id': 100000001} if identity is None else identity,
            ]),
        )
        platform = SimpleNamespace(bot=bot, config={'id': 'feiyu-onebot'})
        return SimpleNamespace(platform_manager=SimpleNamespace(get_insts=lambda: [platform])), bot

    async def test_ready_evidence_never_claims_chat_or_model(self):
        context, bot = self.context()
        result = communication_health(await probe(context, '100000001'))
        self.assertTrue(result['onebot']['connected'])
        self.assertTrue(result['astrbot_connected'])
        self.assertTrue(result['onebot_service_ready'])
        self.assertTrue(result['qq_login'])
        self.assertEqual(result['business_chat'], 'not_checked')
        self.assertEqual([call.args[0] for call in bot.call_action.await_args_list],
                         ['get_status', 'get_login_info'])

    async def test_disconnected_channels_skip_protocol_actions(self):
        context, bot = self.context(connected=False)
        result = await probe(context, '100000001')
        self.assertFalse(result['astrbot_connected'])
        self.assertIsNone(result['qq_online'])
        bot.call_action.assert_not_awaited()

    async def test_online_and_identity_do_not_substitute_for_each_other(self):
        context, _ = self.context(identity={'user_id': 100000002})
        result = await probe(context, '100000001')
        self.assertFalse(result['connected'])
        self.assertTrue(result['qq_online'])
        self.assertFalse(result['identity_matches'])

    async def test_protocol_failure_keeps_transport_observation(self):
        context, _ = self.context(result=TimeoutError())
        result = await probe(context, '100000001')
        self.assertTrue(result['astrbot_connected'])
        self.assertIsNone(result['onebot_ready'])
        self.assertFalse(result['connected'])


class EvidenceTest(unittest.TestCase):
    def test_evidence_requires_fresh_owned_process_and_strict_flags(self):
        try:
            from fat_fish_management.connection_health import read_connection
        except ModuleNotFoundError as exc:
            if exc.name == 'psutil':
                self.skipTest('Run with FFA runtime dependencies to check live-writer evidence')
            raise
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'private/runtime-health.json'
            c.atomic(root / 'instance.json', {'deployment_id': 'synthetic'})
            record = dict(schema=2, pid=17, deployment_id='synthetic', time=time.time(),
                          connected=True, reason='ready', astrbot_connected=True,
                          onebot_ready=True, qq_online=True, identity_matches=True, core_loaded=True)
            with patch('fat_fish_management.connection_health.process', return_value=SimpleNamespace(pid=17)):
                c.atomic(path, record)
                self.assertTrue(read_connection(root)['connected'])
                for overrides in ({'time': time.time() - 30}, {'deployment_id': 'other'},
                                  {'pid': 18}, {'qq_online': 'true'}):
                    with self.subTest(overrides=overrides):
                        c.atomic(path, dict(record, **overrides))
                        self.assertFalse(read_connection(root)['connected'])


class LLBotReleaseTest(unittest.TestCase):
    def setUp(self):
        from hashlib import sha256
        from zipfile import ZipFile
        from fat_fish_management import llbot_runtime as llbot

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.local = Path(temporary.name)
        self.root = c.owned_root(self.local / 'ffa', create=True)
        self.destination = self.local / 'official'
        self.archive = self.local / 'official.zip'
        self.program = {'bin/llbot/package.json': json.dumps({'name': 'llonebot-dist', 'version': '9.0.13'}),
                        'native/fixture.node': 'synthetic only',
                        **{name: 'synthetic only' for name in llbot.PROGRAM_FILES
                           if name != 'bin/llbot/package.json'}}
        with ZipFile(self.archive, 'w') as package:
            for path, value in self.program.items():
                package.writestr(path, value)
        self.lock = dict(version='9.0.13', launcher='bin/llbot/llbot.js', filename='official.zip',
                         url='https://github.com/LuckyLilliaDev/LuckyLilliaBot/releases/download/v9.0.13/official.zip',
                         size=self.archive.stat().st_size, sha256=sha256(self.archive.read_bytes()).hexdigest())
        original_load = c.load

        def load(name):
            return self.lock if name == llbot.LOCK else original_load(name)

        for module in (c, llbot, windows):
            load_patch = patch.object(module, 'load', side_effect=load)
            load_patch.start()
            self.addCleanup(load_patch.stop)

    def invoke(self, *args):
        return c.dispatch(c.parser().parse_args(['--root', str(self.root), 'llbot', *args]))

    def install(self):
        return self.invoke('acquire', '--destination', str(self.destination),
                           '--archive', str(self.archive), '--offline')

    @unittest.skipUnless(os.name == 'nt', 'Windows release layout')
    def test_acquisition_is_independent_and_idempotent(self):
        self.assertTrue(self.install()['registered'])
        self.assertTrue(self.install()['registered'])
        self.assertEqual(c.state(self.root)['components']['llbot']['ownership'], 'official-external')
        self.assertFalse((self.destination / 'config').exists())
        for name, content in self.program.items():
            self.assertEqual((self.destination / name).read_bytes(), content.encode())
        with self.assertRaisesRegex(c.Fault, '不能静默替换'):
            self.invoke('acquire', '--destination', str(self.local / 'other'))

    @unittest.skipUnless(os.name == 'nt', 'Windows release layout')
    def test_bad_zip_and_unknown_directory_are_preserved(self):
        self.archive.write_bytes(b'bad archive')
        with self.assertRaisesRegex(c.Fault, 'SHA256'):
            self.install()
        self.assertFalse(self.destination.exists())
        self.destination.mkdir()
        sentinel = self.destination / 'unrelated'
        sentinel.write_text('preserve')
        with self.assertRaises(c.Fault) as exc:
            self.install()
        self.assertEqual(exc.exception.kind, 'read_only')
        self.assertEqual(sentinel.read_text(), 'preserve')

    @unittest.skipUnless(os.name == 'nt', 'Windows release layout')
    def test_launch_refuses_unverified_or_modified_program(self):
        self.install()
        with patch.object(windows, 'launch_llbot') as launch:
            (self.destination / 'native/fixture.node').write_text('modified')
            with self.assertRaisesRegex(c.Fault, '已校验'):
                self.invoke('launch')
            launch.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows release layout')
    def test_launch_uses_only_verified_launcher_and_blocks_duplicate(self):
        self.install()
        from fat_fish_management import llbot_runtime as llbot
        with patch.object(llbot, 'webui_state', return_value='not_listening'), \
                patch.object(windows, 'running_process_creation', return_value=919), \
                patch.object(windows, 'launch_llbot', return_value=SimpleNamespace(pid=912)) as launch:
            response = self.invoke('launch', '--webui-port', '5999')
            self.assertEqual(response['webui_url'], 'http://127.0.0.1:5999/')
            launch.assert_called_once()
            actual_path, launcher, port = launch.call_args.args
            self.assertTrue(actual_path.samefile(self.destination))
            self.assertEqual((launcher, port), ('bin/llbot/llbot.js', 5999))
            self.assertTrue(self.invoke('status')['tracked_launcher_running'])
            self.assertEqual(self.invoke('status')['webui_url'], response['webui_url'])
            with self.assertRaises(c.Fault) as exc:
                self.invoke('launch')
            self.assertEqual(exc.exception.kind, 'busy')
            launch.assert_called_once()

    def test_webui_opens_only_after_public_loopback_verification(self):
        from fat_fish_management import llbot_runtime as llbot
        with patch.object(llbot, 'webui_state', return_value='unexpected_http_service'), \
                patch.object(windows, 'open_llbot_webui') as browser:
            with self.assertRaises(c.Fault):
                self.invoke('webui')
            browser.assert_not_called()
        with patch.object(llbot, 'webui_state', return_value='reachable'), \
                patch.object(windows, 'open_llbot_webui') as browser:
            self.assertTrue(self.invoke('webui')['opened'])
            browser.assert_called_once_with('http://127.0.0.1:3080/')

    def test_guide_and_clipboard_keep_credential_out_of_response(self):
        token = 'synthetic-clipboard-secret'
        target = self.root / 'instance'
        c.atomic(self.root / 'installation.json', {'schema_version': 1, 'instance': 'instance'})
        c.atomic(target / 'private/bot-identity.json', {'bot_id': '100000001'})
        (target / 'private/onebot-token.txt').write_text(token)
        c.atomic(target / 'data/cmd_config.json', {'platform': [
            {'id': 'feiyu-onebot', 'type': 'aiocqhttp', 'enable': True, 'ws_reverse_token': token,
             'ws_reverse_host': '127.0.0.1', 'ws_reverse_port': 6199},
        ]})
        guide = self.invoke('guide')
        self.assertEqual(guide['reverse_websocket_url'], 'ws://127.0.0.1:6199/ws')
        self.assertNotIn(token, json.dumps(guide))
        with patch.object(windows, 'copy_to_clipboard') as clip:
            self.assertNotIn(token, json.dumps(self.invoke('copy', 'token')))
            clip.assert_called_once_with(token)
        self.assertEqual(self.invoke('stop')['stopped'], False)

    def test_official_download_ignores_alternate_mirrors_and_reuses_verified_cache(self):
        import io
        from fat_fish_management.dependencies import acquire

        class Response(io.BytesIO):
            url = self.lock['url']
            headers = {}

        cache = self.local / 'cache'
        opener = SimpleNamespace(open=unittest.mock.Mock(return_value=Response(self.archive.read_bytes())))
        lock = dict(self.lock, mirrors=['https://unapproved.invalid/wrong.zip'])
        with patch('urllib.request.build_opener', return_value=opener), \
                patch('urllib.request.getproxies', return_value={}), \
                patch.dict(os.environ, {'FFA_GITHUB_TRANSFER_BASE': 'https://unapproved.invalid'}):
            self.assertEqual(acquire(lock, cache, official_release=True).read_bytes(), self.archive.read_bytes())
            opener.open.assert_called_once_with(lock['url'], timeout=15)
            self.assertTrue(acquire(lock, cache, True, official_release=True).samefile(cache / lock['filename']))
            opener.open.assert_called_once()

    def test_official_download_falls_back_to_direct_and_rejects_hash_error(self):
        import io
        import urllib.error
        from fat_fish_management.dependencies import acquire

        class Response(io.BytesIO):
            url = self.lock['url']
            headers = {}

        first = SimpleNamespace(open=unittest.mock.Mock(side_effect=TimeoutError()))
        direct = SimpleNamespace(open=unittest.mock.Mock(return_value=Response(b'x' * self.lock['size'])))
        cache = self.local / 'cache'
        with patch('urllib.request.build_opener', side_effect=[first, direct]), \
                patch('urllib.request.getproxies', return_value={'https': 'http://127.0.0.1:9'}):
            with self.assertRaisesRegex(RuntimeError, 'TimeoutError.*ValueError'):
                acquire(self.lock, cache, official_release=True)
        self.assertEqual(list(cache.iterdir()), [])
        first.open.assert_called_once_with(self.lock['url'], timeout=15)
        direct.open.assert_called_once_with(self.lock['url'], timeout=15)

    def test_official_redirect_rejects_external_host_or_plain_http(self):
        import urllib.request
        from fat_fish_management.dependencies import OfficialReleaseRedirect

        handler = OfficialReleaseRedirect()
        request = urllib.request.Request(self.lock['url'])
        for url in ('https://unapproved.invalid/file.zip',
                    'http://release-assets.githubusercontent.com/file.zip'):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, 'Untrusted'):
                handler.redirect_request(request, None, 302, '', {}, url)


    def test_verify_waits_for_positive_protocol_and_reports_timeout(self):
        from fat_fish_management import llbot_runtime as llbot
        ready = {'connected': True, 'reason': 'ready'}
        with patch.object(llbot.time, 'sleep') as sleep:
            probe = unittest.mock.Mock(side_effect=[{}, ready])
            self.assertEqual(llbot.wait_for_connection(probe, 2), ready)
            sleep.assert_called_once()
        evidence = {'connected': False, 'reason': 'reverse_websocket_not_connected'}
        with patch.object(llbot.time, 'monotonic', side_effect=[0, 2]):
            self.assertEqual(llbot.wait_for_connection(lambda: evidence, 1), evidence)

    def test_public_homepage_probe_uses_loopback_and_does_not_follow_redirect(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from threading import Thread
        from fat_fish_management import llbot_runtime as llbot

        class Handler(BaseHTTPRequestHandler):
            redirect = False

            def do_GET(self):
                if self.redirect:
                    self.send_response(302)
                    self.send_header('Location', 'https://unapproved.invalid/')
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'<title>LLBot</title>')

            def log_message(self, *args):
                pass

        with HTTPServer(('127.0.0.1', 0), Handler) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                self.assertEqual(llbot.webui_state(server.server_port), 'reachable')
                Handler.redirect = True
                self.assertEqual(llbot.webui_state(server.server_port), 'unexpected_http_service')
            finally:
                server.shutdown()
                worker.join()

    def test_port_probe_distinguishes_filtered_free_port_from_occupied(self):
        import socket
        from fat_fish_management import llbot_runtime as llbot

        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
            listener.listen()
            with patch('http.client.HTTPConnection.request', side_effect=TimeoutError()):
                self.assertEqual(llbot.webui_state(port), 'unverified')
        with patch('http.client.HTTPConnection.request', side_effect=TimeoutError()):
            self.assertEqual(llbot.webui_state(port), 'not_listening')

    def test_desktop_selects_alternate_only_for_a_windows_excluded_port(self):
        from fat_fish_management import desktop_controls, llbot_runtime as llbot

        details = {"installed": True, "path": str(self.destination)}
        (self.root / "installation.json").write_text(json.dumps({"components": {"llbot": details}}))
        existing = {"port": 3080, "pid": 912, "created": 10}
        with patch.object(llbot, "launcher_record", return_value=existing), \
                patch.object(llbot, "webui_state", side_effect=["bind_denied", "not_listening", "reachable"]), \
                patch.object(llbot, "tracked_launcher", return_value=False), \
                patch.object(llbot, "excluded_windows_port", return_value=True), \
                patch.object(llbot, "available_loopback_port", return_value=6099), \
                patch.object(llbot, "launch") as launch, patch.object(desktop_controls.time, "sleep"):
            self.assertEqual(desktop_controls.ensure_llbot(3080, self.root, self.root/'instance'), 6099)
        self.assertEqual(launch.call_args.args[:3], (self.root.resolve(), details, 6099))

        for excluded, running in [(False, False), (True, True)]:
            with self.subTest(excluded=excluded, running=running), \
                    patch.object(llbot, "launcher_record", return_value=existing), \
                    patch.object(llbot, "webui_state", return_value="bind_denied"), \
                    patch.object(llbot, "tracked_launcher", return_value=running), \
                    patch.object(llbot, "excluded_windows_port", return_value=excluded), \
                    patch.object(llbot, "launch") as launch:
                with self.assertRaisesRegex(desktop_controls.LLBotStartupError, "llbot_port_blocked"):
                    desktop_controls.ensure_llbot(3080, self.root, self.root/'instance')
                launch.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows exclusion probe')
    def test_windows_exclusion_probe_accepts_unlocalized_numeric_ranges(self):
        from fat_fish_management import llbot_runtime as llbot

        output = b'header\r\n3041 3140\r\n 50000 50059 *\r\nnotes'
        with patch.object(llbot.subprocess, 'run', return_value=SimpleNamespace(stdout=output, returncode=0)):
            self.assertTrue(llbot.excluded_windows_port(3080))
            self.assertTrue(llbot.excluded_windows_port(50059))
            self.assertFalse(llbot.excluded_windows_port(6099))

    @unittest.skipUnless(os.name == 'nt', 'Windows adapter')
    def test_windows_launch_keeps_secrets_off_argv_and_filters_node_options(self):
        settings = {'AUTH_TOKEN': 'secret', 'LLBOT_WEBUI_HOST': '127.0.0.1'}
        with patch.dict(os.environ, {'NODE_OPTIONS': '--require example', 'LLBOT_INSTANCE': 'other'}), \
                patch('shutil.which', return_value='node.exe'), \
                patch('fat_fish_management.llbot.direct_environment', return_value=settings), \
                patch('subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=b'24')), \
                patch('subprocess.Popen') as launch:
            windows.launch_llbot(self.destination, 'bin/llbot/llbot.js', 5999, instance=self.root)
            args, kwargs = launch.call_args
            self.assertEqual(args[0][-1], '--ntqq-mode=direct')
            self.assertNotIn('secret', str(args))
            self.assertEqual(kwargs['cwd'], self.destination / 'bin/llbot')
            self.assertEqual(kwargs['creationflags'], subprocess.CREATE_NO_WINDOW)
            self.assertEqual(kwargs['env']['LLBOT_WEBUI_HOST'], '127.0.0.1')
            for name in ('LLBOT_INSTANCE', 'NODE_OPTIONS'):
                self.assertNotIn(name, kwargs['env'])
        self.assertIsInstance(windows.running_process_creation(os.getpid()), int)

    def test_registered_runtime_stops_and_reuses_without_starting_twice(self):
        from fat_fish_management import llbot_runtime
        record = {"instance": "instance", "components": {"llbot": {"installed": True}}}
        c.atomic(self.root / "llbot-release.json", {})
        c.atomic(self.root / "instance/data/cmd_config.json",
                 {"platform": [{"enable": True, "id": "feiyu-onebot"}]})
        with patch.object(llbot_runtime, 'tracked_launcher', return_value=True), \
                patch.object(llbot_runtime, 'launch') as launch, \
                patch.object(llbot_runtime, 'stop', return_value={"stopped": True}) as stop:
            self.assertTrue(c.official_operation(self.root, record, "start")["already_in_requested_state"])
            launch.assert_not_called()
            self.assertTrue(c.official_operation(self.root, record, "stop")["stopped"])
            stop.assert_called_once_with(self.root)

    def test_stop_refuses_recycled_pid(self):
        with patch.object(windows, 'running_process_creation', return_value=101), \
                patch('subprocess.run') as run:
            self.assertFalse(windows.stop_llbot({'pid': 12, 'created': 100}))
            run.assert_not_called()


class RuntimeHealthHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_disk_write_keeps_core_loop_responsive_and_joins_on_stop(self):
        import asyncio
        import importlib.util
        import threading
        from unittest.mock import Mock

        path = Path(__file__).resolve().parents[1] / 'src/fat_fish/integrations/core/health.py'
        spec = importlib.util.spec_from_file_location('health_heartbeat_fixture', path)
        health = importlib.util.module_from_spec(spec)
        api = SimpleNamespace(logger=Mock())
        star = SimpleNamespace(Star=type('Star', (), {'__init__': lambda self, context: None}))
        with patch.dict(sys.modules, {'astrbot.api': api, 'astrbot.api.star': star}):
            spec.loader.exec_module(health)

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'FFA_RUNTIME_ROOT': folder}):
            root = Path(folder)
            (root / 'private').mkdir()
            (root / 'instance.json').write_text('{"deployment_id":"test"}')
            plugin = health.FatFishHealth(SimpleNamespace(get_registered_star=lambda _: None))
            started = asyncio.Event()
            release = threading.Event()
            loop = asyncio.get_running_loop()
            original_write = plugin.write_status

            def stalled_write(record):
                loop.call_soon_threadsafe(started.set)
                if release.wait(2):
                    original_write(record)
                else:
                    raise OSError('simulated slow disk timed out')

            with patch.object(health, 'probe', new=AsyncMock(return_value={})), \
                    patch.object(plugin, 'write_status', side_effect=stalled_write):
                await plugin.initialize()
                stopping = None
                try:
                    await asyncio.wait_for(started.wait(), 1)
                    stopping = asyncio.create_task(plugin.terminate())
                    await asyncio.sleep(0)
                    self.assertFalse(stopping.done())
                finally:
                    release.set()
                    if stopping is None:
                        await plugin.terminate()
                    else:
                        await stopping
            self.assertFalse(plugin.path.exists())


if __name__ == '__main__':
    unittest.main()
