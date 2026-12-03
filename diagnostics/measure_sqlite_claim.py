"""Measure durable claims on the filesystem that hosts the delivery ledger."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import sqlite3
import statistics
from tempfile import TemporaryDirectory
from threading import Barrier, Condition, Lock
from time import perf_counter
from unittest.mock import patch

from fat_fish.gateway.dedup import SeenMessages


def distribution(samples):
    values = sorted(samples)
    return {name: round(value * 1000, 3) for name, value in (
        ("p50", statistics.median(values)),
        ("p95", values[math.ceil(len(values) * .95) - 1]),
        ("p99", values[math.ceil(len(values) * .99) - 1]),
        ("max", values[-1]),
    )}


def measure(path, rounds):
    phases = {}
    original_connect = sqlite3.connect

    def record(name, start):
        phases.setdefault(name, []).append(perf_counter() - start)

    class Connection(sqlite3.Connection):
        def execute(self, sql, *args):
            started = perf_counter()
            try:
                return super().execute(sql, *args)
            finally:
                record("begin" if sql.startswith("BEGIN") else "sql", started)

        def commit(self):
            started = perf_counter()
            try:
                return super().commit()
            finally:
                record("commit", started)

        def close(self):
            started = perf_counter()
            try:
                return super().close()
            finally:
                record("close", started)

        def __exit__(self, *args):
            started = perf_counter()
            try:
                return super().__exit__(*args)
            finally:
                record("transaction_exit", started)

    def connect(*args, **kwargs):
        started = perf_counter()
        try:
            return original_connect(*args, factory=Connection, **kwargs)
        finally:
            record("connect", started)

    class TimedLock:
        def __init__(self):
            self.lock = Lock()

        def __enter__(self):
            started = perf_counter()
            self.lock.acquire()
            record("python_write_lock", started)

        def __exit__(self, *args):
            self.lock.release()

    class TimedCondition(Condition):
        def wait_for(self, predicate, timeout=None):
            started = perf_counter()
            try:
                return super().wait_for(predicate, timeout)
            finally:
                if timeout is not None:
                    record("batch_aggregation", started)

    ledger = SeenMessages(path)
    ledger._write_lock = TimedLock()
    batch = ledger._admission_batch
    batch._condition = TimedCondition()
    submit = batch.submit

    def timed_submit(operation):
        queued = perf_counter()

        def timed_operation(db):
            record("batch_enqueue_to_sql", queued)
            return operation(db)

        return submit(timed_operation)

    batch.submit = timed_submit
    with patch("sqlite3.connect", connect):
        ledger.open()
        try:
            assert ledger.begin_delivery("warm", "start")
            for count in (1, 2, 5, 10):
                for shared in (False, True):
                    phases.clear()
                    samples, waves, queued = [], [], []
                    with ThreadPoolExecutor(count) as pool:
                        for wave in range(rounds):
                            gate = Barrier(count + 1)

                            def claim(index, enqueued):
                                worker_start = perf_counter()
                                gate.wait()
                                ident = f"{count}:{shared}:{wave}:{0 if shared else index}"
                                begin = perf_counter()
                                success = ledger.begin_delivery("probe", ident)
                                end = perf_counter()
                                return success, worker_start - enqueued, end - begin, end, begin

                            futures = [pool.submit(claim, i, perf_counter()) for i in range(count)]
                            gate.wait()
                            outputs = [future.result() for future in futures]
                            waves.append(max(row[3] for row in outputs) - min(row[4] for row in outputs))
                            assert sum(row[0] for row in outputs) == (1 if shared else count)
                            queued.extend(row[1] for row in outputs)
                            samples.extend(row[2] for row in outputs)
                    print(json.dumps(dict(
                        concurrency=count, same_id=shared, rounds=rounds,
                        claim_ms=distribution(samples), wave_ms=distribution(waves),
                        executor_queue_ms=distribution(queued),
                        phases_ms={key: distribution(value) for key, value in phases.items()},
                    )), flush=True)
        finally:
            ledger.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--rounds", type=int, default=10)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    with TemporaryDirectory(dir=args.directory) as directory:
        measure(Path(directory) / "claim.sqlite3", args.rounds)
