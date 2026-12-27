from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from mini_claude.core.bus.events import LlmTokenEvent, SessionCreatedEvent
from mini_claude.core.config import MiniConfig
from mini_claude.core.events.bus import EventBus
from mini_claude.core.events.writer import EventWriter
from mini_claude.core.llm.types import LlmResponse
from mini_claude.core.runner import AgentRunner
from mini_claude.core.session import SessionManager, SessionStore
from mini_claude.core.task.manager import TaskManager


# 用可辨认的运行标记构造模拟流式事件
def token(run: str, text: str) -> LlmTokenEvent:
    return LlmTokenEvent(run_id=run, token=text, ts="test")


# 功能：同一回调的两次注册可独立释放，发布期间的变更只影响下次发布
# 设计：第一条回调在迭代中连续两次移除第二个，快照仍须执行本次的第二个回调
async def test_unsubscribe_during_publish() -> None:
    bus = EventBus()
    seen = []

    # 在回调内部测试重复退订
    async def handler(event: BaseModel) -> None:
        seen.append(event)
        off()
        off()

    first = bus.subscribe(handler)
    off = bus.subscribe(handler)
    await bus.publish(token("A", "first"))
    await bus.publish(token("B", "next"))
    assert len(seen) == 3
    first()
    assert bus.subscriber_count == 0


# 功能：并行写入时隔离运行，屏蔽无归属的事件并保留全局订阅
# 设计：交错发送 A1、B1、无归属事件和 A2，比较实际落盘数据与全局计数
async def test_scoped_writers(tmp_path: Path) -> None:
    bus = EventBus()
    all_events = []

    # 记录全局监听结果
    async def collect(event: BaseModel) -> None:
        all_events.append(event)

    bus.subscribe(collect)
    async with EventWriter(tmp_path / "A") as a, EventWriter(tmp_path / "B") as b:
        a.subscribe(bus, run_id="A")
        b.subscribe(bus, run_id="B")
        await bus.publish(token("A", "A1"))
        await bus.publish(token("B", "B1"))
        await bus.publish(SessionCreatedEvent(session_id="S", mode="chat", ts="test"))
        await bus.publish(token("A", "A2"))
    for rid, expected in (("A", ["A1", "A2"]), ("B", ["B1"])):
        lines = (tmp_path / rid).read_text(encoding="utf-8").splitlines()
        assert [json.loads(line)["token"] for line in lines] == expected
    assert len(all_events) == 4
    assert bus.subscriber_count == 1


# 功能：两个真实会话共享事件总线时，日志、临时回调和历史均只出现本轮数据
# 设计：两次屏障强制两个记录器在两个 token 发布期间均处于打开状态，排除时序偶然性
async def test_concurrent_sessions(tmp_path: Path) -> None:
    bus = EventBus()
    gate = asyncio.Barrier(2)
    captured: list[list[str]] = []

    class Provider:
        # 强制两个模型请求交错
        async def chat(self, *, run_id: str, bus: EventBus, **kwargs: Any) -> LlmResponse:
            await gate.wait()
            await bus.publish(token(run_id, run_id))
            await gate.wait()
            return LlmResponse(stop_reason="end_turn", text=run_id)

    # 每个运行独享一个额外回调
    def factory() -> AgentRunner:
        events: list[str] = []
        captured.append(events)

        # 记录包括缺少归属的事件
        async def collect(event: BaseModel) -> None:
            events.append(getattr(event, "run_id", ""))

        return AgentRunner(MiniConfig(), bus=bus, provider=Provider(), extra_handlers=[collect])

    store = SessionStore(tmp_path)
    manager = SessionManager(store, factory, bus)
    sessions = {rid: await manager.create("chat") for rid in ("A", "B")}
    async with asyncio.timeout(5):
        await asyncio.gather(
            *(manager.send_message(s.id, f"ask-{rid}", run_id=rid) for rid, s in sessions.items())
        )
    for rid, session in sessions.items():
        log = store.runs_dir(session.id) / rid / "events.jsonl"
        events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        assert {e["run_id"] for e in events} == {rid}
        assert [e["token"] for e in events if e["type"] == "llm.token"] == [rid]
        history = await manager.get_history(session.id)
        assert history[0]["content"] == f"ask-{rid}"
        assert history[-1]["content"][0]["text"] == rid
    assert sorted(sorted(set(group)) for group in captured) == [["A"], ["B"]]
    assert bus.subscriber_count == 0


# 功能：取消和启动事件处理异常都不会泄漏本轮订阅
# 设计：在回调抛出异常或阻塞模型时取消真实任务，验证上下文清理覆盖提前退出
@pytest.mark.parametrize("cancel", [True, False])
async def test_aborted_runner_cleanup(tmp_path: Path, cancel: bool) -> None:
    bus = EventBus()
    started = asyncio.Event()

    class Block:
        # 模拟等待网络的 Provider
        async def chat(self, **kwargs: Any) -> LlmResponse:
            started.set()
            await asyncio.Future()
            raise AssertionError

    # 在启动事件处模拟处理失败
    async def observe(event: BaseModel) -> None:
        if not cancel:
            raise RuntimeError("test")

    runner = AgentRunner(
        MiniConfig(), bus=bus, provider=Block(), runs_dir=tmp_path, extra_handlers=[observe]
    )
    task = asyncio.create_task(runner.run("demo"))
    if cancel:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await task
    assert bus.subscriber_count == 0


# 功能：显式空工具白名单拒绝所有工具，省略时保留本地默认值
# 设计：同时检查模型工具定义和按名称查找，防止隐藏定义后仍可以执行
def test_empty_allowlist(tmp_path: Path) -> None:
    runner = AgentRunner(MiniConfig())
    manager = TaskManager(tmp_path)
    empty = runner._build_registry(manager, tool_whitelist=[])
    assert empty.tool_schemas() == []
    assert empty.get("bash") is None
    assert runner._build_registry(manager).get("bash") is not None
