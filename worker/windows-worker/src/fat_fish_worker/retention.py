"""Conservative offline cleanup of published Worker reports."""
from contextlib import closing
from datetime import datetime
import json
import os
import sqlite3
import time
from uuid import UUID

from .artifacts import sha256
from .files import locked_parent
from .policy import reparse


def _query(path, sql):
    if not path.is_file() or reparse(path):
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql).fetchall()


def _measure(path):
    if path.is_file():
        info = path.stat()
        return info.st_size, info.st_mtime
    size, last = 0, path.stat().st_mtime
    for folder, dirs, files in os.walk(path):
        base = type(path)(folder)
        dirs[:] = [name for name in dirs if not reparse(base / name)]
        for name in files:
            item = base / name
            if not reparse(item):
                info = item.stat()
                size += info.st_size
                last = max(last, info.st_mtime)
    return size, last


def inventory(state, days=30, *, delete=False):
    if type(days) is not int or days < 1:
        raise ValueError("result_retention_days")
    worker = state / "worker.sqlite3"
    cache = state / "artifacts"
    receipts = cache / "confirmed.sqlite3"
    reports = {}
    owners = {}
    if cache.exists() and not reparse(cache):
        for key, task in _query(receipts, "SELECT artifact_id, task_id FROM confirmed"):
            owners[key] = task
        if _query(receipts, "SELECT name FROM sqlite_master WHERE name='report_ack'"):
            for key, task, digest, when in _query(receipts, "SELECT * FROM report_ack"):
                reports[key] = task, digest, when
    results = {}
    for task, data in _query(worker, """SELECT t.id,e.data FROM task t JOIN event e
            ON t.id=e.task_id AND t.seq=e.seq WHERE t.state='succeeded'
            AND NOT EXISTS (SELECT 1 FROM native_session n WHERE n.task_id=t.id AND n.can_continue=1)"""):
        result = json.loads(data).get("result") or {}
        if not any(result.get(k) for k in ("patch", "edit_workspace", "can_continue")):
            results[task] = result.get("artifact") or {}

    rows = []
    for category in ("agent-results", "app-workspaces", "artifacts"):
        root = state / category
        if not root.is_dir() or reparse(root):
            continue
        for item in sorted(root.iterdir()):
            if category == "artifacts" and item.name.startswith("confirmed.sqlite3"):
                continue
            task = owners.get(item.stem) if category == "artifacts" else item.name
            reason = "归属或送达状态未确认"
            if reparse(item):
                rows.append(dict(task=task, path=str(item), bytes=None, last=None, reason="跳过重解析点"))
                continue
            size, last = _measure(item)
            eligible = False
            if category == "app-workspaces":
                reason = "保留编辑副本及会话"
            elif category == "artifacts" and task:
                reason = "由传输缓存期限管理"
            elif category == "agent-results" and item.is_dir():
                report = item / "agent-reply.md"
                artifact = results.get(task, {})
                ack = reports.get(artifact.get("artifact_id"))
                if (item / "workspace.patch").exists():
                    reason = "保留补丁"
                elif (ack and ack[:2] == (task, artifact.get("sha256"))
                      and artifact.get("filename") == report.name and str(UUID(task)) == task
                      and list(item.iterdir()) == [report] and not reparse(report) and report.is_file()):
                    with locked_parent(state, report):
                        last = max(last, ack[2])
                        if report.stat().st_nlink == 1 and sha256(report) == ack[1]:
                            eligible = time.time() - last > days * 86400
                            reason = "已过期" if eligible else "保留期内"
                            if delete and eligible:
                                report.unlink()
                                reason = "已清理"
                    if reason == "已清理":
                        item.rmdir()
            rows.append(dict(task=task, path=str(item), bytes=size,
                             last=datetime.fromtimestamp(last).isoformat(), reason=reason, eligible=eligible))
    return rows
