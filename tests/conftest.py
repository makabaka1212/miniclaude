from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest


@pytest.fixture
# 为集成测试分配本机端口
def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return port  # socket released; daemon can bind to this port


@pytest.fixture
# 为进程通信测试隔离个人数据和模型配置，子进程提前退出时直接报告退出码
async def running_daemon(
    free_port: int, tmp_path: Path
) -> AsyncGenerator[subprocess.Popen[bytes], None]:
    env = os.environ.copy()
    env["HOME"] = env["USERPROFILE"] = str(tmp_path)
    env["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:1"
    env["ANTHROPIC_API_KEY"] = "local-test-only"
    env["MINI_HOST"] = "127.0.0.1"
    env["MINI_PORT"] = str(free_port)
    env["MINI_LOG_FILE"] = ""
    env["MINI_LOG_LEVEL"] = "WARNING"

    proc = subprocess.Popen([sys.executable, "-m", "mini_claude.core"], env=env)

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"mini-core exited during startup with status {proc.returncode}")
        await asyncio.sleep(0.05)
        try:
            _reader, writer = await asyncio.open_connection("127.0.0.1", free_port)
            writer.close()
            await writer.wait_closed()
            break
        except (ConnectionRefusedError, OSError):
            pass
    else:
        proc.terminate()
        proc.wait()
        pytest.fail("Daemon did not start within 10 seconds")

    yield proc

    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
