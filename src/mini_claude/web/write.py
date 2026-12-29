from __future__ import annotations

import difflib
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mini_claude.core.tools.base import BaseTool, ToolResult
from mini_claude.web.quota import COMMIT, QuotaExceeded, allocated, usage
from mini_claude.web.workspace import MAX_BYTES, Workspace, inspect_path, parts


class WriteParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    path: str = Field(min_length=1, max_length=1024)
    content: str = Field(max_length=MAX_BYTES)

    @field_validator("path")
    @classmethod
    # 必须指定项目内的普通文件名
    def validate_path(cls, value: str) -> str:
        if not parts(value):
            raise ValueError("expected a relative file")
        return value

    @field_validator("content")
    @classmethod
    # 审批只接受能完整展示的有界 UTF-8 文本
    def validate_text(cls, value: str) -> str:
        if len(value.encode()) > MAX_BYTES or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value):
            raise ValueError("expected UTF-8 text up to 32 KiB")
        return value


@dataclass(frozen=True)
class Version:
    content: str
    identity: tuple[int, int, int]


# 工作区不挂载给命令进程，所有已存在的上级目录与目标都逐层核验
def version(workspace: Workspace, path: str) -> Version | None:
    target = workspace.root
    inspect_path(target.parent)
    info = inspect_path(target)
    for part in parts(path):
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("invalid directory")
        target /= part
        try:
            info = inspect_path(target)
        except FileNotFoundError:
            return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
        raise ValueError("not an editable file")
    content = WriteParams.validate_text(target.read_bytes().decode("utf8"))
    return Version(content, (info.st_ino, info.st_mtime_ns, info.st_ctime_ns))


# 保留全部变化行及末行换行信息，预览和历史使用同一份差异
def describe(old: Version | None, new: WriteParams) -> dict[str, Any]:
    previous = old.content if old else ""
    lines = difflib.unified_diff(
        previous.splitlines(keepends=True),
        new.content.splitlines(keepends=True),
        fromfile="a/" + new.path if old else "/dev/null",
        tofile="b/" + new.path,
    )
    diff = "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines
    )
    return {
        "path": new.path,
        "create": old is None,
        "diff": diff,
        "bytes": len(new.content.encode()),
        "scope": "写入完整文件内容，仅影响当前工作区。",
    }


class WriteFile(BaseTool):
    retry_on_error = False
    name = "write_file"
    description = "经批准创建或替换当前项目的一个 UTF-8 文件，content 为完整内容，最多 32 KiB。"
    params_model = WriteParams
    input_schema = WriteParams.model_json_schema()

    # 每个运行单独持有写入提案；只有授权后才能消费一次
    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace
        self.proposal: WriteParams | None = None
        self.before: Version | None = None
        self.approved = False
        self.review: dict[str, Any] = {}

    # 在请求审批之前读取精确原版
    def prepare(self, params: dict[str, Any]) -> None:
        self.approved = False
        self.proposal = WriteParams.model_validate(params)
        self.before = version(self.workspace, self.proposal.path)
        self.review = describe(self.before, self.proposal)

    # 在决定生效前以及提交临时文件前再次核对
    def current(self) -> bool:
        try:
            return (
                self.proposal is not None
                and version(self.workspace, self.proposal.path) == self.before
            )
        except (OSError, ValueError):
            return False

    # 同目录写入临时文件，只有完整落盘且版本一致才原子替换
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        with COMMIT:
            return self.commit(params)

    # 计算临时文件实际分配和替换目标的净增长，只在额度内发布新版本
    def commit(self, params: dict[str, object]) -> ToolResult:
        proposal, approved = self.proposal, self.approved
        self.approved = False
        if not approved or not proposal or params != proposal.model_dump():
            return ToolResult("写入未获授权。", True, "permission_denied")
        temporary: Path | None = None
        try:
            if not self.current():
                return ToolResult("文件已经变化，需重新读取和审批。", True, "stale_file")
            target = self.workspace.root.joinpath(*parts(proposal.path))
            previous = usage(self.workspace.root)
            old_size = allocated(target.lstat()) if self.before else 0
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=target.parent, prefix=".write-", delete=False
            ) as file:
                temporary = Path(file.name)
                file.write(proposal.content.encode())
                file.flush()
                os.fsync(file.fileno())
            if not self.current():
                return ToolResult("文件已经变化，需重新读取和审批。", True, "stale_file")
            self.workspace.quota.enforce(
                self.workspace.root, previous, previous - old_size + allocated(temporary.stat())
            )
            os.replace(temporary, target)
            temporary = None
            return ToolResult(f"已写入 {proposal.path}，共 {self.review['bytes']} 字节。")
        except QuotaExceeded as exc:
            return ToolResult(str(exc), True, exc.code)
        except (OSError, ValueError):
            return ToolResult("写入失败，请检查路径、文件权限和可用空间。", True, "write_failed")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
