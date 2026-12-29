from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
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
from mini_claude.web.demo import DemoPermissions, demo_tools
from mini_claude.web.model import SYSTEM, RuntimeModel
from mini_claude.web.store import DemoStore, new_id
from mini_claude.web.usage import UsageLedger
from mini_claude.web.workspace import TEMPLATES, parts

logger = logging.getLogger(__name__)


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
    template: Literal["blank", "ember"] = "ember"


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["allow_once", "always_allow", "deny_once", "always_deny"]


class DemoCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str
    op: Literal[
        "model",
        "guest",
        "sessions",
        "templates",
        "files",
        "create",
        "history",
        "submit",
        "watch",
        "approve",
    ]
    template: str = "ember"
    path: str = "."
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
    expires: float
    permissions: DemoPermissions

    # 待办由运行编号索引，工具调用、参数和会话由服务端创建并绑定
    def public(self) -> dict[str, Any]:
        return {
            "aid": self.aid,
            "tool": self.tool,
            "tool_use_id": self.tool_id,
            "path": self.params["path"],
            "expires": self.expires,
            "scope": "只在当前项目中静态解析 Python 版本要求，不修改文件或运行代码。",
        }


class DemoCore:
    # Core 是演示数据库唯一写入方，所有运行共用一个事件总线
    def __init__(
        self,
        root: Path,
        key: str,
        *,
        runtime: RuntimeModel,
        timeout: float = 60,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = DemoStore(
            root, max_concurrent_runs=int(os.getenv("MINI_WEB_MAX_CONCURRENT_RUNS", "1"))
        )
        self.key = key
        self.timeout = timeout
        self.clock = clock
        self.runtime = runtime
        self.provider = runtime.provider
        if isinstance(self.provider, AnthropicProvider):
            ledger = UsageLedger(self.store.db, deepseek=runtime.deepseek)
            self.provider = self.provider.with_recorder(ledger.start)
        self.bus = EventBus()
        self.pending: dict[str, Pending] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}

    # 服务停止时等待正在执行的任务完成取消与清理
    async def close(self) -> None:
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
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
        owner = self.store.owner(cmd.token)
        if cmd.op == "templates":
            return {"templates": TEMPLATES}
        if cmd.op == "files":
            return self.store.check_session(owner, cmd.sid).view(cmd.path)
        if cmd.op == "sessions":
            return {"sessions": self.store.sessions(owner)}
        if cmd.op == "create":
            return {"session_id": self.store.create(owner, cmd.template)}
        if cmd.op == "history":
            runs = self.store.history(owner, cmd.sid)
            pending = self.current_approval(runs[-1]["rid"]) if runs else None
            return {"runs": runs, "pending": pending.public() if pending else None}
        if cmd.op == "submit" and cmd.message:
            rid, fresh = self.store.reserve(
                owner, cmd.sid, cmd.message.client_msg_id, cmd.message.content
            )
            if fresh:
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
            item.permissions.decide(item.tool_id, item.tool, cmd.approval.decision)
            del self.pending[cmd.rid]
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
            data["tool_use_id"] = raw["tool_use_id"]
        elif kind.startswith("tool.call_"):
            data = {
                k: raw[k]
                for k in ("tool_name", "tool_use_id", "elapsed_ms", "error_class")
                if k in raw
            }
            if kind == "tool.call_started" and raw["tool_name"] in {
                "read_file",
                "list_dir",
                "check_project",
            }:
                path = raw["params"].get("path", ".")
                if isinstance(path, str):
                    try:
                        parts(path)
                        data["path"] = path
                    except ValueError:
                        pass
            if kind == "tool.call_finished":
                name = raw["tool_name"]
                if name in ("task_create", "task_update", "task_get"):
                    task = json.loads(raw["output"])
                    data["task"] = {k: task[k] for k in ("id", "subject", "status")}
                    data["summary"] = f"任务 #{task['id']} · {task['status']}"
                elif name == "read_file":
                    data["summary"] = f"{len(raw['output'].splitlines())} 行"
                elif name == "list_dir":
                    data["summary"] = f"{len(raw['output'].splitlines())} 项"
                elif name == "check_project":
                    data["summary"] = "配置检查完成"
                elif name == "task_list":
                    data["summary"] = "已读取任务清单"
        elif kind == "llm.token":
            data["token"] = raw["token"]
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
        permissions = DemoPermissions(sid, self.timeout, self.store)

        # 绑定本轮的审批管理器和网页事件投影
        async def capture(event: BaseModel) -> None:
            self.record(rid, permissions, event)

        try:
            project = self.store.check_session(owner, sid)
            config = MiniConfig()
            config.agent.max_steps = 12
            runner = AgentRunner(
                config,
                bus=self.bus,
                provider=self.provider,
                extra_handlers=[capture],
                permission_manager=permissions,
                isolated_tools=partial(demo_tools, workspace=project),
                isolated_session_id=sid,
                runs_dir=self.store.root / "sessions" / sid / "runs",
            )
            result = await runner.run_and_capture(
                question,
                run_id=rid,
                prior_messages=self.store.context(sid),
                system_prompt_override=SYSTEM,
            )
            if result.status == "success" and result.result.strip():
                messages = [{"role": "user", "content": question}, *result.messages]
                self.store.finish(rid, "committed", result.result, messages)
            else:
                self.store.finish(rid, "failed")
        except asyncio.CancelledError:
            self.store.finish(rid, "interrupted")
            raise
        except Exception:
            logger.error("demo run failed rid=%s", rid)
            self.store.finish(rid, "failed")
        finally:
            self.pending.pop(rid, None)
            self.tasks.pop(rid, None)
