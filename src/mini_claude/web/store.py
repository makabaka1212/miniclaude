from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mini_claude.core.bus.envelope import HandlerError
from mini_claude.web import usage
from mini_claude.web.quota import Quota
from mini_claude.web.recovery import Writer, interruption, repair
from mini_claude.web.workspace import Workspace

SESSION_TTL = 24 * 3600
GUEST_TTL = 7 * SESSION_TTL
RUNNING = "EXISTS(SELECT 1 FROM runs WHERE sid=s.sid AND status='running')"
EXPIRED = f"s.updated<=? AND NOT {RUNNING}"
SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS guests(
    owner TEXT PRIMARY KEY, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions(
    sid TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES guests,
    template TEXT NOT NULL DEFAULT 'ember',
    title TEXT NOT NULL DEFAULT '', updated REAL NOT NULL, purging INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS by_owner ON sessions(owner, updated DESC);
CREATE TABLE IF NOT EXISTS sandbox_instances(
    sid TEXT PRIMARY KEY REFERENCES sessions, instance TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS session_rules(
    sid TEXT NOT NULL REFERENCES sessions ON DELETE CASCADE,
    tool TEXT NOT NULL, decision TEXT NOT NULL CHECK(decision IN ('always_allow','always_deny')),
    PRIMARY KEY(sid,tool)
);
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
    def __init__(
        self, root: Path, *, max_concurrent_runs: int = 1, clock: Callable[[], float] = time.time
    ) -> None:
        if max_concurrent_runs < 1:
            raise ValueError("MINI_WEB_MAX_CONCURRENT_RUNS must be positive")
        self.max_concurrent_runs = max_concurrent_runs
        self.clock = clock
        self.quota = Quota.configured()
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.db = Writer(root)
        try:
            self.initialize()
        except BaseException:
            self.db.close()
            raise

    # 获得独占权后再迁移、登记遗留实例和恢复未提交轮次
    def initialize(self) -> None:
        root = self.root
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA + usage.SCHEMA)
        columns = {column[1] for column in self.db.execute("PRAGMA table_info(sessions)")}
        if "purging" not in columns:
            self.db.execute("ALTER TABLE sessions ADD COLUMN purging INTEGER NOT NULL DEFAULT 0")
        if "template" not in columns:
            with self.db:
                self.db.execute("ALTER TABLE sessions ADD COLUMN template TEXT")
        # 兼容旧版固定示例，迁移中断时只处理尚未初始化的会话
        for row in self.db.execute("SELECT sid FROM sessions WHERE template IS NULL").fetchall():
            project = Workspace(root, row["sid"], "ember", self.quota)
            with project.provision(), self.db:
                self.db.execute(
                    "UPDATE sessions SET template='ember',updated=? WHERE sid=?",
                    (self.clock(), row["sid"]),
                )
        self.orphans = dict(self.db.execute("SELECT sid,instance FROM sandbox_instances"))
        for row in self.db.execute("SELECT rid,sid FROM runs WHERE status='running'").fetchall():
            repair(root, row["sid"])
            self.finish(row["rid"], "interrupted")

    # 启动前先登记，确认销毁后再清除，旧实例的迟到回执不能移除新记录
    def track_instance(self, sid: str, instance: str, starting: bool) -> None:
        with self.db:
            if starting:
                self.db.execute("INSERT INTO sandbox_instances VALUES(?,?)", (sid, instance))
            else:
                self.db.execute(
                    "DELETE FROM sandbox_instances WHERE sid=? AND instance=?", (sid, instance)
                )
        if not starting and self.orphans.get(sid) == instance:
            del self.orphans[sid]

    # 有效凭证延续原访客，陌生或已过期的值绝不用于注册
    def guest(self, token: str = "") -> str:
        now = self.clock()
        with self.db:
            if re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
                updated = self.db.execute(
                    "UPDATE guests SET expires=? WHERE owner=? AND expires>?",
                    (now + GUEST_TTL, digest(token), now),
                )
                if updated.rowcount:
                    return token
            fresh = secrets.token_urlsafe(32)
            self.db.execute("INSERT INTO guests VALUES(?,?)", (digest(fresh), now + GUEST_TTL))
            return fresh

    # 每次业务操作重新校验有效期
    def owner(self, token: str, *, renew: bool = False) -> str:
        owner = digest(token)
        now = self.clock()
        if not self.db.execute(
            "SELECT 1 FROM guests WHERE owner=? AND expires>?", (owner, now)
        ).fetchone():
            raise HandlerError(401, "LOGIN_REQUIRED")
        if renew:
            with self.db:
                self.db.execute(
                    "UPDATE guests SET expires=? WHERE owner=?", (now + GUEST_TTL, owner)
                )
        return owner

    # 会话编号只在当前访客范围内查找
    def check_session(self, owner: str, sid: str) -> Workspace:
        row = self.db.execute(
            f"SELECT template, purging OR ({EXPIRED}) AS expired "
            "FROM sessions s WHERE sid=? AND owner=?",
            (self.clock() - SESSION_TTL, sid, owner),
        ).fetchone()
        if row is None:
            raise HandlerError(404, "NOT_FOUND")
        if row["expired"]:
            raise HandlerError(410, "SESSION_EXPIRED")
        return Workspace(self.root, sid, row["template"], self.quota)

    # 主动访问时重新核对，迟到的请求不得更新已经失效的会话
    def touch(self, owner: str, sid: str) -> None:
        with self.db:
            now = self.clock()
            if not self.db.execute(
                "UPDATE sessions AS s SET updated=? WHERE sid=? AND owner=? "
                f"AND NOT purging AND NOT ({EXPIRED})",
                (now, sid, owner, now - SESSION_TTL),
            ).rowcount:
                self.check_session(owner, sid)

    # 只对已经核验通过且仍在执行的本轮审批续期
    def decided(self, rid: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE sessions SET updated=? "
                "WHERE sid=(SELECT sid FROM runs WHERE rid=? AND status='running')",
                (self.clock(), rid),
            )

    # 过期记录先不可见，持久化清理标志使部分失败可在下次扫描重试
    def expired(self) -> list[sqlite3.Row]:
        with self.db:
            self.db.execute(
                "DELETE FROM guests WHERE expires<=? "
                "AND NOT EXISTS(SELECT 1 FROM sessions WHERE owner=guests.owner)",
                (self.clock(),),
            )
            return self.db.execute(
                f"SELECT sid,owner,updated FROM sessions s WHERE {EXPIRED}",
                (self.clock() - SESSION_TTL,),
            ).fetchall()

    # 重新比较候选快照，期间结束任务或发生主动活动均跳过
    def claim(self, candidate: sqlite3.Row) -> bool:
        with self.db:
            return bool(
                self.db.execute(
                    "UPDATE sessions AS s SET purging=1 WHERE sid=? AND owner=? "
                    f"AND updated=? AND {EXPIRED}",
                    (*candidate, self.clock() - SESSION_TTL),
                ).rowcount
            )

    # 确认文件和实例已处置后一次性删除事件、运行、授权及会话
    def purge(self, sid: str) -> None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                f"SELECT 1 FROM sessions s WHERE sid=? AND purging AND NOT {RUNNING}", (sid,)
            ).fetchone():
                return
            usage.archive(self.db, sid)
            self.db.execute(
                "DELETE FROM events WHERE rid IN (SELECT rid FROM runs WHERE sid=?)", (sid,)
            )
            self.db.execute("DELETE FROM runs WHERE sid=?", (sid,))
            self.db.execute("DELETE FROM sessions WHERE sid=?", (sid,))

    # 查询运行的归属与当前状态，未知编号与越权返回一致
    def check_run(self, owner: str, rid: str) -> str:
        row = self.db.execute(
            "SELECT status,sid FROM runs JOIN sessions USING(sid) WHERE rid=? AND owner=?",
            (rid, owner),
        ).fetchone()
        if row is None:
            raise HandlerError(404, "NOT_FOUND")
        self.check_session(owner, row["sid"])
        return str(row["status"])

    # 保存服务器已经核验的会话级选择，绝不更新本地权限文件
    def remember(self, sid: str, tool: str, decision: str) -> None:
        with self.db:
            self.db.execute("INSERT INTO session_rules VALUES(?,?,?)", (sid, tool, decision))

    # 仅查询该会话下完全相同的工具
    def rule(self, sid: str, tool: str) -> str | None:
        row = self.db.execute(
            "SELECT decision FROM session_rules WHERE sid=? AND tool=?", (sid, tool)
        ).fetchone()
        return str(row["decision"]) if row else None

    # 创建独立会话
    def create(self, owner: str, template: str = "ember") -> str:
        sid = new_id()
        with Workspace(self.root, sid, template, self.quota).provision(), self.db:
            self.db.execute(
                "INSERT INTO sessions(sid,owner,template,updated) VALUES(?,?,?,?)",
                (sid, owner, template, self.clock()),
            )
        return sid

    # 仅投影当前访客的会话标题和状态
    def sessions(self, owner: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.db.execute(
                f"""SELECT sid,title,updated,template,
               (SELECT status FROM runs WHERE sid=s.sid ORDER BY rowid DESC LIMIT 1) AS status
               FROM sessions s WHERE owner=? AND NOT purging AND NOT ({EXPIRED})
               ORDER BY updated DESC""",
                (owner, self.clock() - SESSION_TTL),
            )
        ]

    # 仅展示已校验归属的轮次及其计数，不返回内部消息或金额
    def history(self, owner: str, sid: str) -> list[dict[str, Any]]:
        self.check_session(owner, sid)
        rows = self.db.execute(
            f"""SELECT r.rid,question,status,answer,{usage.PUBLIC_TOTALS}
                FROM runs r LEFT JOIN model_attempts a ON r.rid=a.rid
                WHERE r.sid=? GROUP BY r.rowid ORDER BY r.rowid""",
            (sid,),
        )
        runs = []
        for row in rows:
            counts = dict(row)
            run = {key: counts.pop(key) for key in ("rid", "question", "status", "answer")}
            if run["status"] == "interrupted":
                event = self.db.execute(
                    "SELECT payload FROM events WHERE rid=? AND kind='run.interrupted'",
                    (run["rid"],),
                ).fetchone()
                if event:
                    run["recovery"] = json.loads(event[0]).get("recovery", "interrupted")
            runs.append({**run, "usage": counts})
        return runs

    # 事件重放只读当前累计值，不依赖浏览器对增量求和
    def run_usage(self, rid: str) -> dict[str, int]:
        return dict(
            self.db.execute(
                f"SELECT {usage.PUBLIC_TOTALS} FROM model_attempts a WHERE rid=?", (rid,)
            ).fetchone()
        )

    # 只恢复成功提交的结构化上下文
    def context(self, sid: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT messages FROM runs WHERE sid=? AND status='committed' ORDER BY rowid", (sid,)
        )
        return [message for row in rows for message in json.loads(row["messages"])]

    # 先查重再在同一写事务内争用名额，审批等待期间运行状态仍为 running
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
            if self.orphans:
                raise HandlerError(503, "RECOVERY_PENDING")
            if self.db.execute(
                "SELECT 1 FROM runs WHERE sid=? AND status='running'", (sid,)
            ).fetchone():
                raise HandlerError(409, "SESSION_BUSY")
            active = self.db.execute("SELECT count(*) FROM runs WHERE status='running'").fetchone()[
                0
            ]
            if active >= self.max_concurrent_runs:
                raise HandlerError(429, "GLOBAL_BUSY")
            rid, now = new_id(), self.clock()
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
            now = self.clock()
            changed = self.db.execute(
                """UPDATE runs SET status=?,answer=?,messages=?,ended=?
                   WHERE rid=? AND status='running'""",
                (status, answer, json.dumps(messages or []), now, rid),
            )
            if changed.rowcount:
                self.db.execute(
                    "UPDATE sessions SET updated=? WHERE sid=(SELECT sid FROM runs WHERE rid=?)",
                    (now, rid),
                )
                data = {"recovery": interruption(self.db, rid)} if status == "interrupted" else {}
                self.append(rid, f"run.{status}", data)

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
