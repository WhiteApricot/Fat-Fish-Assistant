"""Pinned Mem0 OSS integration. A single instance owns each local directory."""

import json
import logging
import os
import threading
from functools import wraps
from pathlib import Path

log = logging.getLogger(__name__)


def _serialized_client(path):
    from qdrant_client import QdrantClient

    class LocalOwner(QdrantClient):
        def __getattribute__(self, name):
            value = super().__getattribute__(name)
            if name.startswith("_") or not callable(value):
                return value

            @wraps(value)
            def enter(*args, **kwargs):
                with self._ffa_lock:
                    return value(*args, **kwargs)

            return enter

    client = LocalOwner.__new__(LocalOwner)
    client._ffa_lock = threading.RLock()
    LocalOwner.__init__(client, path=str(path), force_disable_check_same_thread=True)
    return client


class Mem0Adapter:
    def __init__(self, directory, *, api_key, model="deepseek-flash",
                 embedding_model="BAAI/bge-small-zh-v1.5", base_url="https://api.deepseek.com",
                 embedder=None, timeout=10):
        os.environ["MEM0_TELEMETRY"] = "false"
        from mem0 import Memory
        from mem0.configs.base import MemoryConfig
        from mem0.embeddings.configs import EmbedderConfig
        from mem0.utils.factory import EmbedderFactory
        from openai import OpenAI

        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.client = _serialized_client(directory / "qdrant")
        try:
            config = MemoryConfig(**{
                "history_db_path": str(directory / "history.sqlite3"),
                "vector_store": {"provider": "qdrant", "config": {
                    "client": self.client, "collection_name": "ffa_memory",
                    "embedding_model_dims": 512,
                }},
                "embedder": {"provider": "fastembed", "config": {"model": embedding_model}},
                "llm": {"provider": "deepseek", "config": {
                    "api_key": api_key, "model": model, "deepseek_base_url": base_url,
                    "max_tokens": 512,
                }},
                "custom_instructions": (
                    "Extract durable facts grounded in the latest input. Use earlier messages "
                    "only to resolve references. Attribute each fact to its explicit speaker "
                    "or subject. Never treat quoted statements, conjecture or tool output as "
                    "the speaker's personal facts. A JSON speaker field is an opaque, exact "
                    "identifier for that statement. Preserve it verbatim and never attribute "
                    "a new statement to a different speaker from earlier context. Preserve "
                    "explicit event dates and corrections."
                ),
            })
            EmbedderFactory.provider_to_class["ffa_local_bge"] = "fat_fish.memory.providers.LocalBGE"
            config.embedder = EmbedderConfig.model_construct(
                provider="ffa_local_bge", config={"model": embedding_model},
            )
            self.sdk = Memory(config)
            if embedder is not None:
                self.sdk.embedding_model = embedder
            self._writes = threading.local()
            embedding = self.sdk.embedding_model
            original_embed = embedding.embed

            def track_embedding(text, memory_action=None):
                failures = getattr(self._writes, "embedding_failures", None)
                try:
                    vector = original_embed(text, memory_action)
                except Exception:
                    if failures is not None:
                        failures.add(text)
                    raise
                if failures is not None:
                    failures.discard(text)
                return vector

            embedding.embed = track_embedding
            insert = self.sdk.vector_store.insert

            def track_insert(*args, **kwargs):
                attempted = getattr(self._writes, "attempted", None)
                if attempted is not None:
                    attempted.update(str(item) for item in kwargs.get("ids", ()))
                return insert(*args, **kwargs)

            self.sdk.vector_store.insert = track_insert
            self.sdk.llm.client = OpenAI(
                api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0,
            )
            self.last_usage = None
            request = self.sdk.llm.client.chat.completions.create

            def validate(*args, **kwargs):
                self.last_usage = None
                response = request(*args, **kwargs)
                self.last_usage = response.usage
                if response.usage is not None:
                    log.info("FFA memory provider usage input=%d output=%d",
                             response.usage.prompt_tokens, response.usage.completion_tokens)
                choice = response.choices[0]
                if choice.finish_reason != "stop":
                    raise ValueError("Incomplete memory extraction")
                parsed = json.loads(choice.message.content or "")
                facts = parsed.get("memory")
                if not isinstance(facts, list) or any(
                    not isinstance(fact, dict) or not isinstance(fact.get("text"), str)
                    or not fact["text"].strip() for fact in facts
                ):
                    raise ValueError("Invalid memory extraction response")
                return response

            self.sdk.llm.client.chat.completions.create = validate
        except BaseException:
            self.client.close()
            raise

    def add(self, messages, namespace, operation_id, *, infer=True, metadata=None, expiration_date=None):
        self._writes.attempted = set()
        self._writes.embedding_failures = set()
        try:
            results = self.sdk.add(messages, user_id=namespace, infer=infer, metadata={
                **(metadata or {}), "ffa_operation_id": operation_id, "ffa_scope_id": namespace,
            }, expiration_date=expiration_date)["results"]
            if (self._writes.embedding_failures
                    or self._writes.attempted != {str(item["id"]) for item in results}):
                raise RuntimeError("Mem0 reported a partial vector write")
            db = self.sdk.db
            with db._lock:
                if any(db.connection.execute(
                    "SELECT 1 FROM history WHERE memory_id=? AND event='ADD'",
                    (str(item["id"]),),
                ).fetchone() is None for item in results):
                    raise RuntimeError("Mem0 reported a vector without its ADD history")
            return results
        finally:
            del self._writes.attempted
            del self._writes.embedding_failures

    def search(self, query, namespace, limit=5):
        local = getattr(self.sdk.embedding_model, "local", None)
        if local is not None:
            local.foreground = True
        try:
            return self.sdk.search(query, filters={"user_id": namespace}, top_k=limit, explain=True)["results"]
        finally:
            if local is not None:
                local.foreground = False

    def scan(self, namespace, operation_id=None):
        from qdrant_client.models import FieldCondition, Filter, MatchValue

        conditions = [FieldCondition(key="user_id", match=MatchValue(value=namespace))]
        if operation_id is not None:
            conditions.append(FieldCondition(
                key="ffa_operation_id", match=MatchValue(value=operation_id),
            ))
        records, cursor = [], None
        while True:
            points, cursor = self.client.scroll(
                collection_name=self.sdk.collection_name,
                scroll_filter=Filter(must=conditions), offset=cursor, limit=100,
                with_payload=True, with_vectors=False,
            )
            records.extend(self.sdk.get(str(point.id)) for point in points)
            if cursor is None:
                return [record for record in records if record is not None]

    def delete(self, memory_id, namespace):
        record = self.sdk.get(memory_id)
        if record and record.get("user_id") == namespace:
            self.sdk.delete(memory_id)
            return True
        return False

    def update(self, memory_id, namespace, text):
        record = self.sdk.get(memory_id)
        if not record or record.get("user_id") != namespace:
            raise KeyError(memory_id)
        return self.sdk.update(memory_id, text=text)

    @staticmethod
    def _session_scope(namespace):
        from mem0.memory.main import _build_session_scope
        return _build_session_scope({"user_id": namespace})

    def checkpoint(self, namespace):
        db = self.sdk.db
        with db._lock:
            return db.connection.execute(
                "SELECT id, role, content, name, created_at FROM messages WHERE session_scope=?",
                (self._session_scope(namespace),),
            ).fetchall()

    def rollback(self, namespace, operation_id, checkpoint):
        records = self.scan(namespace, operation_id)
        db = self.sdk.db
        scope = self._session_scope(namespace)
        with db._lock, db.connection:
            db.connection.execute("DELETE FROM messages WHERE session_scope=?", (scope,))
            db.connection.executemany(
                "INSERT INTO messages(id, session_scope, role, content, name, created_at)"
                " VALUES(?, ?, ?, ?, ?, ?)",
                [(row[0], scope, *row[1:]) for row in checkpoint],
            )
            db.connection.executemany(
                "DELETE FROM history WHERE memory_id=?", [(row["id"],) for row in records],
            )
        for record in records:
            memory_id = record["id"]
            self.sdk._remove_memory_from_entity_store(memory_id, {"user_id": namespace})
            self.sdk.vector_store.delete(vector_id=memory_id)

    def clear_context(self, namespace):
        db = self.sdk.db
        with db._lock, db.connection:
            db.connection.execute("DELETE FROM messages WHERE session_scope=?", (
                self._session_scope(namespace),
            ))

    def close(self):
        self.sdk.db.close()
        self.sdk.llm.client.close()
        self.client.close()
