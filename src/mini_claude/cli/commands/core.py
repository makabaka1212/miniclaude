from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

from mini_claude.core.config import MiniConfig


# 每个端口有独立的控制文件，停止服务时不向可能已复用的进程号发送信号。
def _pid_file(config: MiniConfig) -> Path:
    return Path.home() / ".mini" / f"mini-core-{config.port}.pid"


# 只在后台服务就绪后登记 PID，删除文件即可触发正常关闭。
async def _serve(config: MiniConfig) -> None:
    path = _pid_file(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    pid = str(os.getpid())
    path.write_text(pid, encoding="ascii")
    try:
        while path.read_text(encoding="ascii") == pid:
            await asyncio.sleep(0.3)
    except FileNotFoundError:
        return


# 检查监听端口，限制未启动时的等待时间。
async def _listening(config: MiniConfig) -> bool:
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(config.host, config.port), timeout=0.6
        )
    except OSError:
        return False
    writer.close()
    await writer.wait_closed()
    return True


# 显示守护进程状态。
def cmd_core_status(config: MiniConfig) -> None:
    if asyncio.run(_listening(config)):
        print(f"running  ({config.host}:{config.port})")
    else:
        print("not running")


# 启动独立服务并等待其完成端口绑定。
def cmd_core_start(config: MiniConfig) -> None:
    if asyncio.run(_listening(config)):
        print(f"already running  ({config.host}:{config.port})")
        return
    if not config.port:
        raise SystemExit("请为后台服务指定固定的 MINI_PORT。")
    path = _pid_file(config)
    proc = subprocess.Popen(
        [sys.executable, "-B", "-X", "utf8", "-m", "mini_claude.cli.commands.core"],
        start_new_session=sys.platform != "win32",
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 25
    while proc.poll() is None and time.monotonic() < deadline:
        if path.exists() and path.read_text(encoding="ascii") == str(proc.pid):
            print(f"started  pid={proc.pid}  ({config.host}:{config.port})")
            return
        time.sleep(0.1)
    if proc.poll() is None:
        proc.terminate()
        proc.wait()
    raise SystemExit("mini-core 启动失败，请在前台运行 mini-core 查看错误。")


# 仅请求后台模式的服务退出，前台服务由其所属终端控制。
def cmd_core_stop(config: MiniConfig) -> None:
    path = _pid_file(config)
    if not path.exists():
        print("no background mini-core")
        return
    pid = path.read_text(encoding="ascii")
    path.unlink(missing_ok=True)
    deadline = time.monotonic() + 5
    while asyncio.run(_listening(config)):
        if time.monotonic() >= deadline:
            raise SystemExit("已请求退出，端口仍在使用。")
        time.sleep(0.1)
    print(f"stopped  pid={pid}")


if __name__ == "__main__":
    from mini_claude.core.app import CoreApp

    asyncio.run(CoreApp().run(on_ready=_serve))
