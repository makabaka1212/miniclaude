"""可信执行服务。单独部署在可访问容器运行时的机器，按会话维护隔离实例。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if __package__:
    from deploy.packages import Denied, Registry
else:
    from packages import Denied, Registry

FRAME = 24 * 1024 * 1024


@dataclass(frozen=True)
class Limits:
    image: str = "miniclaude-sandbox:batch4"
    runtime: str = "runc"
    cpus: float = 1.0
    memory_mb: int = 512
    pids: int = 64
    tmp_mb: int = 32
    work_mb: int = 1024
    seconds: int = 120
    output_bytes: int = 65536

    # 部署参数不接受来自作业正文的覆盖
    def __post_init__(self) -> None:
        values = (self.memory_mb, self.pids, self.tmp_mb, self.work_mb, self.cpus)
        if min(values) <= 0 or not 1 <= self.seconds <= 120 or not 64 <= self.output_bytes <= 65536:
            raise ValueError("invalid sandbox limits")
        if self.runtime not in {"runc", "runsc"} or self.image.startswith("-"):
            raise ValueError("invalid runtime or image")

    # 固定只读根、断网、无卷和非特权身份，命令与快照只走标准输入
    def argv(self, name: str, budget: int | None = None) -> list[str]:
        ceiling = self.work_mb * 1024**2
        if budget is not None:
            if type(budget) is not int or budget < 0:
                raise ValueError
            ceiling = max(1, min(ceiling, budget))
        return [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--name",
            name,
            "--label",
            "mini.claude.instance=" + name,
            "--runtime",
            self.runtime,
            "-i",
            "--network=none",
            "--ipc=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--user=10001:10001",
            "--log-driver=none",
            "--cpus",
            str(self.cpus),
            "--memory",
            f"{self.memory_mb}m",
            "--memory-swap",
            f"{self.memory_mb}m",
            "--pids-limit",
            str(self.pids),
            "--ulimit",
            "nofile=256:256",
            "--ulimit",
            "core=0:0",
            "--tmpfs",
            f"/tmp:size={self.tmp_mb}m,mode=1777,nosuid,nodev,noexec",
            "--tmpfs",
            f"/work:size={ceiling},uid=10001,gid=10001,mode=0700,nosuid,nodev",
            self.image,
        ]


@dataclass
class Worker:
    name: str
    process: asyncio.subprocess.Process
    busy: bool = False


class Broker:
    managed = True

    # 执行服务只从部署方获得容器镜像和资源策略
    def __init__(self, limits: Limits, registry: Registry | None = None) -> None:
        self.limits = limits
        self.registry = registry or Registry()

        self.workers: dict[str, Worker] = {}
        self.lifecycle = asyncio.Lock()

    # 启动附着式容器，等待 PID 1 校验挂载与身份后才报告可用
    async def start(self, key: str, capacity: int, budget: int | None = None) -> dict[str, Any]:
        async with self.lifecycle:
            if key in self.workers or len(self.workers) >= capacity:
                return {"error": "unavailable"}
            if not re.fullmatch("[a-f0-9]{32}", key):
                raise ValueError
            name = "mini-job-" + key
            process = await asyncio.create_subprocess_exec(
                *self.limits.argv(name, budget),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=FRAME,
            )
            self.workers[key] = Worker(name, process)
            assert process.stdout
            async with asyncio.timeout(10):
                if await process.stdout.readline() == b'{"started":true}\n':
                    return {"started": True}
            return {"error": "unavailable"}

    # 调用固定的 Docker 管理命令，不接收访客参数
    async def docker(self, *args: str) -> tuple[int, bytes]:
        process = await asyncio.create_subprocess_exec(
            "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            async with asyncio.timeout(5):
                data, _ = await process.communicate()
            return process.returncode or 0, data
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    # 即使执行服务也曾重启，仍按名称和专用标签查证容器，只通过完整容器编号删除
    async def confirm_stopped(self, name: str) -> bool:
        query = ("ps", "-aq", "--no-trunc", "--filter", "name=^/" + name + "$")
        code, data = await self.docker(*query)
        if code or not data.strip():
            return not code
        identifier = data.strip()
        if not re.fullmatch(rb"[a-f0-9]{64}", identifier):
            return False
        code, managed = await self.docker(*query, "--filter", "label=mini.claude.instance=" + name)
        if code or managed.strip() != identifier:
            return False
        await self.docker("rm", "-f", identifier.decode("ascii"))
        code, data = await self.docker(*query)
        return not code and not data.strip()

    # 正常关闭输入让容器自行退出，必要时强制清理，确认销毁后再删除登记
    async def stop(self, key: str) -> bool:
        if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key):
            return False
        async with self.lifecycle:
            worker = self.workers.get(key)
            if not worker:
                return await self.confirm_stopped("mini-job-" + key)
            proc = worker.process
            if proc.stdin:
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 0.5)
            except TimeoutError:
                if proc.returncode is None:
                    proc.kill()
                await asyncio.wait_for(proc.wait(), 3)
            if not await self.confirm_stopped(worker.name):
                return False
            del self.workers[key]
            return True

    # 只允许已有会话串行执行一条命令，超时与取消时销毁整个容器
    async def execute(self, key: str, job: dict[str, Any]) -> dict[str, Any]:
        if set(job) == {"transfer"} and isinstance(job["transfer"], dict):
            return await self.exchange(key, job, 10)
        if set(job) != {"command", "timeout", "files"} or not isinstance(job["files"], dict):
            raise ValueError
        if not isinstance(job["command"], str) or not 0 < len(job["command"]) <= 4096:
            raise ValueError
        if type(job["timeout"]) is not int or not 1 <= job["timeout"] <= 120:
            raise ValueError
        timeout = min(job["timeout"], self.limits.seconds)
        if key not in self.workers:
            return {"error": "unavailable"}
        started = time.monotonic()
        try:
            package = await self.registry.prepare(job["command"], timeout)
        except Denied:
            return {"error": "source_denied"}
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return {"error": "source_failed"}
        if package:
            timeout -= int(time.monotonic() - started)
            if timeout <= 0:
                return {"error": "source_failed"}
            job = {**job, "package": package}
        return await self.exchange(
            key, {**job, "timeout": timeout, "output_limit": self.limits.output_bytes}, timeout
        )

    # 每实例只发送一个命令帧或文件分片，限制帧长与响应时间
    async def exchange(self, key: str, job: dict[str, Any], timeout: int) -> dict[str, Any]:
        worker = self.workers.get(key)
        if not worker or worker.busy:
            return {"error": "unavailable"}
        body = json.dumps(job).encode() + b"\n"
        if len(body) > FRAME:
            raise ValueError
        worker.busy = True
        process = worker.process
        assert process.stdin and process.stdout
        try:
            async with asyncio.timeout(timeout + 5):
                process.stdin.write(body)
                await process.stdin.drain()
                data = await process.stdout.readline()
                if not data or len(data) > FRAME:
                    return {"error": "unknown"}
                result: dict[str, Any] = json.loads(data)
                return result
        except BaseException:
            await asyncio.shield(self.stop(key))
            raise
        finally:
            worker.busy = False

    # 控制消息仅由 Core 生成，独立调用仍支持执行后立即回收
    async def run(self, job: dict[str, Any]) -> dict[str, Any]:
        if "op" not in job:
            job = job.copy()
            budget = job.pop("budget", None)
            if set(job) != {"command", "timeout", "files"}:
                raise ValueError
            key = secrets.token_hex(16)
            try:
                if not (await self.start(key, 1, budget)).get("started"):
                    return {"error": "unavailable"}
                return await self.execute(key, job)
            finally:
                await self.stop(key)
        request = job.copy()
        key = request.pop("instance", "")
        op = request.pop("op")
        if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key):
            raise ValueError
        if (
            op == "start"
            and set(request) == {"capacity", "budget"}
            and type(request["capacity"]) is int
        ):
            return await self.start(key, request["capacity"], request["budget"])
        if op == "stop" and not request:
            return {"stopped": await self.stop(key)}
        if op == "execute":
            return await self.execute(key, request)
        raise ValueError

    # 一个内部连接绑定一个实例。Core 断开时回收，即使仍有作业在途
    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        key = None
        tasks: list[asyncio.Task[Any]] = []
        try:
            async with asyncio.timeout(5):
                line = await reader.readline()
            while line:
                job = json.loads(line)
                if not isinstance(job, dict):
                    return
                op = job.get("op")
                if key is not None and (
                    job.get("instance") != key or op not in {"execute", "stop"}
                ):
                    return
                if key is None and op == "start":
                    if not isinstance(job.get("instance"), str) or not re.fullmatch(
                        "[a-f0-9]{32}", job["instance"]
                    ):
                        return
                    key = job["instance"]
                elif key is None and op not in {None, "stop"}:
                    return
                task = asyncio.create_task(self.run(job))
                incoming = asyncio.create_task(reader.readline())
                tasks = [task, incoming]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if incoming.done():
                    return
                result = task.result()
                writer.write(json.dumps(result).encode() + b"\n")
                await writer.drain()
                if not key or result.get("stopped"):
                    return
                line = await incoming
        except (OSError, TimeoutError, ValueError, TypeError, KeyError):
            return
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()
            if key and key in self.workers:
                await self.stop(key)


# 生产只监听指定的 Unix 套接字，可由 Core 所在组连接
async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", type=Path, required=True)
    for key, value in vars(Limits()).items():
        parser.add_argument("--" + key.replace("_", "-"), type=type(value), default=value)
    args = vars(parser.parse_args())
    path = args.pop("socket")
    broker = Broker(Limits(**args))
    if os.name != "posix":
        raise SystemExit("sandbox service requires Linux")
    server = await asyncio.start_unix_server(broker.serve, path, limit=FRAME)
    path.chmod(0o660)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
