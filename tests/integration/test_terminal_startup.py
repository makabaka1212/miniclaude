from __future__ import annotations

import asyncio
import subprocess

from textual.widgets import Static

from mini_claude.core.transport.socket_server import SocketServer
from mini_claude.tui.app import MiniTuiApp


# 功能：验证终端连接、会话建立、大小窗口标题切换和退出快捷键。
# 设计：启动独立 Core 后使用 Textual 的无头终端输入快捷键，全程不调用模型。
async def test_terminal_ready_and_resize(
    running_daemon: subprocess.Popen[bytes], free_port: int
) -> None:
    app = MiniTuiApp("127.0.0.1", free_port)
    async with app.run_test(size=(112, 30)) as pilot:
        async with asyncio.timeout(8):
            while not app._session_id:
                await pilot.pause(0.05)
        assert app.title == "MiniClaude"
        assert "ready" in str(app.query_one("#header", Static).content)
        assert not app.query_one("#prompt").disabled
        banner = app.query_one("#banner", Static)
        assert banner.content == app._BANNER
        await pilot.resize_terminal(70, 22)
        await pilot.pause()
        assert banner.content == app._SMALL_BANNER
        await pilot.press("ctrl+q")


# 功能：验证一键启动遇到端口冲突时使用独立端口。
# 设计：在本机先绑定同一端口，检查两个监听器可以共存且地址不同。
async def test_startup_uses_available_port(free_port: int) -> None:
    first = SocketServer("127.0.0.1", free_port)
    second = SocketServer("127.0.0.1", free_port)
    try:
        assert await first.start() == f"127.0.0.1:{free_port}"
        addr = await second.start(fallback=True)
        assert addr.startswith("127.0.0.1:")
        assert int(addr.split(":")[1]) not in (0, free_port)
    finally:
        await second.stop()
        await first.stop()
