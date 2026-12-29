from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from deploy.sandbox_service import Broker, Limits
from tests.web.test_sandbox import docker
from tests.web.test_write import decide, start

from mini_claude.web.core import DemoCore
from mini_claude.web.model import mock_model
from mini_claude.web.node_demo import ARTIFACT, BUILD, INSTALL, NODE, TEST, evidence


# 功能：旧产物、无断言的空测试与未确认的输出不算本轮通过
# 设计：退出码均为零，分别改变产物大小、输出与完整性
def test_node_evidence() -> None:
    result = dict(exit_code=0, truncated=False, output="dist/index.html · 304 bytes\n")
    for name in (TEST, BUILD):
        assert evidence(name, result, None)["status"] == "unverified"
    assert evidence(BUILD, result, 302)["status"] == "unverified"
    assert evidence(BUILD, {**result, "truncated": True}, 304)["status"] == "unverified"
    assert evidence("echo demo", result, 304) is None


@docker
@pytest.mark.skipif(os.getenv("MINI_TEST_REGISTRY") != "1", reason="从受控 npm 制品安装项目依赖")
# 功能：真实验证两项独立结论、失败证据、拒绝、产物、会话隔离与停机后离线复测
# 设计：同一项目仅下载一次，依次修改断言和构建输入，排除旧成功记录干扰
async def test_node_workflow(tmp_path: Path) -> None:
    broker = Broker(Limits())
    core = DemoCore(tmp_path, "key", runtime=mock_model(0), executor=broker)
    token = core.store.guest()
    owner = core.store.owner(token)
    sid = core.store.create(owner, "node")
    base = dict(key="key", token=token, sid=sid)
    project = core.store.check_session(owner, sid)
    other = core.store.check_session(owner, core.store.create(owner, "node"))
    assert core.pool

    # 核对完整审批并等待持久化终态，按本次回执查找结果
    async def run(key: str, deny: str = ""):
        rid = await start(core, base, key)
        task = core.tasks[rid]
        commands = []
        async with asyncio.timeout(50):
            while not task.done():
                if item := core.current_approval(rid):
                    command = item.public()["command"]
                    commands.append(command)
                    await decide(
                        core, base, rid, item.aid, "deny_once" if command == deny else "allow_once"
                    )
                await asyncio.sleep(0.02)
            await task
        data = [e["data"] for e in core.store.batch(rid, 0)]
        return (
            commands,
            [d for d in data if d.get("node_check")],
            core.store.history(owner, sid)[-1]["answer"],
        )

    try:
        commands, steps, answer = await run("initial")
        assert commands == [INSTALL, TEST, BUILD], (commands, answer)
        assert [d["node_check"]["status"] for d in steps] == ["passed", "passed"], steps
        assert all(d["elapsed_ms"] > 0 and d["exit_code"] == 0 and d["result"] for d in steps)
        assert "剩余 7 个名额" in project.view(ARTIFACT)["content"]
        assert ARTIFACT in steps[1]["changed"]
        assert not (other.root / "dist").exists() and not (other.root / "node_modules").exists()
        await core.pool.close()
        test = "test/seats.test.cjs"
        (project.root / test).write_text(NODE[test].replace("17), 7", "17), 8"), encoding="utf8")
        commands, steps, answer = await run("bad-test")
        assert commands == [TEST, BUILD]
        assert [d["exit_code"] for d in steps] == [1, 0], steps
        assert "单元测试失败" in answer and "静态构建通过" in answer
        (project.root / test).write_text(NODE[test], encoding="utf8")
        (project.root / "event.json").write_text("{}")
        commands, steps, answer = await run("bad-build")
        assert [d["exit_code"] for d in steps] == [0, 1], steps
        assert "单元测试通过" in answer and "静态构建失败" in answer
        assert "剩余 7 个名额" in project.view(ARTIFACT)["content"]
        commands, steps, answer = await run("skip", TEST)
        assert commands == [TEST] and not steps and answer.count("未验证") == 2
    finally:
        await core.close()
