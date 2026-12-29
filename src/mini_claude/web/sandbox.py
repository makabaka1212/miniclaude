from __future__ import annotations

import asyncio
import base64
import hashlib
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
from mini_claude.web.lifecycle import BoundExecutor, Executor
from mini_claude.web.node_demo import ARTIFACT, BUILD, evidence
from mini_claude.web.quota import COMMIT, MESSAGES, QuotaExceeded, usage
from mini_claude.web.workspace import Workspace, inspect_path, parts

FRAME = 24 * 1024 * 1024
INLINE_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 32768
CHUNK = 512 * 1024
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
            if key and job.get("op") != "stop" and not response.get("stopped"):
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


# 大文件以带长度的摘要进入清单，内容走独立的有界分片
def reference(path: Path) -> str:
    with path.open("rb") as data:
        return f"@{path.stat().st_size}:" + hashlib.file_digest(data, "sha256").hexdigest()


# 只传输当前项目快照，不暴露文件系统根、会话身份、环境变量或日志
def snapshot(workspace: Workspace) -> Files:
    root = workspace.root
    inspect_path(root.parent)
    inspect_path(root)
    result: Files = {}
    remaining = INLINE_BYTES
    stack = [root]
    while stack:
        directory = stack.pop()
        for entry in sorted(directory.iterdir()):
            name = entry.relative_to(root).as_posix()
            validate_name(name)
            info = inspect_path(entry)
            if len(result) >= MAX_ENTRIES:
                raise ValueError
            if stat.S_ISDIR(info.st_mode):
                result[name] = None
                stack.append(entry)
            else:
                if info.st_size > min(remaining, CHUNK):
                    result[name] = reference(entry)
                else:
                    remaining -= info.st_size
                    result[name] = base64.b64encode(entry.read_bytes()).decode("ascii")
    return result


# 先在独立目录验证完整回传快照，拒绝链接、超限、文件覆盖和父目录冲突
def stage(root: Path, files: Files, large: dict[str, Path] | None) -> None:
    if len(files) > MAX_ENTRIES:
        raise ValueError
    remaining = INLINE_BYTES
    for name, value in sorted(files.items()):
        validate_name(name)
        target = root.joinpath(*parts(name))
        if value is None:
            target.mkdir()
        elif value.startswith("@"):
            if not large or name not in large or reference(large[name]) != value:
                raise ValueError
            with large[name].open("rb") as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
        else:
            data = base64.b64decode(value, validate=True)
            remaining -= len(data)
            if remaining < 0:
                raise ValueError
            with target.open("xb") as output:
                output.write(data)


# 单写者在同一文件系统切换完整副本，交换失败时恢复旧目录
def reconcile(
    workspace: Workspace, before: Files, after: Files, large: dict[str, Path] | None = None
) -> list[str]:
    with COMMIT:
        return commit(workspace, before, after, large)


# 命令运行期间不锁定其他会话，发布时重新核对空间防止并发超卖
def commit(
    workspace: Workspace, before: Files, after: Files, large: dict[str, Path] | None
) -> list[str]:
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
    with tempfile.TemporaryDirectory(dir=root.parent, prefix=f".incoming-{root.name}-") as tmp:
        incoming = Path(tmp)
        stage(incoming, after, large)
        workspace.quota.enforce(root, usage(root), usage(incoming))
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
    quota: bool = False
    install_failed: bool = False
    package: str | None = None


