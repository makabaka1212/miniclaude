from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from pathlib import Path

from mini_claude.web.workspace import inspect_path


class Writer(sqlite3.Connection):
    # 单独的锁库不阻塞账本只读连接，进程退出由操作系统释放调度锁
    def __init__(self, root: Path) -> None:
        self.lease = sqlite3.connect(root / "scheduler.lock", timeout=0)
        try:
            self.lease.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            self.lease.close()
            raise RuntimeError("cannot acquire exclusive Core scheduler lock") from exc
        try:
            super().__init__(root / "demo.sqlite3")
        except BaseException:
            self.lease.close()
            raise

    # 主库关闭后才交出调度权
    def close(self) -> None:
        super().close()
        self.lease.close()


# 根据已经持久化的授权与回执判断风险，推理文本和工具提案均不能证明执行
def interruption(db: sqlite3.Connection, rid: str) -> str:
    effects: set[str] = set()
    waiting: set[str] = set()
    uncertain: set[str] = set()
    completed = False
    rows = db.execute(
        """SELECT kind,payload FROM events WHERE rid=?
                       AND (kind LIKE 'tool.call_%' OR kind LIKE 'permission.%') ORDER BY seq""",
        (rid,),
    )
    for kind, payload in rows:
        data = json.loads(payload)
        key = data.get("tool_use_id")
        if not key:
            continue
        if kind == "tool.call_started" and data.get("tool_name") in {"bash", "write_file"}:
            effects.add(key)
        elif kind == "permission.requested":
            waiting.add(key)
        elif kind == "permission.granted":
            waiting.discard(key)
            if key in effects:
                uncertain.add(key)
        elif kind == "permission.denied":
            waiting.discard(key)
        elif kind in {"tool.call_finished", "tool.call_failed"} and key in effects:
            if data.get("error_class") in {"unknown_result", "sync_failed"}:
                uncertain.add(key)
            else:
                uncertain.discard(key)
                if kind == "tool.call_finished" or data.get("changed"):
                    completed = True
    if uncertain:
        return "uncertain"
    if completed:
        return "completed"
    return "waiting" if waiting else "interrupted"


# 只在没有正式工作区时接回原目录，两次改名均完成时保留新目录
def repair(root: Path, sid: str) -> None:
    parent = root / "workspaces"
    if not re.fullmatch("[0-9a-f]{32}", sid):
        raise ValueError("invalid session id")
    inspect_path(parent)
    current = parent / sid
    backup = parent / (".previous-" + sid)
    if backup.exists() or backup.is_symlink():
        inspect_path(backup)
        if not current.exists() and not current.is_symlink():
            os.replace(backup, current)
        else:
            inspect_path(current)
            shutil.rmtree(backup)
    for temporary in parent.glob(".incoming-" + sid + "-*"):
        inspect_path(temporary)
        shutil.rmtree(temporary)
    if not current.exists():
        return
    inspect_path(current)
    for directory, children, files in os.walk(current):
        path = Path(directory)
        children[:] = [name for name in children if not (path / name).is_junction()]
        for name in files:
            if re.fullmatch(r"\.write-[a-z0-9_]{8}", name):
                inspect_path(path / name)
                (path / name).unlink()
