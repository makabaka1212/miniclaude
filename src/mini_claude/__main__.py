from __future__ import annotations

import argparse
import asyncio
import os
import sys

from mini_claude import __version__
from mini_claude.core.config import MiniConfig


# 在独立的终端客户端进程中运行界面，退出时回收进程。
async def _client(config: MiniConfig, module: str, *args: str) -> None:
    env = {**os.environ, "MINI_HOST": config.host, "MINI_PORT": str(config.port)}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-X", "utf8", "-m", module, *args, env=env
    )
    try:
        code = await proc.wait()
        if code:
            raise SystemExit(code)
    finally:
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()


# 本地自检只发送 ping 并打开空白会话，不向模型发送消息。
async def _check(config: MiniConfig) -> None:
    await _client(config, "mini_claude.cli", "ping")
    await _client(config, "mini_claude.tui", "--check")


# 启动交互终端，沿用本次启动的 Core 实际监听地址。
async def _tui(config: MiniConfig) -> None:
    await _client(config, "mini_claude.tui")


# 同时启动服务和客户端，客户端结束后清理本次启动的服务。
def main() -> None:
    parser = argparse.ArgumentParser(prog="miniclaude", description="启动 MiniClaude 终端")
    parser.add_argument("--check", action="store_true", help="本地检查 CLI、Core 和 TUI")
    parser.add_argument("--version", action="version", version=f"MiniClaude {__version__}")
    args = parser.parse_args()

    print(f"MiniClaude {__version__}  ·  正在启动…", flush=True)
    from mini_claude.core.app import CoreApp

    try:
        asyncio.run(CoreApp().run(on_ready=_check if args.check else _tui, fallback_port=True))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
