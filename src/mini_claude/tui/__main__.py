from __future__ import annotations

import argparse
import asyncio
import logging
import logging.handlers
import os
from pathlib import Path

from mini_claude.core.config import get_config
from mini_claude.tui.app import MiniTuiApp

_DEFAULT_TUI_LOG = "~/.mini/logs/tui.log"


# TUI 文件日志初始化：不写 stderr（避免干扰 Textual 渲染），只写滚动文件
def _setup_logging(level: str) -> None:
    log_path = Path(os.environ.get("MINI_TUI_LOG_FILE", _DEFAULT_TUI_LOG)).expanduser()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(
        logging.Formatter(
            'level=%(levelname)s ts=%(asctime)s source=%(name)s msg="%(message)s"',
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.DEBUG))
    root.handlers.clear()
    root.addHandler(handler)


# 在无头终端里检查订阅、会话建立和输入就绪状态。
async def _check(app: MiniTuiApp) -> None:
    async with app.run_test(size=(100, 28)) as pilot:
        for _ in range(100):
            await pilot.pause(0.05)
            if app._session_id and not app.query_one("#prompt").disabled:
                print(f"{app.title} TUI  ·  ready")
                await pilot.press("ctrl+q")
                return
        raise SystemExit("MiniClaude TUI 未就绪，请检查 mini-core 和端口设置。")


# mini-tui 入口：解析 --replay 参数后启动 TUI 应用
def main() -> None:
    parser = argparse.ArgumentParser(prog="mini-tui", description="MiniClaude TUI")
    parser.add_argument(
        "--replay",
        metavar="RUN_ID",
        help="Replay events from a past run on connect",
    )
    parser.add_argument("--check", action="store_true", help="检查终端能否建立本地会话")
    args = parser.parse_args()

    config = get_config()
    _setup_logging(config.logging.level)
    app = MiniTuiApp(config.host, config.port, replay_run_id=args.replay)
    if args.check:
        asyncio.run(_check(app))
    else:
        app.run()


if __name__ == "__main__":
    main()
