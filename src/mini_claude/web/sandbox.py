from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mini_claude.core.tools.base import BaseTool, ToolResult
from mini_claude.web.cart import check_cart
from mini_claude.web.lifecycle import Executor
from mini_claude.web.workspace import Workspace, inspect_path, parts

FRAME = 6 * 1024 * 1024
MAX_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 512
Files = dict[str, str | None]


class SandboxClient:
    managed = True

    # 每个沙箱持有一条独立内部连接，Core 退出或断线后由执行服务回收
    def __init__(self, path: str) -> None:
        self.path = path
        self.connections: dict[str, tuple[asyncio.StreamReader, asyncio.StreamWriter]] = {}

    # 连接中断时不能对未知状态的命令自动重发
    async def run(self, job: dict[str, Any]) -> dict[str, Any]:
        if sys.platform == "win32":
            raise OSError("requires a Unix socket")
        key = job.get("instance", "")
        if key in self.connections:
            reader, writer = self.connections[key]
        else:
            reader, writer = await asyncio.open_unix_connection(self.path, limit=FRAME)
        keep = False
        try:
            writer.write(json.dumps(job).encode() + b"\n")
            await writer.drain()
            response: dict[str, Any] = json.loads(await reader.readline())
            if key and not response.get("stopped"):
                self.connections[key] = (reader, writer)
                keep = True
            return response
        finally:
            if not keep:
                self.connections.pop(key, None)
                writer.close()
                await writer.wait_closed()


# 对两端传入的目录结构使用同一组边界，杜绝路径别名和大小写覆盖
def validate_name(name: str) -> None:
    if not parts(name) or len(name.split("/")) > 32:
        raise ValueError("invalid file")


# 只传输当前项目快照，不暴露文件系统根、会话身份、环境变量或日志
def snapshot(workspace: Workspace) -> Files:
    root = workspace.root
    inspect_path(root.parent)
    inspect_path(root)
    result: Files = {}
    remaining = MAX_BYTES
    stack = [root]
    while stack:
        directory = stack.pop()
        for entry in directory.iterdir():
            name = entry.relative_to(root).as_posix()
            validate_name(name)
            info = inspect_path(entry)
            if len(result) >= MAX_ENTRIES:
                raise ValueError
            if stat.S_ISDIR(info.st_mode):
                result[name] = None
                stack.append(entry)
            else:
                remaining -= info.st_size
                if remaining < 0:
                    raise ValueError
                result[name] = base64.b64encode(entry.read_bytes()).decode("ascii")
    return result


# 先在独立目录验证完整回传快照，拒绝链接、超限、文件覆盖和父目录冲突
def stage(root: Path, files: Files) -> None:
    if len(files) > MAX_ENTRIES:
        raise ValueError
    remaining = MAX_BYTES
    for name, value in sorted(files.items()):
        validate_name(name)
        target = root.joinpath(*parts(name))
        if value is None:
            target.mkdir()
        else:
            data = base64.b64decode(value, validate=True)
            remaining -= len(data)
            if remaining < 0:
                raise ValueError
            with target.open("xb") as output:
                output.write(data)


# 单写者在同一文件系统切换完整副本，交换失败时恢复旧目录
def reconcile(workspace: Workspace, before: Files, after: Files) -> list[str]:
    if snapshot(workspace) != before:
        raise ValueError("workspace changed")
    changed = sorted(
        key
        for key in before.keys() | after.keys()
        if key not in before or key not in after or before[key] != after[key]
    )
    if not changed:
        return []
    root = workspace.root
    with tempfile.TemporaryDirectory(dir=root.parent, prefix=".incoming-") as tmp:
        incoming = Path(tmp)
        stage(incoming, after)
        backup = root.parent / (".previous-" + root.name)
        if backup.exists() or backup.is_symlink():
            raise ValueError("recovery required")
        os.replace(root, backup)
        try:
            os.replace(incoming, root)
        except BaseException:
            os.replace(backup, root)
            raise
        shutil.rmtree(backup)
    return changed


class BashParams(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    command: str = Field(min_length=1, max_length=4096)
    timeout: int = Field(default=60, ge=1, le=120)

    @field_validator("command")
    @classmethod
    # 禁止空命令、控制字符和易误导的双向文本覆盖
    def command_text(cls, command: str) -> str:
        if not command.strip() or any(
            (ord(c) < 32 and c not in "\n\t")
            or "\u202a" <= c <= "\u202e"
            or "\u2066" <= c <= "\u2069"
            for c in command
        ):
            raise ValueError("invalid command")
        return command


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    exit_code: int
    elapsed_ms: int = Field(ge=0)
    truncated: bool
    timeout: bool
    output: str = Field(max_length=65536)
    files: Files | None


class Bash(BaseTool):
    name = "bash"
    description = "经审批在当前项目根目录执行一条断网 Bash 命令。可改变当前项目文件。超时单位为秒。"
    params_model = BashParams
    input_schema = BashParams.model_json_schema()
    retry_on_error = False
    execution_timeout = 145.0

    # 服务端绑定执行器和工作区，调用不得指定挂载或环境
    def __init__(self, workspace: Workspace, executor: Executor | None) -> None:
        self.workspace = workspace
        self.executor = executor

    # 仅凭真实执行回执报告退出码，超时与不确定结果不覆盖原工作区
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        if self.executor is None:
            return ToolResult("隔离执行服务未配置，命令未执行。", True, "unavailable")
        parsed = BashParams.model_validate(params)
        try:
            files = snapshot(self.workspace)
        except (OSError, ValueError):
            return ToolResult(
                "工作区包含不支持的文件或超过快照限制，未执行。", True, "snapshot_failed"
            )
        try:
            async with asyncio.timeout(parsed.timeout + 20):
                response = await self.executor.run({**parsed.model_dump(), "files": files})
            if response.get("error") == "unavailable":
                return ToolResult("沙箱未能启动，命令未执行。", True, "unavailable")
            receipt = Receipt.model_validate(response)
        except (FileNotFoundError, ConnectionRefusedError):
            return ToolResult("隔离执行服务不可用，命令未执行。", True, "unavailable")
        except (OSError, TimeoutError, ValueError, TypeError, AttributeError):
            return ToolResult("执行结果未知，未自动重试。", True, "unknown_result")
        result = receipt.model_dump(exclude={"files"})
        failure = "command_failed" if receipt.exit_code else None
        if receipt.timeout:
            failure = "command_timeout"
        elif receipt.files is None:
            failure = "sync_failed"
        else:
            try:
                result["changed"] = reconcile(self.workspace, files, receipt.files)
            except (OSError, ValueError, TypeError):
                failure = "sync_failed"
        if failure == "sync_failed":
            result["notice"] = "无法同步文件，请核对工作区。"
        if failure == "command_timeout":
            result["notice"] = "已超时中断，本次修改未回写。"
        if self.workspace.template == "cart":
            result["cart_check"] = check_cart(parsed.command, files, result)
        return ToolResult(json.dumps(result, ensure_ascii=False), bool(failure), failure)
