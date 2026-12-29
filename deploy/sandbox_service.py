"""可信执行服务。单独部署在可访问容器运行时的机器，Core 只能提交单次作业。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FRAME = 6 * 1024 * 1024


@dataclass(frozen=True)
class Limits:
    image: str = "miniclaude-sandbox:batch3"
    runtime: str = "runc"
    cpus: float = 1.0
    memory_mb: int = 512
    pids: int = 64
    tmp_mb: int = 32
    work_mb: int = 32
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
    def argv(self, name: str) -> list[str]:
        return [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--name",
            name,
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
            f"/work:size={self.work_mb}m,uid=10001,gid=10001,mode=0700,nosuid,nodev",
            self.image,
        ]


class Broker:
    # 执行服务只从部署方获得容器镜像和资源策略
    def __init__(self, limits: Limits) -> None:
        self.limits = limits

    # 清理只针对服务端生成的一次性容器名称
    async def stop(self, name: str, process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            process.kill()
        await process.wait()
        cleanup = await asyncio.create_subprocess_exec(
            "docker",
            "rm",
            "-f",
            name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(cleanup.wait(), 8)
        except TimeoutError:
            cleanup.kill()
            await cleanup.wait()

    # 每次请求最多发起一次容器执行，启动或通信失败不在宿主执行、不重试
    async def run(self, job: dict[str, Any]) -> dict[str, Any]:
        if set(job) != {"command", "files", "timeout"} or not isinstance(job["files"], dict):
            raise ValueError
        if not isinstance(job["command"], str) or not 0 < len(job["command"]) <= 4096:
            raise ValueError
        if type(job["timeout"]) is not int or not 1 <= job["timeout"] <= 120:
            raise ValueError
        timeout = min(job["timeout"], self.limits.seconds)
        body = json.dumps(
            {**job, "timeout": timeout, "output_limit": self.limits.output_bytes}
        ).encode()
        if len(body) > FRAME:
            raise ValueError
        name = "mini-job-" + secrets.token_hex(16)
        process = await asyncio.create_subprocess_exec(
            *self.limits.argv(name),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(timeout + 12):
                data, _ = await process.communicate(body)
                if process.returncode or not data or len(data) > FRAME:
                    return {"error": "unavailable" if process.returncode == 125 else "unknown"}
                result: dict[str, Any] = json.loads(data)
                return result
        except BaseException:
            await asyncio.shield(self.stop(name, process))
            raise

    # 对端断开即中断作业，禁止在连接中复用另一份请求
    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        tasks: list[asyncio.Task[Any]] = []
        try:
            async with asyncio.timeout(5):
                job = json.loads(await reader.readline())
            if not isinstance(job, dict):
                return
            task = asyncio.create_task(self.run(job))
            eof = asyncio.create_task(reader.read(1))
            tasks.extend([task, eof])
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if eof.done():
                return
            writer.write(json.dumps(task.result()).encode() + b"\n")
            await writer.drain()
        except (OSError, TimeoutError, ValueError, TypeError):
            return
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()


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
