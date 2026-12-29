from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from deploy.sandbox_service import Broker, Limits
from tests.web.test_sandbox import docker, running
from tests.web.test_write import OneOperation, decide, pending, start

from mini_claude.web.core import DemoCore
from mini_claude.web.lifecycle import SandboxPool
from mini_claude.web.model import RuntimeModel
from mini_claude.web.sandbox import SandboxClient


class Fleet:
    # 跟踪底层真实占位，允许在停止与启动之间插入并发请求
    def __init__(self) -> None:
        self.live: set[str] = set()
        self.stops: list[str] = []
        self.stopping = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()
        self.fail = False
        self.peak = 0

    # 除非确认停止成功，否则底层实例不消失
    async def run(self, job: dict[str, Any]) -> dict[str, Any]:
        key = job["instance"]
        if job["op"] == "start":
            self.live.add(key)
            self.peak = max(self.peak, len(self.live))
            assert len(self.live) <= job["capacity"]
            return {"started": True}
        assert key in self.live
        if job["op"] == "stop":
            self.stopping.set()
            await self.resume.wait()
            if not self.fail:
                self.live.remove(key)
                self.stops.append(key)
            return {"stopped": not self.fail}
        return {"exit_code": 0, "id": key}


# 功能：实例按轮次保护，闲满十分钟自动停止，重入重置截止时间
# 设计：可控时钟跳过审批等待和九分五十九秒的临界点，检查期间不可抢占
async def test_pin_and_expiry() -> None:
    fleet = Fleet()
    now = 0.0
    pool = SandboxPool(fleet, 1, clock=lambda: now)
    pool.pin("A")
    assert not fleet.live
    old = await pool.execute("A", {})
    now = 1000
    await pool.reap()
    assert (await pool.execute("B", {}))["error"] == "unavailable"
    pool.release("A")
    now += 599
    await pool.reap()
    assert pool.status("A") == "idle"
    pool.pin("A")
    now += 10
    await pool.reap()
    assert await pool.execute("A", {}) == old
    pool.release("A")
    now += 600
    await pool.reap()
    assert not fleet.live and pool.status("A") == "stopped"
    await pool.close()


# 功能：停止失败不超配，容量大于一时优先淘汰空闲最久的实例
# 设计：模拟同一受限执行服务，核对先回收后启动与在途停止的容量统计
@pytest.mark.parametrize("capacity", [1, 2])
async def test_capacity(capacity: int) -> None:
    fleet = Fleet()
    now = 0.0
    pool = SandboxPool(fleet, capacity, clock=lambda: now)
    for sid in "AB"[:capacity]:
        pool.pin(sid)
        await pool.execute(sid, {})
        pool.release(sid)
        now += 120
    first = pool.instances["A"].key
    pool.pin("C")
    if capacity == 1:
        fleet.fail = True
        assert (await pool.execute("C", {}))["error"] == "unavailable"
        assert pool.status("A") == "stop_failed" and len(fleet.live) == 1
        fleet.fail = False
    await pool.execute("C", {})
    assert fleet.stops == [first] and fleet.peak == capacity
    pool.release("C")
    await pool.close()
    assert not fleet.live


# 功能：回收中重入等待原实例停止，真实定时器也能在到期时唤醒回收
# 设计：暂停底层停止操作后发起相同会话的命令，确认没有产生实例重叠
async def test_reenter_during_stop() -> None:
    fleet = Fleet()
    pool = SandboxPool(fleet, 1, idle_seconds=0.03)
    pool.pin("A")
    old = await pool.execute("A", {})
    fleet.resume.clear()
    pool.release("A")
    await asyncio.wait_for(fleet.stopping.wait(), 2)
    assert pool.status("A") == "stopping"
    pool.pin("A")
    future = asyncio.create_task(pool.execute("A", {}))
    await asyncio.sleep(0.01)
    assert not future.done()
    fleet.resume.set()
    assert (await future) != old and fleet.peak == 1
    await pool.close()


@docker
# 功能：同一内部连接可连续执行已绑定的作业，Core 意外断开时自动释放实例
# 设计：Windows 仅替换 Unix 连接入口，测试真实协议和容器服务从启动到断线清理
async def test_persistent_transport() -> None:
    from deploy.sandbox_service import FRAME

    broker = Broker(Limits())
    client = SandboxClient("test")
    server = await asyncio.start_server(broker.serve, "127.0.0.1", 0, limit=FRAME)
    async with server:
        pair = await asyncio.open_connection(*server.sockets[0].getsockname(), limit=FRAME)
        with (
            patch("mini_claude.web.sandbox.sys"),
            patch.object(
                asyncio, "open_unix_connection", new=AsyncMock(return_value=pair), create=True
            ) as connect,
        ):
            token = "c" * 32
            try:
                assert (
                    await client.run(dict(op="start", instance=token, capacity=1, budget=65536))
                )["started"]
                for value in ("first", "again"):
                    result = await client.run(
                        dict(
                            op="execute",
                            instance=token,
                            files={},
                            command="echo " + value,
                            timeout=5,
                        )
                    )
                    assert result["output"] == value + "\n"
                assert connect.await_count == 1
            finally:
                pair[1].close()
                await pair[1].wait_closed()
            async with asyncio.timeout(10):
                while broker.workers:
                    await asyncio.sleep(0.05)


@docker
# 功能：验证完整会话在等待审批时保护容器、同会话复用与不同会话提前回收
# 设计：用真实容器名核验先停后启，检查只读操作、持久文件和审批规则不受影响
async def test_docker_reuse(tmp_path: Path) -> None:
    op = OneOperation("bash", {"command": "echo demo > keep"})
    now = 1000.0
    broker = Broker(Limits())
    core = DemoCore(
        tmp_path,
        "key",
        runtime=RuntimeModel(op, "test", "mock"),
        executor=broker,
        clock=lambda: now,
    )
    token = core.store.guest()
    owner = core.store.owner(token)
    a, b = (dict(key="key", token=token, sid=core.store.create(owner, "blank")) for _ in range(2))
    assert core.pool
    try:
        assert (await core.dispatch(dict(a, op="sandbox")))["state"] == "stopped"
        await core.dispatch(dict(a, op="files"))
        await core.dispatch(dict(a, op="history"))
        assert not broker.workers
        rid = await start(core, a, "one")
        await decide(core, a, rid, (await pending(core, a, rid))["aid"], "allow_once")
        await core.tasks[rid]
        first = next(iter(broker.workers.values())).name
        assert await running(first)
        assert (await core.dispatch(dict(a, op="sandbox")))["state"] == "idle"
        now += 570
        rid = await start(core, a, "two")
        card = await pending(core, a, rid)
        now += 40
        await core.pool.reap()
        assert await running(first)
        await decide(core, a, rid, card["aid"], "always_allow")
        await core.tasks[rid]
        assert next(iter(broker.workers.values())).name == first
        now += 120
        rid = await start(core, b, "three")
        await decide(core, b, rid, (await pending(core, b, rid))["aid"], "allow_once")
        await core.tasks[rid]
        assert not await running(first) and len(broker.workers) == 1
        assert core.store.rule(a["sid"], "bash") == "always_allow"
        assert (await core.dispatch(dict(a, op="files", path="keep")))["content"] == "demo\n"
        updated = core.store.sessions(owner)
        now += 600
        await core.pool.reap()
        assert not broker.workers and core.store.sessions(owner) == updated
    finally:
        await core.close()
