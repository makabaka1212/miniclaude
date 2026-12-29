from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from mini_claude.core.bus.envelope import HandlerError
from mini_claude.core.events.bus import EventBus
from mini_claude.core.llm.types import LlmResponse, ToolCallBlock
from mini_claude.web.core import DemoCore
from mini_claude.web.model import RuntimeModel
from mini_claude.web.workspace import EMBER, Workspace
from mini_claude.web.write import WriteFile


class OneOperation:
    # 模拟单次工具提案，使用真实执行和权限链路
    def __init__(self, name: str, params: dict[str, object]) -> None:
        self.name = name
        self.params = params

    # 第二步直接结束，便于核对首次操作的独立结果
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
        if step == 1:
            return LlmResponse("tool_use", [ToolCallBlock("call", self.name, self.params)])
        return LlmResponse("end_turn", text="结束")


# 提交一轮并返回服务端的真实运行编号
async def start(core: DemoCore, base: dict[str, str], key: str) -> str:
    result = await core.dispatch(
        dict(base, op="submit", message={"content": "请求", "client_msg_id": key})
    )
    return str(result["run_id"])


# 等待可操作的审批快照，刷新读取不得改变编号
async def pending(core: DemoCore, base: dict[str, str], rid: str) -> dict[str, Any]:
    async with asyncio.timeout(5):
        while True:
            result = await core.dispatch(dict(base, op="history"))
            if result["pending"]:
                return dict(result["pending"])
            assert result["runs"][-1]["status"] == "running"
            await asyncio.sleep(0.01)


# 审批只携带决定和服务端分配的编号
async def decide(core: DemoCore, base: dict[str, str], rid: str, aid: str, choice: str) -> None:
    await core.dispatch(dict(base, op="approve", rid=rid, aid=aid, approval={"decision": choice}))


# 功能：完整差异随文件版本重新审批，拒绝、超时和跨会话操作均不写入
# 设计：模拟审批中改动文件，重放原差异，再对同名文件和新文件验证不同决定
async def test_versioned_approval(tmp_path: Path) -> None:
    name = "ember/notes.py"
    content = "x" * 5000 + "\n最后一行"
    operation = OneOperation("write_file", {"path": name, "content": content})
    now = 1000.0
    core = DemoCore(
        tmp_path, "key", runtime=RuntimeModel(operation, "fake", "mock"), clock=lambda: now
    )
    token = core.store.guest()
    owner = core.store.owner(token)
    sid = core.store.create(owner)
    base = {"key": "key", "token": token, "sid": sid}
    project = core.store.check_session(owner, sid)
    other = core.store.check_session(owner, core.store.create(owner))
    try:
        rid = await start(core, base, "first")
        item = await pending(core, base, rid)
        assert item == await pending(core, base, rid)
        assert not item["create"] and "+最后一行" in item["diff"]
        assert project.view(name)["content"] == EMBER[name]
        (project.root / name).write_text("版本二", encoding="utf8")
        with pytest.raises(HandlerError, match="APPROVAL_STALE"):
            await decide(core, base, rid, item["aid"], "always_allow")
        latest = await pending(core, base, rid)
        assert "-版本二" in latest["diff"] and latest["aid"] != item["aid"]
        assert (
            project.view(name)["content"] == "版本二" and core.store.rule(sid, "write_file") is None
        )
        await decide(core, base, rid, latest["aid"], "allow_once")
        await core.tasks[rid]
        assert (await core.dispatch(dict(base, op="files", path=name)))["content"] == content
        assert other.view(name)["content"] == EMBER[name]
        assert [
            e["data"]["review"]["diff"]
            for e in core.store.batch(rid, 0)
            if e["type"] == "permission.granted"
        ] == [latest["diff"]]
        operation.params = {"path": "sub/new.py", "content": "print(1)\n"}
        for choice in ("deny_once", "timeout", "always_allow"):
            run = await start(core, base, choice)
            card = await pending(core, base, run)
            assert card["create"] and "+print(1)" in card["diff"]
            if choice == "timeout":
                now += 61
                with pytest.raises(HandlerError, match="APPROVAL_EXPIRED"):
                    await decide(core, base, run, card["aid"], "allow_once")
            else:
                await decide(core, base, run, card["aid"], choice)
            await core.tasks[run]
            assert (project.root / "sub/new.py").exists() == (choice == "always_allow")
        operation.params = {"path": name, "content": "changed again"}
        auto = await start(core, base, "auto")
        await asyncio.wait_for(core.tasks[auto], 3)
        assert project.view(name)["content"] == "changed again"
        assert any(
            e["data"].get("review", {}).get("diff") == latest["diff"]
            for e in core.store.batch(rid, 0)
        )
    finally:
        await core.close()


# 功能：越界、特殊文件和替换失败均不会污染原文件或残留临时文件
# 设计：创建外部文件硬链接并注入系统写入异常，检查仅消费一次授权
async def test_atomic_write(tmp_path: Path) -> None:
    project = Workspace(tmp_path, "a" * 32, "ember")
    with project.provision():
        pass
    tool = WriteFile(project)
    for path in (".", "../other", "C:/temp/a", "/absolute", ".env"):
        with pytest.raises(ValidationError):
            tool.prepare({"path": path, "content": "bad"})
    target = tmp_path / "outside"
    target.write_text("keep", encoding="utf8")
    os.link(target, project.root / "linked")
    with pytest.raises(ValueError):
        tool.prepare({"path": "linked", "content": "bad"})
    if os.name == "posix":
        (project.root / "redirect").symlink_to(tmp_path, target_is_directory=True)
        with pytest.raises(ValueError):
            tool.prepare({"path": "redirect/outside", "content": "bad"})
    params: dict[str, object] = {"path": "README.md", "content": "replace"}
    tool.prepare(params)
    tool.approved = True
    with patch("os.replace", side_effect=OSError()) as replace:
        assert (await tool.invoke(params)).error_type == "write_failed"
        assert (await tool.invoke(params)).error_type == "permission_denied"
        replace.assert_called_once()
    assert project.view("README.md")["content"] == EMBER["README.md"]
    assert not list(project.root.glob(".write-*"))
