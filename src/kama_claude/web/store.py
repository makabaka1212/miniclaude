from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

from kama_claude.core.bus.envelope import HandlerError

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS guests(
    owner TEXT PRIMARY KEY, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions(
    sid TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES guests,
    title TEXT NOT NULL DEFAULT '', updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS by_owner ON sessions(owner, updated DESC);
CREATE TABLE IF NOT EXISTS runs(
    rid TEXT PRIMARY KEY, sid TEXT NOT NULL REFERENCES sessions,
    request TEXT NOT NULL, question TEXT NOT NULL, status TEXT NOT NULL,
    answer TEXT NOT NULL DEFAULT '', messages TEXT NOT NULL DEFAULT '[]',
    started REAL NOT NULL, ended REAL, UNIQUE(sid,request)
);
CREATE UNIQUE INDEX IF NOT EXISTS active_run ON runs(sid) WHERE status='running';
CREATE TABLE IF NOT EXISTS events(
    rid TEXT NOT NULL REFERENCES runs, seq INTEGER NOT NULL,
    kind TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(rid,seq)
);
"""


# 使用不可预测的服务端标识，不接受外部输入构造存储路径
def new_id() -> str:
    return secrets.token_hex(16)


# 凭证只用于查找本人的数据，不将原文持久化
def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class DemoStore:
    # 在单一 Core 中打开独立数据库，把上次未正常结束的运行标为中断
    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.db = sqlite3.connect(root / "demo.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        for row in self.db.execute("SELECT rid FROM runs WHERE status='running'").fetchall():
            self.finish(row["rid"], "interrupted")

    # 创建本机测试凭证，仅存摘要
    def guest(self) -> str:
        token = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("INSERT INTO guests VALUES(?,?)", (digest(token), time.time() + 86400))
        return token

    # 每次业务操作重新校验有效期
    def owner(self, token: str) -> str:
        owner = digest(token)
        if not self.db.execute(
            "SELECT 1 FROM guests WHERE owner=? AND expires>?", (owner, time.time())
        ).fetchone():
            raise HandlerError(401, "LOGIN_REQUIRED")
        return owner

    # 会话编号只在当前访客范围内查找
    def check_session(self, owner: str, sid: str) -> None:
        if not self.db.execute(
            "SELECT 1 FROM sessions WHERE sid=? AND owner=?", (sid, owner)
        ).fetchone():
            raise HandlerError(404, "NOT_FOUND")

    # 查询运行的归属与当前状态，未知编号与越权返回一致
    def check_run(self, owner: str, rid: str) -> str:
        row = self.db.execute(
            "SELECT status FROM runs JOIN sessions USING(sid) WHERE rid=? AND owner=?",
            (rid, owner),
        ).fetchone()
        if row is None:
            raise HandlerError(404, "NOT_FOUND")
        return str(row["status"])

    # 为同一访客创建新会话并限制空会话数量
    def create(self, owner: str) -> str:
        sid = new_id()
        with self.db:
            if (
                self.db.execute("SELECT COUNT(*) FROM sessions WHERE owner=?", (owner,)).fetchone()[
                    0
                ]
                >= 20
            ):
                raise HandlerError(429, "SESSION_LIMIT")
            self.db.execute(
                "INSERT INTO sessions(sid,owner,updated) VALUES(?,?,?)", (sid, owner, time.time())
            )
        return sid

    # 仅投影当前访客的会话标题和状态
    def sessions(self, owner: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.db.execute(
                """SELECT sid,title,updated,
               (SELECT status FROM runs WHERE sid=s.sid ORDER BY rowid DESC LIMIT 1) AS status
               FROM sessions s WHERE owner=? ORDER BY updated DESC""",
                (owner,),
            )
        ]

    # 浏览器只能获取问题、结果和状态，禁止返回内部消息
    def history(self, owner: str, sid: str) -> list[dict[str, Any]]:
        self.check_session(owner, sid)
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT rid,question,status,answer FROM runs WHERE sid=? ORDER BY rowid", (sid,)
            )
        ]

    # 只恢复成功提交的结构化上下文
    def context(self, sid: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT messages FROM runs WHERE sid=? AND status='committed' ORDER BY rowid", (sid,)
        )
        return [message for row in rows for message in json.loads(row["messages"])]

    # 在短事务中依次校验归属、查重、并发和额度，返回编号与是否需要启动任务
    def reserve(self, owner: str, sid: str, request: str, question: str) -> tuple[str, bool]:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.check_session(owner, sid)
            old = self.db.execute(
                "SELECT rid,question FROM runs WHERE sid=? AND request=?", (sid, request)
            ).fetchone()
            if old:
                if old["question"] != question:
                    raise HandlerError(409, "REQUEST_CONFLICT")
                return old["rid"], False
            rows = self.db.execute(
                "SELECT status FROM runs JOIN sessions USING(sid) WHERE owner=?", (owner,)
            ).fetchall()
            if any(row["status"] == "running" for row in rows):
                raise HandlerError(409, "SESSION_BUSY")
            if len(rows) >= 5:
                raise HandlerError(429, "ROUND_LIMIT")
            if (
                self.db.execute("SELECT COUNT(*) FROM runs WHERE status='running'").fetchone()[0]
                >= 2
            ):
                raise HandlerError(429, "SITE_BUSY")
            rid, now = new_id(), time.time()
            self.db.execute(
                "INSERT INTO runs(rid,sid,request,question,status,started) VALUES(?,?,?,?,?,?)",
                (rid, sid, request, question, "running", now),
            )
            self.db.execute(
                "UPDATE sessions SET updated=?,title=COALESCE(NULLIF(title,''),?) WHERE sid=?",
                (now, question[:40], sid),
            )
            return rid, True

    # 仅在调用方事务内分配下一个连续序号并持久化网页事件
    def append(self, rid: str, kind: str, data: dict[str, Any]) -> None:
        self.db.execute(
            """INSERT INTO events SELECT ?,COALESCE(MAX(seq),0)+1,?,?
               FROM events WHERE rid=?""",
            (rid, kind, json.dumps(data, ensure_ascii=False), rid),
        )

    # 将消息、最终状态和终态通知作为一个整体提交
    def finish(
        self, rid: str, status: str, answer: str = "", messages: list[dict[str, Any]] | None = None
    ) -> None:
        with self.db:
            changed = self.db.execute(
                """UPDATE runs SET status=?,answer=?,messages=?,ended=?
                   WHERE rid=? AND status='running'""",
                (status, answer, json.dumps(messages or []), time.time(), rid),
            )
            if changed.rowcount:
                self.append(rid, f"run.{status}", {})

    # 历史补发与实时读取共用同一个查询，避免换流时漏事件
    def batch(self, rid: str, after: int) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM events WHERE rid=? AND seq>? ORDER BY seq LIMIT 64", (rid, after)
        )
        return [
            {
                "run_id": rid,
                "seq": row["seq"],
                "type": row["kind"],
                "data": json.loads(row["payload"]),
            }
            for row in rows
        ]
