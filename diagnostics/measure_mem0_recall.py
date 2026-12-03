"""Measure the real storage/embedding path at 5 and 10 simultaneous users."""

import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory

from fat_fish.memory.mem0_adapter import Mem0Adapter


def measure(adapter, users):
    start = threading.Barrier(users + 1)

    def recall(index):
        start.wait(timeout=10)
        began = time.monotonic()
        result = adapter.search("平常喜欢喝哪个品种的茶？", f"user-{index}")
        return (time.monotonic() - began) * 1000, bool(result)

    with ThreadPoolExecutor(max_workers=users) as pool:
        queries = [pool.submit(recall, i) for i in range(users)]
        start.wait(timeout=10)
        return [query.result(timeout=15) for query in queries]


def run():
    with TemporaryDirectory() as data:
        adapter = Mem0Adapter(data, api_key="offline-probe")
        model_started = threading.Event()
        model_release = threading.Event()
        try:
            for index in range(10):
                adapter.add([{"role": "user", "content": "我喜欢无糖乌龙茶。"}],
                            f"user-{index}", f"seed-{index}", infer=False)
            adapter.search("乌龙茶", "user-0")

            def offline_model(**kwargs):
                model_started.set()
                model_release.wait(15)
                return json.dumps({"memory": [{"text": "用户喜欢无糖绿茶。"}]})

            adapter.sdk.llm.generate_response = offline_model
            with ThreadPoolExecutor(max_workers=1) as worker:
                task = worker.submit(adapter.add, [
                    {"role": "user", "content": "我喜欢无糖绿茶。"},
                ], "writer", "mixed-write")
                try:
                    assert model_started.wait(10)
                    for count in (5, 10):
                        samples = [item for _ in range(5) for item in measure(adapter, count)]
                        ordered = sorted(ms for ms, _ in samples)
                        report = dict(users=count, count=len(ordered),
                                      p95_ms=round(ordered[math.ceil(len(ordered) * .95) - 1], 2),
                                      hits=sum(found for _, found in samples),
                                      over_250_ms=sum(ms > 250 for ms in ordered))
                        print(json.dumps(report), flush=True)
                finally:
                    model_release.set()
                assert task.result(timeout=15)
        finally:
            adapter.close()


if __name__ == "__main__":
    run()
