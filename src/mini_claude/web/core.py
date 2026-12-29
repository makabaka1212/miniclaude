from __future__ import annotations

import asyncio
import hmac
import logging
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mini_claude.core.bus.envelope import HandlerError
from mini_claude.core.config import MiniConfig
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.provider import AnthropicProvider
from mini_claude.core.runner import AgentRunner
from mini_claude.web.cart import GUIDE
from mini_claude.web.demo import DemoPermissions, demo_tools
from mini_claude.web.lifecycle import Executor, SandboxPool
from mini_claude.web.model import SYSTEM, RuntimeModel
from mini_claude.web.node_demo import GUIDE as NODE_GUIDE
from mini_claude.web.sandbox import SandboxClient
from mini_claude.web.store import DemoStore, new_id
from mini_claude.web.trace import AnswerStream, public_id, tool_data, visible
from mini_claude.web.usage import UsageLedger
from mini_claude.web.workspace import TEMPLATES, remove_session
from mini_claude.web.write import WriteFile

logger = logging.getLogger(__name__)


# 浏览器与服务端同步刷新访客凭证，和单个会话是否实际续期分开判断
def renew_guest(op: str, passive: bool) -> bool:
    return op in {"renew", "create", "submit", "approve", "open"} or (op == "files" and not passive)


class Submit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_msg_id: str = Field(min_length=1, max_length=80)
    content: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    # 拒绝纯空白问题
    def nonempty(self) -> Submit:
        if not self.content.strip():
            raise ValueError("empty question")
        return self


class CreateSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    template: Literal["blank", "ember", "cart", "node"] = "ember"


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["allow_once", "always_allow", "deny_once", "always_deny"]


class DemoCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str
    op: Literal[
        "model",
        "guest",
        "renew",
        "open",
        "sessions",
        "templates",
        "files",
        "sandbox",
        "create",
        "history",
        "submit",
        "watch",
        "approve",
    ]
    template: str = "ember"
    path: str = "."
    passive: bool = False
    token: str = ""
    sid: str = ""
    rid: str = ""
    aid: str = ""
    after: int = Field(default=0, ge=0, le=2147483647)
    message: Submit | None = None
    approval: Approval | None = None


@dataclass(frozen=True)
class Pending:
    aid: str
    tool: str
    tool_id: str
    params: dict[str, Any]
    review: dict[str, Any]
    expires: float
    permissions: DemoPermissions

    # 待办由运行编号索引，工具调用、参数和会话由服务端创建并绑定
    def public(self) -> dict[str, Any]:
        return {
            "aid": self.aid,
            "tool": self.tool,
            "tool_use_id": public_id(self.tool_id),
            **self.review,
            "expires": self.expires,
        }


