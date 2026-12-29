from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from mini_claude.core.bus.events import LlmTokenEvent
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock
from mini_claude.core.permissions.manager import PermissionManager
from mini_claude.core.permissions.policy import PermissionDecision, ToolPolicy
from mini_claude.core.task.manager import TaskManager
from mini_claude.core.tools.base import BaseTool, ToolResult
from mini_claude.core.tools.builtin import TaskCreateTool, TaskGetTool, TaskListTool, TaskUpdateTool
from mini_claude.core.tools.registry import ToolRegistry

# 只读样例直接打包，不把模型提供的路径交给操作系统
FILES = {
    "README.md": "# Ember Notes\n运行 python -m ember，使用 python -m pytest 验证测试。",
    "pyproject.toml": '[project]\nname = "ember-notes"\nrequires-python = ">=3.12"\n',
}


class ReadParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: Literal["README.md", "pyproject.toml"]


class DemoRead(BaseTool):
    name = "read_file"
    description = "Read one file from the Ember Notes example."
    params_model = ReadParams
    input_schema = ReadParams.model_json_schema()

    # 只返回固定清单内的文本，不解析主机路径
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        return ToolResult(content=FILES[ReadParams.model_validate(params).path])


class RootParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: Literal["."] = "."


class DemoList(BaseTool):
    name = "list_dir"
    description = "List the root of the Ember Notes example."
    params_model = RootParams
    input_schema = RootParams.model_json_schema()

    # 列举虚拟示例根目录
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        RootParams.model_validate(params)
        return ToolResult(content="\n".join(FILES))


# 每轮只给工具注册表注入受限文件视图与独立任务管理器
def demo_tools(manager: TaskManager) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in (
        DemoRead(),
        DemoList(),
        TaskCreateTool(manager),
        TaskGetTool(manager),
        TaskListTool(manager),
        TaskUpdateTool(manager),
    ):
        registry.register(tool)
    return registry


class DemoPermissions(PermissionManager):
    # 禁止加载个人授权文件，待审批集合仅在单轮内有效
    def __init__(self, session_id: str, timeout: float) -> None:
        if not session_id.strip():
            raise ValueError("missing web session id")
        self.session_id = session_id
        super().__init__({"read_file": ToolPolicy(PermissionDecision.ASK)}, timeout_s=timeout)

    # 任务与 README 自动通过，依赖文件必须交给本轮独立的审批管理器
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
        if tool_name in {"task_get", "task_list", "task_create", "task_update", "list_dir"}:
            return True, "auto_allow"
        if tool_name == "read_file" and params == {"path": "README.md"}:
            return True, "auto_allow"
        if tool_name != "read_file" or params != {"path": "pyproject.toml"}:
            return False, "auto_deny"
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

        # 产生跨运行不重复的工具调用编号
        def call(name: str, **params: object) -> ToolCallBlock:
            return ToolCallBlock(id=f"{run_id}-{step}-{name}", name=name, input=params)

        if not followup:
            if step == 1:
                calls = [
                    call("task_create", subject="核对启动命令与 Python 版本"),
                    call("list_dir"),
                ]
            elif step == 2:
                calls = [
                    call("task_update", task_id=1, status="in_progress"),
                    call("read_file", path="README.md"),
                ]
            elif step == 3:
                calls = [call("read_file", path="pyproject.toml")]
            elif step == 4:
                calls = [call("task_update", task_id=1, status="completed")]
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
        config = next(
            (block for block in reversed(results) if block["tool_use_id"].endswith("-3-read_file")),
            None,
        )
        verified = config is not None and not config.get("is_error")
        version = (
            "Python 3.12 或更高版本（pyproject.toml）"
            if verified
            else "未获准读取依赖文件，Python 版本待确认"
        )
        text = (
            f"1. {version}。\n"
            "2. 在项目根目录运行 python -m ember（README.md）。\n"
            "3. 运行 python -m pytest（README.md）。"
        )
        if not followup:
            text += "\n\n建议补一条测试：空笔记库首次启动时，应显示空列表并正常退出。"
        for i in range(0, len(text), 4):
            await asyncio.sleep(self.delay)
            await bus.publish(
                LlmTokenEvent(
                    run_id=run_id, token=text[i : i + 4], ts=datetime.now(UTC).isoformat()
                )
            )
        return LlmResponse(stop_reason="end_turn", text=text)
