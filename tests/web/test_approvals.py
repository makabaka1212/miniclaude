from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from mini_claude.core.bus.envelope import HandlerError
from mini_claude.web.core import DemoCore
from mini_claude.web.model import mock_model


# 用模拟模型触发真实工具，等待配置检查进入审批
async def submit(core: DemoCore, base: dict[str, str], number: int) -> str:
    result = await core.dispatch(
        dict(base, op="submit", message={"client_msg_id": str(number), "content": "核对配置"})
    )
    return str(result["run_id"])


# 等待引擎自行完成，防止错误的再次询问挂住测试
async def complete(core: DemoCore, rid: str) -> list[dict[str, Any]]:
    if task := core.tasks.get(rid):
        await asyncio.wait_for(task, 4)
    return core.store.batch(rid, 0)


@pytest.mark.parametrize("decision", ["allow_once", "always_allow", "deny_once", "always_deny"])
# 功能：四个选择中仅始终决定按会话和工具跨运行保留，刷新与重启后仍然生效
# 设计：双标签同时提交相反决定，第二轮验证继承范围，再新建会话要求独立审批
async def test_session_decisions(tmp_path: Path, decision: str) -> None:
    core = DemoCore(tmp_path, "key", runtime=mock_model(0))
    token = core.store.guest()
    owner = core.store.owner(token)
    sid = core.store.create(owner)
    base = {"key": "key", "token": token, "sid": sid}
    try:
        rid = await submit(core, base, 1)
        pending = (await core.dispatch(dict(base, op="watch", rid=rid)))["pending"]
        assert pending["tool"] == "check_project" and pending["path"] == "pyproject.toml"
        request = dict(base, op="approve", rid=rid, aid=pending["aid"])
        other = "deny_once" if "allow" in decision else "allow_once"
        results = await asyncio.gather(
            *(
                core.dispatch(dict(request, approval={"decision": choice}))
                for choice in (decision, other)
            ),
            return_exceptions=True,
        )
        assert results[0] == {"ok": True}
        assert isinstance(results[1], HandlerError) and "APPROVAL_EXPIRED" in str(results[1])
        events = await complete(core, rid)
        assert [e["data"]["decision"] for e in events if "decision" in e["data"]] == [decision]
        assert (await core.dispatch(dict(base, op="history")))["pending"] is None
    finally:
        await core.close()
    core = DemoCore(tmp_path, "key", runtime=mock_model(0))
    try:
        assert core.store.rule(sid, "read_file") is None
        second = await submit(core, base, 2)
        if decision.startswith("always"):
            events = await complete(core, second)
            assert not any(e["type"] == "permission.requested" for e in events)
            assert any(
                e["data"].get("decision") == decision.replace("always", "session") for e in events
            )
            assert any(
                e["type"] == "tool.call_finished" and e["data"].get("tool_name") == "read_file"
                for e in events
            )
        else:
            item = (await core.dispatch(dict(base, op="watch", rid=second)))["pending"]
            await core.dispatch(
                dict(base, op="approve", rid=second, aid=item["aid"], approval={"decision": other})
            )
            await complete(core, second)
        another = core.store.create(owner)
        third = await submit(core, {**base, "sid": another}, 3)
        assert (await core.dispatch(dict(base, op="watch", rid=third)))["pending"]
    finally:
        await core.close()


# 功能：断线期间倒计时继续，截止时拒绝本次且不保存迟到的始终决定
# 设计：注入可控时间源，分别在第 20、30、60 秒恢复快照及提交审批
async def test_deadline(tmp_path: Path) -> None:
    now = 1000.0
    core = DemoCore(tmp_path, "key", runtime=mock_model(0), clock=lambda: now)
    token = core.store.guest()
    sid = core.store.create(core.store.owner(token))
    base = {"key": "key", "token": token, "sid": sid}
    try:
        rid = await submit(core, base, 1)
        request = dict(base, op="watch", rid=rid)
        pending = (await core.dispatch(request))["pending"]
        assert pending["expires"] == 1060
        now += 20
        assert (await core.dispatch(dict(base, op="history")))["pending"] == pending
        now += 10
        reconnect = await core.dispatch(request)
        assert reconnect["pending"]["expires"] - reconnect["server_time"] == 30
        now += 30
        with pytest.raises(HandlerError, match="APPROVAL_EXPIRED"):
            await core.dispatch(
                dict(
                    base,
                    op="approve",
                    rid=rid,
                    aid=pending["aid"],
                    approval={"decision": "always_deny"},
                )
            )
        events = await complete(core, rid)
        assert any(e["data"].get("decision") == "timeout" for e in events)
        assert core.store.rule(sid, "check_project") is None
        assert (await core.dispatch(request))["pending"] is None
    finally:
        await core.close()