class DemoCore:
    # Core 是演示数据库唯一写入方，所有运行共用一个事件总线
    def __init__(
        self,
        root: Path,
        key: str,
        *,
        runtime: RuntimeModel,
        executor: Executor | None = None,
        timeout: float = 60,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = DemoStore(
            root,
            max_concurrent_runs=int(os.getenv("MINI_WEB_MAX_CONCURRENT_RUNS", "1")),
            clock=clock,
        )
        self.key = key
        self.timeout = timeout
        self.clock = clock
        self.runtime = runtime
        socket_path = os.getenv("MINI_SANDBOX_SOCKET")
        self.executor = executor or (SandboxClient(socket_path) if socket_path else None)
        self.pool = (
            SandboxPool(
                self.executor,
                self.store.max_concurrent_runs,
                clock=time.monotonic if clock is time.time else clock,
                track=self.store.track_instance,
            )
            if self.executor and getattr(type(self.executor), "managed", False) is True
            else None
        )
        self.provider = runtime.provider
        if isinstance(self.provider, AnthropicProvider):
            ledger = UsageLedger(self.store.db, deepseek=runtime.deepseek)
            self.provider = self.provider.with_recorder(ledger.start)
        self.bus = EventBus()
        self.pending: dict[str, Pending] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.cleanup_lock = asyncio.Lock()
        self.stopping = asyncio.Event()
        self.cleaner = asyncio.create_task(self.maintain())

    # 仅向可信执行服务发送幂等的停止请求，未确认时保留登记并暂停新运行
    async def recover(self) -> None:
        if not self.pool:
            return
        for sid, key in list(self.store.orphans.items()):
            try:
                async with asyncio.timeout(15):
                    result = await self.pool.backend.run({"op": "stop", "instance": key})
                if result.get("stopped") is True:
                    self.store.track_instance(sid, key, False)
            except (OSError, ValueError, TimeoutError):
                logger.warning("sandbox recovery deferred")

    # 到期先持久化清理权，再逐个停止实例、清理目录并合并账本
    async def cleanup_expired(self) -> None:
        async with self.cleanup_lock:
            await self.recover()
            for candidate in self.store.expired():
                sid = candidate["sid"]
                try:
                    if sid in self.store.orphans or not self.store.claim(candidate):
                        continue
                    if self.pool and not await self.pool.retire(sid):
                        continue
                    await asyncio.to_thread(remove_session, self.store.root, sid)
                    self.store.purge(sid)
                except (OSError, ValueError, sqlite3.Error):
                    logger.warning("session cleanup deferred")

    # 启动时补扫，停机信号唤醒休眠且不打断正在进行的文件删除
    async def maintain(self) -> None:
        while not self.stopping.is_set():
            try:
                await self.cleanup_expired()
            except sqlite3.Error:
                logger.warning("session scan deferred")
            try:
                await asyncio.wait_for(
                    self.stopping.wait(), timeout=5 if self.store.orphans else 60
                )
            except TimeoutError:
                pass

    # 服务停止时等待正在执行的任务完成取消与清理
    async def close(self) -> None:
        self.stopping.set()
        await self.cleaner
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.pool:
            await self.pool.close()
        self.store.db.close()

    # 绝对截止时间独立于事件回放，过期后立即撤回待办并唤醒工具循环
    def current_approval(self, rid: str) -> Pending | None:
        item = self.pending.get(rid)
        if item and item.expires <= self.clock():
            del self.pending[rid]
            item.permissions.respond(item.tool_id, "timeout")
            return None
        return item

    # 只接收由本地网关构造的受限命令，拒绝通用 RPC 透传
    async def dispatch(self, params: dict[str, Any]) -> dict[str, Any]:
        cmd = DemoCommand.model_validate(params)
        if not hmac.compare_digest(cmd.key.encode(), self.key.encode()):
            raise HandlerError(403, "FORBIDDEN")
        if cmd.op == "model":
            self.store.db.execute("SELECT 1").fetchone()
            return {"mode": self.runtime.mode, "model": self.runtime.name}
        if cmd.op == "guest":
            return {"token": self.store.guest(cmd.token)}
        owner = self.store.owner(cmd.token, renew=renew_guest(cmd.op, cmd.passive))
        if cmd.op == "renew":
            return {"token": cmd.token}
        if cmd.op == "templates":
            return {"templates": TEMPLATES}
        if cmd.op == "files":
            view = self.store.check_session(owner, cmd.sid).view(cmd.path)
            if not cmd.passive:
                self.store.touch(owner, cmd.sid)
            return view
        if cmd.op == "sandbox":
            self.store.check_session(owner, cmd.sid)
            if cmd.sid in self.store.orphans:
                return {"state": "recovering"}
            return {"state": self.pool.status(cmd.sid) if self.pool else "unavailable"}
        if cmd.op == "sessions":
            return {"sessions": self.store.sessions(owner)}
        if cmd.op == "create":
            return {"session_id": self.store.create(owner, cmd.template)}
        if cmd.op in {"history", "open"}:
            runs = self.store.history(owner, cmd.sid)
            if cmd.op == "open":
                self.store.touch(owner, cmd.sid)
            pending = self.current_approval(runs[-1]["rid"]) if runs else None
            return {"runs": runs, "pending": pending.public() if pending else None}
        if cmd.op == "submit" and cmd.message:
            rid, fresh = self.store.reserve(
                owner, cmd.sid, cmd.message.client_msg_id, cmd.message.content
            )
            if fresh:
                if self.pool:
                    self.pool.pin(cmd.sid)
                self.tasks[rid] = asyncio.create_task(
                    self.execute(owner, cmd.sid, rid, cmd.message.content)
                )
            return {"run_id": rid}
        status = self.store.check_run(owner, cmd.rid)
        if cmd.op == "watch":
            batch = self.store.batch(cmd.rid, cmd.after)
            if not batch and status == "running":
                await asyncio.sleep(0.12)
                owner = self.store.owner(cmd.token)
                status = self.store.check_run(owner, cmd.rid)
                batch = self.store.batch(cmd.rid, cmd.after)
            pending = self.current_approval(cmd.rid)
            return {
                "events": batch,
                "server_time": self.clock(),
                "usage": self.store.run_usage(cmd.rid),
                "done": status != "running" and len(batch) < 64,
                "pending": pending.public() if pending else None,
            }
        if cmd.op == "approve" and cmd.approval:
            item = self.current_approval(cmd.rid)
            if status != "running" or not item or item.aid != cmd.aid:
                raise HandlerError(409, "APPROVAL_EXPIRED")
            try:
                item.permissions.decide(item.tool_id, item.tool, cmd.approval.decision)
            except HandlerError as exc:
                if "APPROVAL_STALE" in str(exc):
                    del self.pending[cmd.rid]
                raise
            del self.pending[cmd.rid]
            self.store.decided(cmd.rid)
            return {"ok": True}
        raise HandlerError(400, "INVALID_COMMAND")

    # 在事件分发前显式选择公开字段，不透传工具原始参数、文本结果与异常
    def record(self, rid: str, permissions: DemoPermissions, event: BaseModel) -> None:
        raw = event.model_dump()
        if raw.get("run_id") != rid:
            return
        kind = str(raw["type"])
        data: dict[str, Any] = {}
        if kind == "permission.requested":
            if raw["session_id"] != permissions.session_id:
                return
            item = Pending(
                new_id(),
                raw["tool_name"],
                raw["tool_use_id"],
                raw["params"],
                permissions.review,
                self.clock() + self.timeout,
                permissions,
            )
            self.pending[rid] = item
            data = item.public()
        elif kind in {"permission.granted", "permission.denied"}:
            current = self.pending.get(rid)
            if current and current.tool_id == raw["tool_use_id"]:
                self.pending.pop(rid)
            data["decision"] = raw["decision"]
            data["tool_use_id"] = public_id(raw["tool_use_id"])
            if raw["decision"] != "invalid_target":
                data["review"] = permissions.review
        elif kind.startswith("tool.call_"):
            data = tool_data(raw)
        elif kind == "llm.usage":
            data = {
                k: raw[k]
                for k in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                )
            }
        elif kind in ("step.started", "step.finished"):
            data["step"] = raw["step"]
        elif kind not in ("run.started", "run.finished"):
            return
        with self.store.db:
            self.store.append(rid, kind, data)

    # 执行与 WebSocket 解耦，异常或取消后清除审批并保留上次已提交历史
    async def execute(self, owner: str, sid: str, rid: str, question: str) -> None:
        stream = AnswerStream()

        # 在工具开始前送出上一段可见文本，隐藏推理和模型内部对象不进入公开事件
        async def capture(event: BaseModel) -> None:
            kind = getattr(event, "type", "")
            if kind == "llm.token":
                token = stream.feed(getattr(event, "token", ""))
            else:
                token = (
                    stream.feed(flush=True)
                    if kind in {"tool.call_started", "step.finished", "run.finished"}
                    else ""
                )
            if token:
                with self.store.db:
                    self.store.append(rid, "llm.token", {"token": token})
            if kind != "llm.token":
                self.record(rid, permissions, event)

        try:
            project = self.store.check_session(owner, sid)
            writer = WriteFile(project)
            permissions = DemoPermissions(sid, self.timeout, self.store, writer)
            config = MiniConfig()
            config.agent.max_steps = 12
            runner = AgentRunner(
                config,
                bus=self.bus,
                provider=self.provider,
                extra_handlers=[capture],
                permission_manager=permissions,
                isolated_tools=partial(
                    demo_tools,
                    workspace=project,
                    writer=writer,
                    executor=self.pool.bind(sid) if self.pool else self.executor,
                ),
                isolated_session_id=sid,
                runs_dir=self.store.root / "sessions" / sid / "runs",
            )
            result = await runner.run_and_capture(
                question,
                run_id=rid,
                prior_messages=self.store.context(sid),
                system_prompt_override=SYSTEM
                + {"cart": "\n" + GUIDE, "node": "\n" + NODE_GUIDE}.get(project.template, ""),
            )
            if result.status == "success" and result.result.strip():
                messages = [{"role": "user", "content": question}, *result.messages]
                self.store.finish(rid, "committed", visible(result.result), messages)
            else:
                self.store.finish(rid, "failed")
        except asyncio.CancelledError:
            self.store.finish(rid, "interrupted")
            raise
        except Exception:
            logger.error("demo run failed rid=%s", rid)
            self.store.finish(rid, "failed")
        finally:
            if self.pool:
                self.pool.release(sid)
            self.pending.pop(rid, None)
            self.tasks.pop(rid, None)
