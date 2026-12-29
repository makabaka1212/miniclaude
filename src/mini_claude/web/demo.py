from __future__ import annotations

import asyncio
import json
import tomllib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mini_claude.core.bus.envelope import HandlerError
from mini_claude.core.bus.events import LlmTokenEvent
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock
from mini_claude.core.permissions.manager import PermissionManager
from mini_claude.core.permissions.policy import PermissionDecision, ToolPolicy
from mini_claude.core.task.manager import TaskManager
from mini_claude.core.tools.base import BaseTool, ToolResult
from mini_claude.core.tools.builtin import TaskCreateTool, TaskGetTool, TaskListTool, TaskUpdateTool
from mini_claude.core.tools.registry import ToolRegistry
from mini_claude.web.cart import GUIDE, cart_step
from mini_claude.web.lifecycle import Executor
from mini_claude.web.node_demo import GUIDE as NODE_GUIDE
from mini_claude.web.node_demo import node_step
from mini_claude.web.sandbox import Bash, BashParams
from mini_claude.web.store import DemoStore
from mini_claude.web.workspace import TRUNCATED, Workspace, parts
from mini_claude.web.write import WriteFile


class ReadParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=1024)

    @field_validator("path")
    @classmethod
    # 拒绝工作区以外的路径
    def check_path(cls, path: str) -> str:
        parts(path)
        return path


class DirectoryParams(ReadParams):
    path: str = "."


class CheckParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: Literal["pyproject.toml"]


class WorkspaceTool(BaseTool):
    # 工具只持有本会话的工作区对象
    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace

    # 文件内容和列表均使用页面相同的只读视图，错误中不带系统路径
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        assert self.params_model
        path = self.params_model.model_validate(params).model_dump()["path"]
        try:
            view = self.workspace.view(path)
        except HandlerError:
            return ToolResult("项目内路径不存在或不可访问", True, "not_found")
        if self.name == "list_dir":
            if view["kind"] != "directory":
                return ToolResult("请选择目录", True, "invalid_path")
            content = "\n".join(
                item["name"] + ("/" if item["directory"] else "") for item in view["entries"]
            )
        elif view["kind"] == "binary":
            return ToolResult(f"二进制文件 · {view['size']} 字节")
        elif view["kind"] != "text":
            return ToolResult("请选择文件", True, "invalid_path")
        elif self.name == "check_project":
            try:
                project = tomllib.loads(view["content"])["project"]
                version = project["requires-python"]
                if view["truncated"] or not isinstance(version, str):
                    raise ValueError
                return ToolResult(f"Python 版本要求 {version}")
            except (ValueError, KeyError, TypeError):
                return ToolResult("无法确认项目的 Python 版本要求", True, "invalid_config")
        else:
            content = view["content"]
        return ToolResult(content + (TRUNCATED if view["truncated"] else ""))


class DemoRead(WorkspaceTool):
    name = "read_file"
    description = "Read a text file using a path relative to this project's root."
    params_model = ReadParams
    input_schema = ReadParams.model_json_schema()


class DemoList(WorkspaceTool):
    name = "list_dir"
    description = "List a project directory. Start with the project root (.)."
    params_model = DirectoryParams
    input_schema = DirectoryParams.model_json_schema()


class CheckProject(WorkspaceTool):
    name = "check_project"
    description = "Ask for approval to statically check the sample project's Python requirement."
    params_model = CheckParams
    input_schema = CheckParams.model_json_schema()


# 所有工具绑定当前会话，Bash 不复用终端的宿主机执行器
def demo_tools(
    manager: TaskManager,
    *,
    workspace: Workspace,
    writer: WriteFile,
    executor: Executor | None = None,
) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in (
        DemoRead(workspace),
        DemoList(workspace),
        writer,
        Bash(workspace, executor),
        TaskCreateTool(manager),
        TaskGetTool(manager),
        TaskListTool(manager),
        TaskUpdateTool(manager),
    ):
        registry.register(tool)
    if workspace.template == "ember":
        registry.register(CheckProject(workspace))
    return registry


