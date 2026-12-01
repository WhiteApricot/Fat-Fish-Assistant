"""Host the cognitive repository and its leased worker in the platform gateway."""

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import re
import sqlite3

from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId, key
from fat_fish.integrations.model_dispatch import payload_client
from fat_fish.memory.capture import CaptureQueue
from fat_fish.memory.cognitive_gateway import PLAN_TIMEOUT, CognitiveMemoryGateway
from fat_fish.memory.embedding import EmbeddingService
from fat_fish.memory.erasure import LedgerError
from fat_fish.memory.experience import sensitive_information
from fat_fish.memory.policy import ScopeKind, ScopeRef
from fat_fish.memory.records import EventRecord, SourceRecord
from fat_fish.memory.reply_guard import Delivery
from fat_fish.memory.search_text import tokens
from fat_fish.memory.retrieval import CognitiveRetrieval, index_pending
from fat_fish.memory.recovery import (
    acquire_file_lease, controls_directory, initialize_controls, open_controlled_repository,
)


logger = logging.getLogger(__name__)
NOTE_KEY = re.compile(r"[^\s/]{1,64}")
REFERENCE = re.compile(r"回忆|记得|还记|以前|上次|之前|刚才|当时|先前|后来|前一次|"
                       r"\b(?:remember|recall|previously|earlier|last time|did (?:I|you) say|did you recommend)\b", re.I)
@dataclass(frozen=True)
class CompletedTurn:
    events: tuple
    principal: str
    generation: int
    allowed: object
    deliveries: tuple


