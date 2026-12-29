from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from mini_claude.web.cart import GUIDE
from mini_claude.web.model import SYSTEM
from mini_claude.web.node_demo import GUIDE as NODE_GUIDE
from mini_claude.web.workspace import TRUNCATED, parts

MAX_PREVIEW = 4096
INSTRUCTIONS = (SYSTEM + "\n" + GUIDE + "\n" + NODE_GUIDE).splitlines()
_FIELDS = {
    "read_file": ("path",),
    "write_file": ("path",),
    "bash": (),
    "list_dir": ("path",),
    "check_project": ("path",),
    "task_create": ("subject", "description", "blocked_by"),
    "task_get": ("task_id",),
    "task_list": (),
    "task_update": ("task_id", "status", "blocked_by"),
}
_SECRET = re.compile(
    r"(?i)(?:\b(?:sk-|ghp_|github_pat_)[\w.-]+|"
    r"(?:api[_-]?key|access[_-]?token|rpc[_-]?key|password|authorization|secret)"
    r"""['"]?\s*[:=]\s*(?:bearer\s+)?['"]?[^\s,'"]+|bearer\s+\S+)"""
)
_HOST_PATH = re.compile(r"""(?<![\w./])(?:[A-Za-z]:[\\/]|\\\\|/(?!/?\s))[^\s'"<>]*""")
_HIDDEN = re.compile(r"(?is)<(think|thinking|system)>.*?(?:</\1>|$)")


# 审批必须能原样显示，不能隐藏一部分命令或变更后仍让访客授权
def sensitive_review(review: dict[str, Any]) -> bool:
    text = "\n".join(str(review.get(key, "")) for key in ("command", "path", "diff"))
    return bool(
        _SECRET.search(text)
        or _HIDDEN.search(text)
        or any(line in text for line in INSTRUCTIONS if line)
    )


# 仅对网页展示文本脱敏，不改变 Agent 的结构化上下文
def visible(text: str) -> str:
    text = _HIDDEN.sub("", text)
    for line in INSTRUCTIONS:
        text = text.replace(line, "[内部提示已隐藏]")
    return _HOST_PATH.sub("[路径已隐藏]", _SECRET.sub("[凭证已隐藏]", text))


# 不向网页透传含特殊字符的供应商编号，所有关联事件使用同一映射
def public_id(value: str) -> str:
    if re.fullmatch(r"[\w.-]{1,160}", value) and not _SECRET.search(value):
        return value
    return hashlib.sha256(value.encode()).hexdigest()[:32]


class AnswerStream:
    # 缓冲跨分片的词和标记，避免把凭证前缀或隐藏段分片发布
    def __init__(self) -> None:
        self.buffer = ""

    # 文本按完整行或句段输出，工具开始、步骤结束时送出余量
    def feed(self, token: str = "", *, flush: bool = False) -> str:
        self.buffer += token
        if flush:
            cut = len(self.buffer)
        elif "<" in self.buffer or any(line.startswith(self.buffer) for line in INSTRUCTIONS):
            return ""
        else:
            cut = max(self.buffer.rfind(char) for char in "\n。！？；") + 1
            if (
                not cut
                and len(self.buffer) > 80
                and not re.search(
                    r"(?i)key|token|secret|password|authorization|bearer|[\\/]", self.buffer
                )
            ):
                cut = self.buffer.rfind(" ") + 1
        text, self.buffer = self.buffer[:cut], self.buffer[cut:]
        return visible(text)


# 按注册工具挑选已知参数，不允许未知字段进入回放记录
def arguments(name: str, params: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key in _FIELDS[name]:
        value = params.get(key)
        if key == "path" and isinstance(value, str):
            try:
                parts(value)
                data[key] = visible(value)
            except ValueError:
                data[key] = "[无效项目路径]"
        elif key in {"task_id", "blocked_by"}:
            if isinstance(value, int) or (
                isinstance(value, list) and all(isinstance(n, int) for n in value)
            ):
                data[key] = value
        elif isinstance(value, str):
            data[key] = visible(value)
    return data


# 仅公开工具调用的可见输入、有限结果、状态与耗时，不返回内部异常
def tool_data(raw: dict[str, Any]) -> dict[str, Any]:
    name = raw["tool_name"]
    data: dict[str, Any] = {
        "tool_use_id": public_id(raw["tool_use_id"]),
        "tool_name": name if name in _FIELDS else "unknown",
    }
    if "elapsed_ms" in raw:
        data["elapsed_ms"] = raw["elapsed_ms"]
    if name == "bash" and (
        raw["type"] == "tool.call_finished"
        or raw.get("error_class")
        in {
            "command_failed",
            "command_timeout",
            "sync_failed",
            "site_quota",
            "workspace_quota",
            "install_failed",
        }
    ):
        receipt = json.loads(raw.get("output", raw.get("error_message", "")))
        data.update(
            elapsed_ms=receipt["elapsed_ms"],
            exit_code=receipt["exit_code"],
            summary=f"退出码 {receipt['exit_code']}",
            truncated=receipt["truncated"],
            changed=[visible(path) for path in receipt.get("changed", [])],
            result=visible(receipt["output"]),
        )
        if "notice" in receipt:
            data["notice"] = receipt["notice"]
        if receipt.get("node_check"):
            data["node_check"] = receipt["node_check"]
        if receipt.get("cart_check"):
            label = {
                "passed": "原测试 3 项通过",
                "failed": "折扣测试失败",
                "unverified": "原测试未验证",
            }
            data["summary"] += " · " + label[receipt["cart_check"]]
        if raw["type"] == "tool.call_failed":
            data["error_class"] = raw["error_class"]
        return data
    if raw["type"] == "tool.call_failed":
        error = raw["error_class"]
        data["error_class"] = (
            error
            if error
            in {
                "permission_denied",
                "source_denied",
                "source_failed",
                "site_quota",
                "workspace_quota",
                "unavailable",
                "unknown_result",
                "snapshot_failed",
                "timeout",
                "invalid_path",
                "not_found",
                "invalid_config",
                "write_failed",
                "stale_file",
                "schema_error",
                "rate_limited",
            }
            else "runtime_error"
        )
    elif name in _FIELDS and name != "bash" and raw["type"] == "tool.call_started":
        params = arguments(name, raw["params"])
        if "path" in params:
            data["path"] = params["path"]
        preview = json.dumps(params, ensure_ascii=False, indent=2)
        data["arguments"] = preview[:MAX_PREVIEW]
        data["arguments_truncated"] = len(preview) > MAX_PREVIEW
    elif name in _FIELDS and raw["type"] == "tool.call_finished":
        text = raw["output"]
        if name in {"task_create", "task_update", "task_get"}:
            task = json.loads(text)
            data["task"] = {
                "id": task["id"],
                "status": task["status"],
                "subject": visible(task["subject"])[:256],
            }
            states = {"pending": "待处理", "in_progress": "进行中", "completed": "已完成"}
            data["summary"] = f"任务 #{task['id']} · {states.get(task['status'], '已更新')}"
            text = json.dumps(data["task"], ensure_ascii=False, indent=2)
        elif name == "write_file":
            data["summary"] = "已写入"
        elif name == "read_file":
            data["summary"] = f"{len(text.splitlines())} 行"
        elif name == "list_dir":
            data["summary"] = f"{len(text.splitlines())} 项"
        elif name == "check_project":
            data["summary"] = "配置检查完成"
        else:
            data["summary"] = "已读取任务清单"
        result = visible(text)
        data["result"] = result[:MAX_PREVIEW]
        data["truncated"] = len(result) > MAX_PREVIEW or text.endswith(TRUNCATED)
    return data