class Bash(BaseTool):
    name = "bash"
    description = "经审批在当前项目根目录执行一条断网 Bash 命令。可改变当前项目文件。超时单位为秒。"
    params_model = BashParams
    input_schema = BashParams.model_json_schema()
    retry_on_error = False
    execution_timeout = 255.0

    # 服务端绑定执行器和工作区，调用不得指定挂载或环境
    def __init__(self, workspace: Workspace, executor: Executor | None) -> None:
        self.workspace = workspace
        self.executor = executor

    # 仅凭真实执行回执报告退出码，超时与不确定结果不覆盖原工作区
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        try:
            with tempfile.TemporaryDirectory(
                dir=self.workspace.root.parent, prefix=f".incoming-{self.workspace.root.name}-"
            ) as cache:
                return await self.execute(params, Path(cache))
        except OSError:
            return ToolResult("工作区暂不可写。", True, "snapshot_failed")

    # 通过服务端绑定的同一实例传输大文件，不把磁盘路径发给执行服务
    async def transfer(self, budget: int, **fields: Any) -> dict[str, Any]:
        if not isinstance(self.executor, BoundExecutor):
            raise ValueError("requires persistent executor")
        result = await self.executor.run({"transfer": fields, "budget": budget})
        if result.get("quota"):
            raise OSError("workspace full")
        if not result.get("ok"):
            raise ValueError("transfer failed")
        return result

    # 大文件按块导入，不把整个项目读入内存
    async def upload(self, budget: int, files: Files) -> None:
        large = [key for key, value in files.items() if value and value.startswith("@")]
        if large:
            await self.transfer(budget, action="reset")
        for name in large:
            with (self.workspace.root / name).open("rb") as data:
                while block := data.read(CHUNK):
                    await self.transfer(
                        budget, action="put", name=name, data=base64.b64encode(block).decode()
                    )

    # 仅取回已校验的普通文件分片，分配临时路径与外部文件名无关
    async def download(
        self, budget: int, before: Files, after: Files, cache: Path
    ) -> dict[str, Path]:
        paths: dict[str, Path] = {}
        remaining = budget
        for name, value in after.items():
            if not value or not value.startswith("@"):
                continue
            validate_name(name)
            size = int(value[1:].split(":")[0])
            remaining -= size
            if remaining < 0 or size < 0:
                raise ValueError
            if before.get(name) == value:
                paths[name] = self.workspace.root / name
                continue
            target = cache / str(len(paths))
            paths[name] = target
            with target.open("xb") as data:
                for offset in range(0, size, CHUNK):
                    part = await self.transfer(budget, action="get", name=name, offset=offset)
                    chunk = base64.b64decode(part["data"], validate=True)
                    if len(chunk) != min(CHUNK, size - offset):
                        raise ValueError
                    data.write(chunk)
        return paths

    # 命令执行与工作区发布属于同一轮操作，不重复执行失败命令
    async def execute(self, params: dict[str, object], cache: Path) -> ToolResult:
        if self.executor is None:
            return ToolResult("隔离执行服务未配置，命令未执行。", True, "unavailable")
        parsed = BashParams.model_validate(params)
        try:
            files = snapshot(self.workspace)
            budget, quota_error = self.workspace.quota.budget(self.workspace.root)
            budget = max(budget, usage(self.workspace.root))
        except (OSError, ValueError):
            return ToolResult(
                "工作区包含不支持的文件或超过快照限制，未执行。", True, "snapshot_failed"
            )
        try:
            async with asyncio.timeout(parsed.timeout + 75):
                await self.upload(budget, files)
                response = await self.executor.run(
                    {**parsed.model_dump(), "files": files, "budget": budget}
                )
            if response.get("error") == "unavailable":
                return ToolResult("沙箱未能启动，命令未执行。", True, "unavailable")
            if response.get("error") == "source_denied":
                return ToolResult(
                    "来源或版本不允许，请单独安装受控目录中的包。", True, "source_denied"
                )
            if response.get("error") == "source_failed":
                return ToolResult("受控软件源不可用或制品校验失败，未安装。", True, "source_failed")
            receipt = Receipt.model_validate(response)
        except (FileNotFoundError, ConnectionRefusedError):
            return ToolResult("隔离执行服务不可用，命令未执行。", True, "unavailable")
        except (OSError, TimeoutError, ValueError, TypeError, AttributeError):
            return ToolResult("执行结果未知，未自动重试。", True, "unknown_result")
        result = receipt.model_dump(exclude={"files"})
        failure = "command_failed" if receipt.exit_code else None
        if receipt.timeout:
            failure = "command_timeout"
        elif receipt.quota:
            failure = quota_error
        elif receipt.install_failed:
            failure = "install_failed"
            result["notice"] = "安装失败，本次变更未回写。"
        elif receipt.files is None:
            failure = "sync_failed"
        else:
            try:
                async with asyncio.timeout(50):
                    large = await self.download(budget, files, receipt.files, cache)
                result["changed"] = reconcile(self.workspace, files, receipt.files, large)
            except QuotaExceeded as exc:
                failure = exc.code
            except (OSError, ValueError, TypeError):
                failure = "sync_failed"
        if failure == "sync_failed":
            result["notice"] = "无法同步文件，请核对工作区。"
        if failure in MESSAGES:
            result["notice"] = MESSAGES[failure] + "本次变更未回写。"
        if failure == "command_timeout":
            result["notice"] = "已超时中断，本次修改未回写。"
        if receipt.package:
            if failure:
                result["output"] = "项目依赖未更新。" if not receipt.exit_code else receipt.output
            else:
                result["output"] = (
                    receipt.output.rstrip() + "\n" + receipt.package + " 已安装到当前项目。"
                )
        if self.workspace.template == "cart":
            result["cart_check"] = check_cart(parsed.command, files, result)
        if self.workspace.template == "node":
            size = None
            if (
                parsed.command.strip() == BUILD
                and not failure
                and (receipt.files or {}).get(ARTIFACT)
            ):
                size = (self.workspace.root / ARTIFACT).stat().st_size
            result["node_check"] = evidence(parsed.command, result, size)
        return ToolResult(json.dumps(result, ensure_ascii=False), bool(failure), failure)
