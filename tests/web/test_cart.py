from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from deploy.sandbox_service import Broker, Limits
from tests.web.test_sandbox import docker
from tests.web.test_write import decide, pending, start

from mini_claude.web.cart import ASSERTION, CART, COMMAND, TEST_PATH, check_cart
from mini_claude.web.core import DemoCore
from mini_claude.web.model import mock_model
from mini_claude.web.sandbox import snapshot
from mini_claude.web.store import DemoStore
from mini_claude.web.workspace import Workspace


@pytest.mark.parametrize("prefix", ["E       ", "E       AssertionError: "])
# 功能：识别 pytest 两种失败断言格式里的实得金额和预期金额
# 设计：同一段原测试源码配两种错误行前缀，排除误匹配源码的可能
def test_assertion_detail(prefix: str) -> None:
    match = ASSERTION.search(
        "> assert total_cents(BASKET, 15) == 1700\n" + prefix + "assert -1000 == 1700"
    )
    assert match and match.groups() == ("-1000", "1700")


# 功能：只有原项目的完整测试回执可以显示通过
# 设计：即使输出文本显示成功，也拒绝被替换的测试、其他命令、截断和执行中修改
def test_cart_evidence(tmp_path: Path) -> None:
    project = Workspace(tmp_path, "b" * 32, "cart")
    with project.provision():
        files = snapshot(project)
        result = dict(
            output="3 passed in 0.01s\n", timeout=False, truncated=False, exit_code=0, changed=[]
        )
        assert not check_cart("echo OK", files, result)
        for changed in (
            dict(truncated=True),
            dict(timeout=True),
            dict(changed=[TEST_PATH]),
            dict(exit_code=1),
            dict(output=""),
        ):
            assert check_cart(COMMAND, files, {**result, **changed}) == "unverified"
        files[TEST_PATH] = ""
        assert check_cart(COMMAND, files, result) == "unverified"


# 功能：隔离服务未配置时不生成测试通过或已修复结论
# 设计：真正走一轮模拟模型和授权流程，确认无文件副作用及第二次申请
async def test_missing_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MINI_SANDBOX_SOCKET", raising=False)
    core = DemoCore(tmp_path, "key", runtime=mock_model(0))
    token = core.store.guest()
    owner = core.store.owner(token)
    sid = core.store.create(owner, "cart")
    base = dict(key="key", token=token, sid=sid)
    try:
        rid = await start(core, base, "unavailable")
        card = await pending(core, base, rid)
        await decide(core, base, rid, card["aid"], "allow_once")
        await asyncio.wait_for(core.tasks[rid], 5)
        assert "未修改" in core.store.history(owner, sid)[0]["answer"]
        assert core.store.check_session(owner, sid).view("cart.py")["content"] == CART["cart.py"]
        assert [
            e["data"]["error_class"]
            for e in core.store.batch(rid, 0)
            if e["type"] == "tool.call_failed"
        ] == ["unavailable"]
    finally:
        await core.close()


@docker
@pytest.mark.parametrize("deny", ["write", "retest", None])
# 功能：真实复现购物车错误，检查拒绝分支、复测、追问与重新打开后的项目证据
# 设计：模拟模型只负责提案，依据独立容器的退出码、断言和原测试内容验证，不按步骤号取结果
async def test_cart_repair(tmp_path: Path, deny: str | None) -> None:
    core = DemoCore(tmp_path, "key", runtime=mock_model(0), executor=Broker(Limits()))
    token = core.store.guest()
    owner = core.store.owner(token)
    sid = core.store.create(owner, "cart")
    base = dict(key="key", token=token, sid=sid)
    project = core.store.check_session(owner, sid)
    try:
        rid = await start(core, base, "repair")
        task = core.tasks[rid]
        commands = []
        async with asyncio.timeout(30):
            while not task.done():
                item = core.current_approval(rid)
                if not item:
                    await asyncio.sleep(0.02)
                    continue
                card = item.public()
                if card["tool"] == "bash":
                    action = "first" if not commands else "retest"
                    commands.append(card["command"])
                    assert commands[-1] == COMMAND
                else:
                    assert card["tool"] == "write_file" and card["path"] == "cart.py"
                    assert "-    discount = subtotal * percent // 10\n" in card["diff"]
                    assert "+    discount = subtotal * percent // 100\n" in card["diff"]
                    action = "write"
                await decide(
                    core, base, rid, card["aid"], "deny_once" if deny == action else "allow_once"
                )
                await asyncio.sleep(0.01)
            await task
        answer = core.store.history(owner, sid)[0]["answer"]
        events = core.store.batch(rid, 0)
        assert (
            sum(
                e["type"] == "permission.requested" and e["data"]["tool"] == "write_file"
                for e in events
            )
            == 1
        )
        results = [e["data"] for e in events if "exit_code" in e["data"]]
        assert results and results[0]["exit_code"] == 1
        assert "assert -1000 == 1700" in results[0]["result"]
        assert "1 failed, 2 passed" in results[0]["result"]
        assert project.view(TEST_PATH)["content"] == CART[TEST_PATH]
        assert (project.view("cart.py")["content"] == CART["cart.py"]) == (deny == "write")
        if deny is not None:
            assert len(results) == 1 and "全部通过" not in answer
            assert ("未修改" if deny == "write" else "未验证") in answer
            assert len(commands) == (1 if deny == "write" else 2)
            return
        assert commands == [COMMAND, COMMAND]
        assert len(results) == 2 and results[-1]["exit_code"] == 0
        assert "3 passed" in results[-1]["result"] and "3 项全部通过" in answer
        assert all(r["elapsed_ms"] > 0 and r["changed"] == [] for r in results)
        follow = await core.dispatch(
            dict(base, op="submit", message=dict(content="为什么这样修复？", client_msg_id="why"))
        )
        await asyncio.wait_for(core.tasks[follow["run_id"]], 5)
        history = core.store.history(owner, sid)
        assert "1700" in history[1]["answer"] and "复测退出码 0" in history[1]["answer"]
        assert "2000 分" in history[1]["answer"] and "300 分" in history[1]["answer"]
        assert not any(
            e["type"] == "tool.call_started" for e in core.store.batch(follow["run_id"], 0)
        )
        new = core.store.create(owner, "cart")
        assert core.store.check_session(owner, new).view("cart.py")["content"] == CART["cart.py"]
        other = {**base, "sid": new}
        again = await start(core, other, "repeat")
        first = await pending(core, other, again)
        await decide(core, other, again, first["aid"], "allow_once")
        write = await pending(core, other, again)
        assert write["tool"] == "write_file"
        await decide(core, other, again, write["aid"], "deny_once")
        await core.tasks[again]
        assert any(e["data"].get("exit_code") == 1 for e in core.store.batch(again, 0))
    finally:
        await core.close()
    reopened = DemoStore(tmp_path)
    try:
        assert reopened.history(owner, sid) == history
        assert reopened.batch(rid, 0) == events
        assert "// 100" in reopened.check_session(owner, sid).view("cart.py")["content"]
    finally:
        reopened.db.close()