class CognitiveRuntime:
    def __init__(self, platform, *, controls=None):
        self.platform = platform
        private = platform.path.parent
        self.database = private / "ffa-cognitive-memory.sqlite3"
        self._controls_override = controls
        self.controls = None
        self.gateway = None
        self._lease = None
        self._lifecycle = asyncio.Lock()
        self.embedding = None
        self._embedding_task = None
        self._stop_embedding = asyncio.Event()

    def _open(self):
        controls = controls_directory(self.database, self._controls_override)
        with ExitStack() as locks:
            locks.enter_context(acquire_file_lease(self.database.resolve().with_suffix(".writer.lock")))
            locks.enter_context(acquire_file_lease(controls.with_name(controls.name + ".lock")))
            if not controls.exists():
                if self.database.exists():
                    raise LedgerError("An existing cognitive database requires its original controls")
                initialize_controls(controls)
            repository, _ = open_controlled_repository(self.database, controls)
            self.controls = controls
            return CognitiveMemoryGateway("feiyu-v1", CaptureQueue(repository)), locks.pop_all()

    async def start(self):
        async with self._lifecycle:
            if self.gateway is None:
                opening = asyncio.create_task(asyncio.to_thread(self._open))
                try:
                    self.gateway, self._lease = await asyncio.shield(opening)
                except asyncio.CancelledError:
                    _, lease = await opening
                    lease.close()
                    raise
                self.gateway.start_extraction_worker(self.provider_for, self.authorize_job)
                try:
                    self.embedding = await asyncio.to_thread(EmbeddingService(self.database.parent).provider, {})
                except (ValueError, OSError, KeyError, TypeError) as exc:
                    logger.warning("FFA local cognitive embedding unavailable (%s)", type(exc).__name__)
                if self.embedding is not None:
                    self._stop_embedding.clear()
                    self._embedding_task = asyncio.create_task(self._index_embeddings())

    async def stop(self):
        async with self._lifecycle:
            if self.gateway is not None:
                self._stop_embedding.set()
                try:
                    try:
                        await self.gateway.stop_extraction_worker()
                    finally:
                        if self._embedding_task is not None:
                            await self._embedding_task
                finally:
                    self._embedding_task = None
                    self.gateway = None
                    self.embedding = None
                    self._lease.close()
                    self._lease = None

    async def _index_embeddings(self):
        gateway, provider = self.gateway, self.embedding
        while not self._stop_embedding.is_set():
            interval = 2
            try:
                await index_pending(gateway.queue.repository, provider, gateway.queue.clock, limit=2)
            except (LedgerError, OSError, ValueError, sqlite3.Error) as exc:
                logger.warning("FFA cognitive embedding batch deferred (%s)", type(exc).__name__)
                interval = 8
            try:
                await asyncio.wait_for(self._stop_embedding.wait(), interval)
            except TimeoutError:
                pass

    @staticmethod
    def _job_address(job):
        data = json.loads(job["payload_json"])
        platform, instance, bot, kind, peer, thread = json.loads(data["conversation"])
        provider = ProviderId(platform, instance)
        account_platform, account_instance, user = json.loads(data["sender"])
        if (platform, instance) != (account_platform, account_instance):
            raise ValueError("Captured route and sender use different providers")
        return Conversation(provider, bot, ChatKind(kind), peer, thread), Account(provider, user)

    def authorize_job(self, job):
        try:
            room, actor = self._job_address(job)
            runtime = self.platform.communication()
            slot = runtime.connections.get(room.provider)
            if slot is None or not slot.enabled or slot.provider.bot != room.bot:
                return False
            current = runtime.permissions.conversation(actor, room)
            return current is not None and current.principal_id == job["author_principal"]
        except (ValueError, TypeError, KeyError, sqlite3.Error):
            return False

    async def provider_for(self, job):
        room, _ = self._job_address(job)
        kind = "FriendMessage" if room.kind is ChatKind.PRIVATE else "GroupMessage"
        getter = getattr(self.platform.context, "get_using_provider_async", None)
        if getter is None:
            raise ConnectionError("No extraction provider is available")
        async with asyncio.timeout(5):
            provider = await getter(f"{room.provider.instance}:{kind}:{room.thread}")
        if provider is None or payload_client(provider) is None:
            raise ConnectionError("The extraction provider has no guarded HTTP request body")
        return provider

    @staticmethod
    def help(private, moderator):
        text = "/memory status 查看当前范围状态\n/memory search 关键词 查询当前范围记忆"
        if private:
            text += ("\n/memory remember 键 内容 保存资料"
                     "\n/memory update 键 修订 内容 修改资料"
                     "\n/memory delete 键 修订 删除资料")
        if private or moderator:
            text += ("\n/memory on|off 控制当前范围记忆"
                     "\n/memory reset 申请清除当前范围记忆")
        return text

    async def command(self, runtime, message, admission, words, *, submit=None):
        gateway = self.gateway
        if gateway is None:
            return "当前记忆服务不可用。"
        principal = admission.principal_id
        repository = gateway.queue.repository
        scope = gateway._scope(message.conversation, principal)
        private = message.conversation.kind is ChatKind.PRIVATE

        def allowed():
            current = runtime.authorize(message)
            return current is not None and current.principal_id == principal

        def manages_scope():
            current = runtime.authorize(message)
            return current is not None and current.principal_id == principal and (private or current.room_moderator)

        action = words[1] if len(words) > 1 else "help"
        args = words[2:]
        if action == "help" and not args:
            return self.help(private, admission.room_moderator)
        if action == "status" and not args:
            active = await asyncio.to_thread(repository.scope_active, scope)
            return "当前范围已启用记忆。" if active else "当前范围已停用记忆。"
        if action in {"on", "off"} and not args:
            await asyncio.to_thread(repository.set_scope_memory, scope, action == "on", authorize=manages_scope)
            return "已启用当前范围记忆。" if action == "on" else "已停用当前范围记忆。"
        if action == "search" and args:
            if submit is None:
                return "请在支持受保护记忆回复的会话直接使用 /memory search。"
            query = " ".join(args)
            if sensitive_information(query):
                return "搜索内容包含敏感资料。"
            audience = gateway.audience(message, principal, 0)
            return await self._guarded_search(gateway, audience, scope, query, allowed, submit)
        if private and action in {"remember", "update", "delete"} and args:
            return await asyncio.to_thread(self._edit_note, gateway, message, principal, scope, action, args, allowed)
        return self.help(private, admission.room_moderator)

    async def _guarded_search(self, gateway, audience, scope, query, allowed, submit):
        repository = gateway.queue.repository
        clock = gateway.queue.clock
        terms = tuple(sorted(tokens(query[:300]), key=lambda term: (-len(term), term))[:12])
        for _ in range(2):
            generation = await asyncio.to_thread(repository.capture_generation, scope)
            if generation is None:
                return "当前范围已停用记忆。"
            rows = await asyncio.to_thread(repository.lexical_candidates, audience, clock(), terms, 12)
            if not await asyncio.to_thread(allowed):
                raise PermissionError("Memory search authorization changed")
            if not rows:
                return "当前范围没有匹配的记忆。"
            identities = tuple((row["id"], row["rev"]) for row in rows)
            expected = {(row["id"], row["rev"], row["content_hash"], row["generation"]) for row in rows}

            def current():
                try:
                    if repository.capture_generation(scope) != generation:
                        return False
                    refreshed = repository.authorized_documents(audience, clock(), item_refs=identities)
                    return expected == {(row["id"], row["rev"], row["content_hash"], row["generation"])
                                        for row in refreshed}
                except (LedgerError, OSError, sqlite3.Error):
                    return False

            text = "【系统】" + "\n".join(self._render_row(row) for row in rows)
            verdict = await submit(text, lambda enqueue: repository.fence.submit(allowed, current, enqueue))
            if verdict is not Delivery.STALE:
                return None
        return "搜索结果在发送前发生变化，请重试。"

    @staticmethod
    def _render_row(row):
        value = json.loads(row["value_json"])
        if row["variant_key"] == "note":
            return f"{value['label']} v{row['rev']} — {row['body']}"
        return row["body"]

    @staticmethod
    def _edit_note(gateway, message, principal, scope, action, args, allowed):
        label = args[0]
        if not NOTE_KEY.fullmatch(label) or sensitive_information(label):
            raise ValueError("Invalid memory key")
        slot = "note:" + label.casefold()
        repository = gateway.queue.repository
        now = gateway.queue.clock()
        if action == "delete":
            if len(args) != 2:
                raise ValueError("Memory deletion needs an expected revision")
            revision = int(args[1].removeprefix("v"))
            def validate():
                return allowed() and repository.note_revision(scope, principal, slot) == revision
            repository.erase("item", scope, slot, 0, now, authorize=validate)
            return "已删除该条记忆。"
        offset = 1 if action == "remember" else 2
        if len(args) <= offset:
            raise ValueError("Memory content is required")
        revision = None if action == "remember" else int(args[1].removeprefix("v"))
        body = " ".join(args[offset:])
        if len(body) > 500 or sensitive_information(body):
            raise ValueError("Invalid memory content")
        address = message.conversation.provider
        source = SourceRecord(scope, message.event_id, "manual_note", key(address.platform, address.instance),
                              "direct_self", message.event_id, int(message.timestamp * 1000), author=principal)
        event = EventRecord(source, message.event_id, "memory_note", "observed", "user",
                            int(message.timestamp * 1000), actor_ref=principal)
        _, version = repository.write_note(event, slot, label, body, revision, now, authorize=allowed)
        return f"已保存 {label} v{version}。"

    async def reset(self, scope, allowed):
        gateway = self.gateway
        if gateway is None:
            raise LedgerError("Cognitive memory is unavailable")
        await asyncio.to_thread(gateway.queue.repository.erase, "scope", scope, scope.key,
                                None, gateway.queue.clock(), authorize=allowed)

    async def recall(self, event, message, admission, allowed, history_revision, submit):
        gateway = self.gateway
        if gateway is None or not message.text or sensitive_information(message.text):
            return None
        repository = gateway.queue.repository
        directory = self.platform.communication().identities
        scope = gateway._scope(message.conversation, admission.principal_id)
        explicit_recall = bool(REFERENCE.search(message.text))
        planned = None

        def retain_plan(plan):
            nonlocal planned
            planned = plan
        try:
            generation = await asyncio.to_thread(repository.capture_generation, scope)
        except (LedgerError, OSError, sqlite3.Error):
            return None
        if generation is None:
            return None

        def access():
            if not allowed():
                return None
            try:
                if repository.capture_generation(scope) != generation:
                    return None
                return admission.principal_id, directory.authorization_revision() or 0
            except (LedgerError, OSError, sqlite3.Error):
                return None

        async def snapshot(provider):
            identity = await asyncio.to_thread(access)
            if identity is None:
                raise PermissionError("Recall admission changed")
            embedding = self.embedding
            return await gateway.semantic_snapshot(message, *identity, history_revision(), provider,
                                                   embedding=embedding,
                                                   space=embedding.space("cognitive") if embedding else None,
                                                   verify=lambda: access() == identity, draft_answer=True,
                                                   plan_timeout=PLAN_TIMEOUT if explicit_recall else .75,
                                                   plan=planned, on_plan=retain_plan, explicit=explicit_recall)

        try:
            identity = await asyncio.to_thread(access)
            if identity is None:
                return Delivery.REVOKED
            audience = gateway.audience(message, *identity)
            if not explicit_recall:
                likely = await CognitiveRetrieval(repository).recall(audience, message.text, gateway.queue.clock())
                if not likely.hits:
                    return None
            getter = getattr(self.platform.context, "get_using_provider_async", None)
            if getter is None:
                return None
            async with asyncio.timeout(2):
                provider = await getter(event.unified_msg_origin)
            if provider is None or payload_client(provider) is None:
                return None
            initial = await snapshot(provider)
        except (LedgerError, OSError, TimeoutError, ValueError, sqlite3.Error):
            return None

        if initial[0].decision == "fast" or (initial[0].decision == "planning_unavailable" and not explicit_recall):
            return None
        guard = gateway.protected_reply(message, admission.principal_id, access, history_revision)
        async def build(_, *, allow_tools):
            return initial if allow_tools else await snapshot(provider)

        async def generate(decision):
            if not decision.support:
                explanations = {
                    "clarify": "你指的是哪一次？可以补充时间或相关细节。",
                    "unavailable": "记忆查询这次没有及时完成，请再试一次。",
                    "planning_unavailable": "记忆查询这次没有及时完成，请再试一次。",
                }
                yield explanations.get(decision.decision, "我没找到能确认这件事的记忆。")
                return
            from fat_fish.integrations.deepseek_tool_output import clean_reply

            yield clean_reply(decision.draft or "")

        return await guard.run(message, build, generate, submit,
                               initial_deadline=asyncio.get_running_loop().time() + 6)

    async def admit_capture(self, message, principal):
        gateway = self.gateway
        if gateway is None:
            return None
        scope = gateway._scope(message.conversation, principal)
        return await asyncio.to_thread(gateway.queue.repository.capture_generation, scope)

    async def complete(self, turn):
        gateway = self.gateway
        if gateway is None:
            raise LedgerError("Cognitive memory is unavailable")
        return await gateway.capture_completed_turn(turn.events, turn.principal, turn.allowed,
                                                    deliveries=turn.deliveries, scope_generation=turn.generation)

    def commit_native_terminal(self, turn):
        gateway = self.gateway
        if gateway is None:
            raise LedgerError("Cognitive memory is unavailable")
        gateway.commit_completed_turn(turn.events, turn.principal, turn.allowed,
                                      deliveries=turn.deliveries, scope_generation=turn.generation, blocking=False)
        gateway.notify_committed_turn()

    def erase_private_principal(self, principal):
        gateway = self.gateway
        if gateway is None:
            raise LedgerError("Cognitive memory is unavailable")
        scope = ScopeRef(gateway.agent, ScopeKind.PRIVATE, principal)
        gateway.queue.repository.erase("scope", scope, principal, None, gateway.queue.clock())

    async def record_provider_delivery(self, runtime, actor, room, operation_id, proactive):
        gateway = self.gateway
        if gateway is None:
            return

        def admission():
            slot = runtime.connections.get(room.provider)
            if slot is None or not slot.enabled or slot.provider.bot != room.bot:
                return None
            return runtime.permissions.conversation(actor, room)

        initial = await asyncio.to_thread(admission)
        if initial is None:
            return
        scope = gateway._scope(room, initial.principal_id)
        if not await asyncio.to_thread(gateway.queue.repository.scope_active, scope):
            return

        def verify():
            current = admission()
            return current is not None and current.principal_id == initial.principal_id

        now = gateway.queue.clock()
        receipt = sha256(key(room.storage_key, operation_id).encode()).hexdigest()
        source = SourceRecord(scope, receipt, "platform_delivery", key(room.provider.platform, room.provider.instance),
                              "verified_connector", receipt, now)
        event = EventRecord(source, receipt, "delivery", "submitted", "bot", now,
                            payload={"proactive": proactive})
        await gateway.queue.persist(event, verify)

    async def reconcile_ingress(self, runtime, message):
        gateway = self.gateway
        if gateway is None:
            return
        def reconcile():
            if runtime.seen.delivery("ingress", message.event_id) != "processing":
                return
            current = runtime.authorize(message)
            if current is None:
                return
            room = message.conversation
            scope = gateway._scope(room, current.principal_id)
            if gateway.queue.repository.has_completed_handoff(
                scope, current.principal_id, message.event_id, key(room.provider.platform, room.provider.instance)
            ):
                runtime.finish_receive(message, "completed")
        await asyncio.to_thread(reconcile)

    async def retraction_source(self, notice):
        gateway = self.gateway
        if gateway is None:
            return False
        principal = await asyncio.to_thread(
            self.platform.communication().identities.principal_id, notice.actor)
        if not principal:
            return False
        scope = gateway._scope(notice.conversation, principal)
        return await asyncio.to_thread(gateway.queue.repository.owns_inbound, scope, notice.event_id,
                                       principal, notice.conversation.storage_key, notice.actor.storage_key)

    async def retract(self, notice, principal, allowed):
        gateway = self.gateway
        if gateway is None:
            raise LedgerError("Cognitive memory is unavailable")
        scope = gateway._scope(notice.conversation, principal)
        # A validated platform notice may precede the completed-turn handoff.
        # Always tombstone the event so the later commit cannot resurrect it.
        await asyncio.to_thread(gateway.queue.repository.erase, "source", scope, notice.event_id,
                                0, gateway.queue.clock(), authorize=allowed)
        return True
