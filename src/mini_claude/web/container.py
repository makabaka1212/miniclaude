from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import signal
from pathlib import Path

import uvicorn

from mini_claude.core.transport.socket_server import SocketServer
from mini_claude.web.app import create_app
from mini_claude.web.core import DemoCore
from mini_claude.web.model import open_model

KEY_FILE = Path("/run/mini/rpc.key")
DATA = Path("/data")


# 独立 Core 进程独占数据库和模型凭证，启动时轮换内部 RPC 密钥
async def serve_core() -> None:
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    key = secrets.token_urlsafe(32)
    server = SocketServer("0.0.0.0", 17437)
    async with open_model("live", Path("/run/secrets/model_env")) as model:
        core = DemoCore(DATA, key, runtime=model)
        server.register("demo.request", core.dispatch)
        try:
            temp = KEY_FILE.with_suffix(".tmp")
            temp.write_text(key, encoding="ascii")
            temp.chmod(0o600)
            temp.replace(KEY_FILE)
            await server.start()
            await stop.wait()
        finally:
            await server.stop()
            await core.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("service", choices=("core", "gateway"))
    if parser.parse_args().service == "core":
        asyncio.run(serve_core())
    else:
        app = create_app(
            DATA,
            remote_host="core",
            key_file=KEY_FILE,
            origin=os.getenv("MINI_WEB_ORIGIN", "http://127.0.0.1:8080"),
        )
        uvicorn.run(app, host="0.0.0.0", port=8000, access_log=False, log_level="warning")
