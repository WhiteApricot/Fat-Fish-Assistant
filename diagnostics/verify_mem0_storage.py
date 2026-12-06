"""Exercise the real Mem0/Qdrant/BGE stack with local fault injection."""

import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory

from fat_fish.memory.mem0_adapter import Mem0Adapter
from fat_fish.memory.runtime import AUTO_RECALL_MIN_COSINE


def verify(directory):
    scope = "test-scope"
    message = [{"role": "user", "content": "我喜欢无糖乌龙茶。"}]
    adapter = Mem0Adapter(directory, api_key="offline-probe")
    started, release = threading.Event(), threading.Event()
    try:
        try:
            second = Mem0Adapter(directory, api_key="offline-probe")
        except RuntimeError as error:
            assert "already accessed" in str(error)
        else:
            second.close()
            raise AssertionError("A second Qdrant Local owner opened the same directory")

        def generate(**kwargs):
            started.set()
            if not release.wait(10):
                raise TimeoutError("probe model timeout")
            return json.dumps({"memory": [{"text": "用户喜欢无糖乌龙茶。"}]})

        adapter.sdk.llm.generate_response = generate
        checkpoint = adapter.checkpoint(scope)
        with ThreadPoolExecutor(max_workers=2) as pool:
            writing = pool.submit(adapter.add, message, scope, "one")
            try:
                assert started.wait(10)
                assert pool.submit(adapter.search, "乌龙茶", scope).result(2) == []
                assert not writing.done()
            finally:
                release.set()
            written = writing.result(10)
        assert len(written) == 1
        assert len(adapter.checkpoint(scope)) == 1
        assert adapter.search("乌龙茶", scope)
        assert not adapter.search("乌龙茶", "another-scope")
        before_duplicate = adapter.checkpoint(scope)
        assert adapter.add(message, scope, "duplicate") == []
        adapter.rollback(scope, "duplicate", before_duplicate)
        adapter.rollback(scope, "one", checkpoint)
        assert adapter.scan(scope, "one") == []
        assert adapter.checkpoint(scope) == checkpoint
        written = adapter.add(message, scope, "persist")
        assert len(written) == 1
        memory_id = written[0]["id"]
        adapter.update(memory_id, scope, "用户现在喜欢无糖绿茶。")

        bad_scope = "partial"
        upsert = adapter.client.upsert

        def partial_insert(collection_name, points):
            if any("苏打水" in point.payload["data"] for point in points):
                raise OSError("injected vector rejection")
            return upsert(collection_name=collection_name, points=points)

        adapter.client.upsert = partial_insert
        adapter.sdk.llm.generate_response = lambda **kwargs: json.dumps({"memory": [
            {"text": "用户喜欢无糖乌龙茶。"}, {"text": "用户喝苏打水。"},
        ]})
        try:
            adapter.add(message, bad_scope, "partial")
        except Exception:
            assert len(adapter.scan(bad_scope, "partial")) == 1
        else:
            raise AssertionError("Partial operation reported success")
        adapter.rollback(bad_scope, "partial", [])
        assert not adapter.scan(bad_scope) and not adapter.checkpoint(bad_scope)

        adapter.client.upsert = upsert
        db = adapter.sdk.db
        batch_add_history, add_history = db.batch_add_history, db.add_history

        def unavailable(*args, **kwargs):
            raise OSError("injected history write failure")

        db.batch_add_history = db.add_history = unavailable
        adapter.sdk.llm.generate_response = generate
        try:
            adapter.add(message, "history-failure", "history-failure")
        except RuntimeError as error:
            assert "without its ADD history" in str(error)
        else:
            raise AssertionError("Missing SDK history reported as success")
        finally:
            db.batch_add_history, db.add_history = batch_add_history, add_history
        adapter.rollback("history-failure", "history-failure", [])
        assert not adapter.scan("history-failure")
        assert not adapter.checkpoint("history-failure")
    finally:
        adapter.close()

    reopened = Mem0Adapter(directory, api_key="offline-probe")
    try:
        assert "绿茶" in reopened.scan(scope, "persist")[0]["memory"]
        assert reopened.delete(memory_id, scope)
        reopened.clear_context(scope)
        assert not reopened.scan(scope)
        assert not reopened.checkpoint(scope)
    finally:
        reopened.close()

    child = subprocess.run([sys.executable, __file__, "crash", directory], check=False)
    assert child.returncode == 42
    recovered = Mem0Adapter(directory, api_key="offline-probe")
    try:
        assert recovered.scan("crash-scope", "crash-operation")
        assert recovered.checkpoint("crash-scope")
        recovered.rollback("crash-scope", "crash-operation", [])
        assert not recovered.scan("crash-scope")
        assert not recovered.checkpoint("crash-scope")
    finally:
        recovered.close()


