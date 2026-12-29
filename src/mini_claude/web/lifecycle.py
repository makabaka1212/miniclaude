from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol


class Executor(Protocol):
    # 服务端注入执行接口，浏览器和模型不能选择实现
    async def run(self, job: dict[str, Any]) -> dict[str, Any]: ...


@dataclass
class Instance:
    key: str
    budget: int = 0
    state: str = "starting"
    idle_since: float | None = None
    alarm: asyncio.Task[None] | None = None


class SandboxPool:
    # 实例与运行分开计数，容量沿用本进程的全局运行上限
    def __init__(
        self,
        backend: Executor,
        capacity: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        idle_seconds: float = 600,
        track: Callable[[str, str, bool], None] | None = None,
    ):
        if capacity < 1 or idle_seconds <= 0:
            raise ValueError("invalid pool settings")
        self.backend = backend
        self.capacity = capacity
        self.clock = clock
        self.idle_seconds = idle_seconds
        self.track = track
        self.instances: dict[str, Instance] = {}
        self.active: set[str] = set()
        self.lock = asyncio.Lock()

    # 查询不会启动或延长沙箱寿命
    def status(self, sid: str) -> str:
        item = self.instances.get(sid)
        return item.state if item else "stopped"

    # 只撤销等待中的计时器，不在底层停止过程中取消回收
    def disarm(self, item: Instance) -> None:
        if item.alarm and item.alarm is not asyncio.current_task():
            item.alarm.cancel()
        item.alarm = None
        item.idle_since = None

    # 从接收新任务开始保护已有实例，覆盖模型调用及审批等待
    def pin(self, sid: str) -> None:
        self.active.add(sid)
        if (item := self.instances.get(sid)) and item.state == "idle":
            self.disarm(item)
            item.state = "ready"

    # 终态提交后立即释放任务占用，实例单独计时
    def release(self, sid: str) -> None:
        self.active.discard(sid)
        if (item := self.instances.get(sid)) and item.state in {"ready", "stop_failed"}:
            self.disarm(item)
            if item.state == "ready":
                item.state = "idle"
            item.idle_since = self.clock()
            item.alarm = asyncio.create_task(self.wait_idle(sid, item))

    # 到时后在锁内复核身份、任务和时间，旧计时器不能误停新实例
    async def wait_idle(self, sid: str, item: Instance) -> None:
        while item.idle_since is not None and item.alarm is asyncio.current_task():
            await asyncio.sleep(max(0.001, item.idle_since + self.idle_seconds - self.clock()))
            async with self.lock:
                if self.instances.get(sid) is not item or sid in self.active:
                    return
                if item.alarm is asyncio.current_task():
                    await self.reap_locked()

    # 通过可控时钟触发与生产计时器相同的回收检查
    async def reap(self) -> None:
        async with self.lock:
            await self.reap_locked()

    # 仅回收连续空闲的实例，停止失败保留名额并安排重试
    async def reap_locked(self) -> None:
        for sid, item in list(self.instances.items()):
            if (
                sid not in self.active
                and item.idle_since is not None
                and self.clock() - item.idle_since >= self.idle_seconds
            ):
                await self.stop_locked(sid, item)

    # 只有执行服务确认销毁后才归还实例容量
    async def stop_locked(self, sid: str, item: Instance) -> bool:
        self.disarm(item)
        item.state = "stopping"
        try:
            async with asyncio.timeout(15):
                response = await self.backend.run({"op": "stop", "instance": item.key})
            if response.get("stopped") is True:
                if self.track:
                    self.track(sid, item.key, False)
                del self.instances[sid]
                return True
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            if sid in self.instances:
                item.state = "stop_failed"
                if sid not in self.active:
                    self.release(sid)
        return False

    # 启停串行化，命令执行不占管理锁，其他会话可并行执行
    async def acquire(self, sid: str, budget: int) -> Instance | None:
        async with self.lock:
            current = self.instances.get(sid)
            if current and (
                current.state == "stop_failed"
                or (current.state == "ready" and current.budget != budget)
            ):
                if not await self.stop_locked(sid, current):
                    return None
                current = None
            if current:
                return current if current.state == "ready" else None
            if len(self.instances) >= self.capacity:
                candidates = [
                    (item.idle_since, key)
                    for key, item in self.instances.items()
                    if key not in self.active and item.idle_since is not None
                ]
                if not candidates:
                    return None
                _, victim = min(candidates)
                if not await self.stop_locked(victim, self.instances[victim]):
                    return None
            item = Instance(secrets.token_hex(16), budget)
            if self.track:
                self.track(sid, item.key, True)
            self.instances[sid] = item
            try:
                reply = await self.backend.run(
                    {
                        "op": "start",
                        "instance": item.key,
                        "capacity": self.capacity,
                        "budget": budget,
                    }
                )
                if reply.get("started") is True:
                    item.state = "ready"
                    return item
            finally:
                if item.state == "starting":
                    await self.stop_locked(sid, item)
            return None

    # 运行中的通信异常不重发请求，销毁执行结果不确定的实例
    async def execute(self, sid: str, job: dict[str, Any]) -> dict[str, Any]:
        job = job.copy()
        item = await self.acquire(sid, job.pop("budget", 1024**3))
        if not item:
            return {"error": "unavailable"}
        item.state = "running"
        healthy = False
        try:
            response = await self.backend.run({**job, "op": "execute", "instance": item.key})
            healthy = (
                "exit_code" in response
                or response.get("ok") is True
                or response.get("error")
                in {
                    "source_denied",
                    "source_failed",
                }
            )
            return response
        finally:
            if healthy:
                item.state = "ready"
            else:
                async with self.lock:
                    await self.stop_locked(sid, item)

    # 将调用绑定到服务端核验过的会话
    def bind(self, sid: str) -> BoundExecutor:
        return BoundExecutor(self, sid)

    # 过期清理与启动、抢占共用管理锁，运行中或销毁未确认时保留磁盘数据
    async def retire(self, sid: str) -> bool:
        async with self.lock:
            if sid in self.active:
                return False
            item = self.instances.get(sid)
            return item is None or await self.stop_locked(sid, item)

    # Core 退出时等待现有回收完成并停止全部实例
    async def close(self) -> None:
        async with self.lock:
            for sid, item in list(self.instances.items()):
                await self.stop_locked(sid, item)
                self.disarm(item)


@dataclass
class BoundExecutor:
    pool: SandboxPool
    sid: str

    # 工具层不能指定容器名称或覆盖会话
    async def run(self, job: dict[str, Any]) -> dict[str, Any]:
        return await self.pool.execute(self.sid, job)
