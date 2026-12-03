"""Coalesce concurrent short writes without weakening SQLite commit durability."""

from concurrent.futures import Future
from threading import Condition


class SQLiteWriteBatch:
    def __init__(self, transaction, *, limit=16, window=.004):
        self._transaction = transaction
        self._limit = limit
        self._window = window
        self._condition = Condition()
        self._pending = []
        self._leader = False

    def submit(self, operation):
        result = Future()
        with self._condition:
            self._condition.wait_for(lambda: len(self._pending) < self._limit)
            self._pending.append((operation, result))
            self._condition.notify_all()
            self._condition.wait_for(lambda: result.done() or not self._leader)
            if result.done():
                return result.result()
            self._leader = True
        self._commit_batch()
        return result.result()

    def _commit_batch(self):
        with self._condition:
            self._condition.wait_for(
                lambda: len(self._pending) == self._limit, timeout=self._window,
            )
            batch, self._pending = self._pending, []
            self._condition.notify_all()
        try:
            with self._transaction() as db:
                values = [operation(db) for operation, _ in batch]
        except BaseException as error:
            for _, future in batch:
                future.set_exception(error)
        else:
            for (_, future), value in zip(batch, values):
                future.set_result(value)
        finally:
            with self._condition:
                self._leader = False
                self._condition.notify_all()