def verify_card_contract(directory):
    scope = "card-contract"
    summary = [{"role": "user", "content": "Query and passage encoding use different inputs."}]
    adapter = Mem0Adapter(directory, api_key="offline-probe")
    try:
        for card_id, expires in (("first", "2099-01-01"), ("second", "2000-01-01")):
            adapter.add(summary, scope, card_id, infer=False, expiration_date=expires,
                        metadata={"card_id": card_id, "card_version": 1})
        ids = {card_id: adapter.scan(scope, card_id)[0]["id"] for card_id in ("first", "second")}
        assert len(set(ids.values())) == 2
    finally:
        adapter.close()
    adapter = Mem0Adapter(directory, api_key="offline-probe")
    try:
        for card_id, memory_id in ids.items():
            point, = adapter.scan(scope, card_id)
            assert point["id"] == memory_id and point["metadata"]["card_id"] == card_id
        hits = adapter.search("Query and passage encoding", scope)
        assert ids["first"] in {item["id"] for item in hits}
        assert ids["second"] not in {item["id"] for item in hits}
        assert adapter.delete(ids["second"], scope)
        assert not adapter.scan(scope, "second")
    finally:
        adapter.close()


def verify_recall_relevance(directory):
    scope = "relevance-contract"
    memories = (
        "用户不喜欢被催睡觉，请不要催促其去睡觉。",
        "User dislikes being prompted to go to sleep and asked the assistant to stop urging them to sleep.",
        "用户偏好喝无糖乌龙茶。",
        "用户周六复习线性代数。",
    )
    queries = {
        "舞萌最难的谱面是什么": set(),
        "舞萌有哪些14.9": set(),
        "那都有哪些14.9": set(),
        "如何导出照片": set(),
        "最近总是睡得太晚": {0, 1},
        "请以后不要催我睡觉": {0, 1},
        "睡眠提醒怎么调整": {0, 1},
        "我平常喝什么茶": {2},
        "这周怎么复习": {3},
        "What is my usual bedtime?": {1},
    }
    adapter = Mem0Adapter(directory, api_key="offline-probe")
    try:
        for index, text in enumerate(memories):
            adapter.add([{"role": "user", "content": text}], scope, str(index),
                        infer=False, metadata={"fixture": index})
        for index, (query, expected) in enumerate(queries.items()):
            scores = {item["metadata"]["fixture"]: item["score_details"]["semantic_score"]
                      for item in adapter.search(query, scope, limit=len(memories))}
            print(json.dumps({"fixture": index, "cosine": scores}))
            assert {key for key, score in scores.items() if score >= AUTO_RECALL_MIN_COSINE} == expected, index
    finally:
        adapter.close()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "crash":
        crashed = Mem0Adapter(sys.argv[2], api_key="offline-probe")
        crashed.sdk.llm.generate_response = lambda **kwargs: json.dumps({
            "memory": [{"text": "用户喜欢无糖乌龙茶。"}],
        })
        crashed.add([{"role": "user", "content": "我喜欢无糖乌龙茶。"}],
                    "crash-scope", "crash-operation")
        os._exit(42)
    with TemporaryDirectory() as directory:
        verify(directory)
        verify_card_contract(directory)
        verify_recall_relevance(directory)
    print("PASS: persistent SDK storage, rollback, scope isolation and recall during model wait")