class DemoPermissions(PermissionManager):
    # 禁止加载个人授权文件，待审批集合仅在单轮内有效
    def __init__(
        self, session_id: str, timeout: float, store: DemoStore, writer: WriteFile | None = None
    ) -> None:
        if not session_id.strip():
            raise ValueError("missing web session id")
        self.session_id = session_id
        self.store = store
        self.writer = writer
        self.review: dict[str, Any] = {}
        super().__init__({"check_project": ToolPolicy(PermissionDecision.ASK)}, timeout_s=timeout)

    # 从现有的等待请求取得工具及会话，在唤醒执行循环前保存有效的会话级选择
    def decide(self, tool_id: str, tool: str, decision: str) -> None:
        request = self._pending.get(tool_id)
        if (
            not request
            or request.future.done()
            or request.session_id != self.session_id
            or request.tool_name != tool
        ):
            raise HandlerError(409, "APPROVAL_EXPIRED")
        if tool == "write_file" and decision in ("allow_once", "always_allow"):
            if not self.writer or not self.writer.current():
                self.respond(tool_id, "stale")
                raise HandlerError(409, "APPROVAL_STALE")
        if decision in ("always_allow", "always_deny"):
            self.store.remember(self.session_id, tool, decision)
        self.respond(tool_id, decision)

    # 始终决定由 Web 会话库管理，不使用终端的跨会话缓存
    def _apply_response(self, decision: str, session_id: str, tool_name: str) -> bool:
        return session_id == self.session_id and decision in ("allow_once", "always_allow")

    # 自动允许浏览与任务操作，对每种需审批的工具提供完整审阅内容
    async def check_and_wait(
        self,
        tool_use_id: str,
        tool_name: str,
        params: dict[str, Any],
        session_id: str,
        event_emitter: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> tuple[bool, str]:
        if session_id != self.session_id or not tool_use_id:
            return False, "auto_deny"
        if tool_name in {
            "task_get",
            "task_list",
            "task_create",
            "task_update",
            "list_dir",
            "read_file",
        }:
            return True, "auto_allow"
        if tool_name == "bash":
            command = BashParams.model_validate(params)
            self.review = {
                "path": ".",
                "command": command.command,
                "timeout": command.timeout,
                "scope": "命令可直接创建、修改或删除当前工作区的文件，"
                "即使已拒绝写文件工具。沙箱断网，受控安装由执行服务下载已核准的包。",
            }
            return await self.request(tool_use_id, tool_name, params, session_id, event_emitter)
        if tool_name == "write_file" and self.writer:
            while True:
                try:
                    self.writer.prepare(params)
                except (ValueError, OSError):
                    return False, "invalid_target"
                self.review = self.writer.review
                allowed, choice = await self.request(
                    tool_use_id, tool_name, params, session_id, event_emitter
                )
                if choice != "stale":
                    self.writer.approved = allowed
                    return allowed, choice
        if tool_name != "check_project" or params != {"path": "pyproject.toml"}:
            return False, "auto_deny"
        self.review = {
            "path": params["path"],
            "scope": "只在当前项目中静态解析 Python 版本要求，不修改文件或运行代码。",
        }
        return await self.request(tool_use_id, tool_name, params, session_id, event_emitter)

    # 检查、写入和命令分别采用对应工具的会话授权
    async def request(
        self,
        tool_use_id: str,
        tool_name: str,
        params: dict[str, Any],
        session_id: str,
        event_emitter: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> tuple[bool, str]:
        from mini_claude.web.trace import sensitive_review

        if sensitive_review(self.review):
            self.review = {}
            return False, "sensitive_review"
        rule = self.store.rule(session_id, tool_name)
        if rule:
            return (
                rule == "always_allow",
                "session_allow" if rule == "always_allow" else "session_deny",
            )
        return await super().check_and_wait(
            tool_use_id, tool_name, params, session_id, event_emitter
        )


class DemoModel:
    # 以可调节的间隔模拟流式返回，测试时可设为零
    def __init__(self, delay: float = 0.07) -> None:
        self.delay = delay

    # 模拟模型只选择工具，执行、授权、错误与消息保存沿用真实路径
    async def chat(
        self,
        messages: list[dict[str, object]],
        tool_schemas: list[dict[str, object]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
    ) -> LlmResponse:
        await asyncio.sleep(self.delay * 3)
        question = next(
            m for m in reversed(messages) if m["role"] == "user" and isinstance(m["content"], str)
        )
        followup = messages[0] is not question and "三行" in str(question["content"])
        if system and NODE_GUIDE in system:
            answer = node_step(messages, run_id)
            if answer.tool_calls:
                return answer
            return await self.stream(bus, run_id, answer.text)
        if system and GUIDE in system:
            answer = cart_step(messages, str(question["content"]), run_id)
            if answer.tool_calls:
                return answer
            return await self.stream(bus, run_id, answer.text)

        # 产生跨运行不重复的工具调用编号
        def call(name: str, **params: object) -> ToolCallBlock:
            return ToolCallBlock(id=f"{run_id}-{step}-{name}", name=name, input=params)

        example = any(tool["name"] == "check_project" for tool in tool_schemas)
        installs = ("pip install six==1.17.0", "npm install is-number@7.0.0")
        if not example and all(cmd in str(question["content"]) for cmd in installs):
            commands = (
                *installs,
                'python -c "import six; print(six.__version__)" && '
                '''node -p "require('is-number')(42)"''',
            )
            if step > 1:
                blocks = messages[-1]["content"]
                if not isinstance(blocks, list) or blocks[-1].get("is_error"):
                    return await self.stream(bus, run_id, "依赖验证未完成，请查看命令结果。")
                if step > len(commands):
                    output = json.loads(blocks[-1]["content"])["output"].strip()
                    return await self.stream(
                        bus, run_id, "Python 与 Node.js 实际运行输出如下。\n" + output
                    )
            return LlmResponse("tool_use", [call("bash", command=commands[step - 1])])
        if not example and step == 1:
            return LlmResponse(stop_reason="tool_use", tool_calls=[call("list_dir")])

        if example and not followup:
            if step == 1:
                calls = [
                    call("task_create", subject="排查空笔记库启动失败"),
                    call("list_dir"),
                ]
            elif step == 2:
                calls = [
                    call("task_update", task_id=1, status="in_progress"),
                    call("read_file", path="README.md"),
                ]
            elif step == 3:
                calls = [
                    call("read_file", path="pyproject.toml"),
                    call("check_project", path="pyproject.toml"),
                ]
            elif step == 4:
                calls = [
                    call("read_file", path="ember/notes.py"),
                    call("task_update", task_id=1, status="completed"),
                ]
            else:
                calls = []
            if calls:
                return LlmResponse(stop_reason="tool_use", tool_calls=calls)

        # 只采用当前轮或最近已提交分析中的工具返回值
        results = [
            block
            for msg in messages
            if isinstance(msg["content"], list)
            for block in msg["content"]
            if block.get("type") == "tool_result"
        ]

        # 离线演示也只引用实际收到的工具结果
        def result(suffix: str) -> str:
            for block in reversed(results):
                if block["tool_use_id"].endswith(suffix):
                    return "" if block.get("is_error") else str(block["content"])
            return ""

        if not example:
            listing = result("-1-list_dir")
            text = (
                f"当前目录包含\n{listing}"
                if listing
                else "工作区为空。可以先讨论项目结构和实现思路。"
            )
        else:
            check = result("-3-check_project") or "未完成配置检查"
            readme = result("-2-read_file")
            source = result("-4-read_file")
            text = (
                "1. "
                + check
                + "\n2. "
                + ("启动命令 python -m ember" if "python -m ember" in readme else "启动方式待核对")
            )
            text += "\n3. " + (
                "验证命令 python -m pytest" if "python -m pytest" in readme else "测试方式待核对"
            )
            if not followup and "return notes[0]" in source:
                text += (
                    "\n\nember/notes.py 直接读取第一个元素，空列表会触发 IndexError。"
                    "建议先判断列表是否为空，空时返回「暂无笔记」。"
                    "当前仅做只读分析，未修改文件或执行测试。"
                )
        return await self.stream(bus, run_id, text)

    # 模拟模型的各个示例使用同一条公开文本流
    async def stream(self, bus: EventBus, run_id: str, text: str) -> LlmResponse:
        for i in range(0, len(text), 4):
            await asyncio.sleep(self.delay)
            await bus.publish(
                LlmTokenEvent(
                    run_id=run_id, token=text[i : i + 4], ts=datetime.now(UTC).isoformat()
                )
            )
        return LlmResponse(stop_reason="end_turn", text=text)
