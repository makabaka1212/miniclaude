from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from kama_claude.core.transport.socket_client import IpcError, SocketClient
from kama_claude.core.transport.socket_server import SocketServer
from kama_claude.web.core import Approval, DemoCore, Submit

HOST = "127.0.0.1"
ORIGIN = "http://127.0.0.1:8000"
COOKIE = "kama_local_guest"


# 启动仅供本机使用的演示服务，独立端口避免接触个人 Daemon
def create_app(
    root: Path, *, port: int = 17437, delay: float = 0.07, timeout: float = 60
) -> FastAPI:
    key = secrets.token_urlsafe(32)

    @asynccontextmanager
    # 先占用独立端口，再对数据库执行启动恢复，避免重复启动时打断已有运行
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        server = SocketServer(HOST, port)
        await server.start()
        try:
            core = DemoCore(root, key, delay=delay, timeout=timeout)
            server.register("demo.request", core.dispatch)
            try:
                yield
            finally:
                await core.close()
        finally:
            await server.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[HOST])

    @app.middleware("http")
    # 仅接收同源页面的写操作；不开放 CORS，跨站表单无法附带此请求头
    async def local_only(request: Request, call_next: Any) -> Response:
        if request.method == "POST" and (
            request.headers.get("origin") != ORIGIN
            or request.headers.get("x-kama-request") != "local"
        ):
            return Response(status_code=403)
        response: Response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; connect-src 'self' ws://127.0.0.1:8000; "
            "object-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    @asynccontextmanager
    # 让 RPC 读循环独立运行，浏览器断开时只释放该连接
    async def connect() -> AsyncIterator[SocketClient]:
        client = SocketClient(HOST, port)
        await client.connect()
        reader = asyncio.create_task(client.run_event_loop())
        try:
            yield client
        finally:
            await client.close()
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    # 统一将 Core 的业务错误映射为 HTTP 状态，不向前端返回内部异常或调用凭证
    async def rpc(request: Request, op: str, **data: Any) -> dict[str, Any]:
        try:
            async with asyncio.timeout(5), connect() as client:
                return await client.send_command(
                    "demo.request",
                    {
                        "key": key,
                        "op": op,
                        "token": request.cookies.get(COOKIE, ""),
                        **data,
                    },
                )
        except IpcError as exc:
            if exc.code in {400, 401, 403, 404, 409, 429}:
                raise HTTPException(exc.code, str(exc).split("] ", 1)[-1]) from None
        except OSError:
            pass
        raise HTTPException(503, "CORE_UNAVAILABLE")

    @app.post("/api/guest")
    # 本机免体验码创建独立凭证，正式发布前改用一次性兑换
    async def guest(request: Request, response: Response) -> dict[str, str]:
        data = await rpc(request, "guest")
        response.set_cookie(COOKIE, data["token"], httponly=True, samesite="strict", max_age=86400)
        return {"mode": "mock"}

    @app.get("/api/sessions")
    # 读取本人会话列表
    async def sessions(request: Request) -> dict[str, Any]:
        return await rpc(request, "sessions")

    @app.post("/api/sessions")
    # 新建空会话
    async def create(request: Request) -> dict[str, Any]:
        return await rpc(request, "create")

    @app.get("/api/sessions/{sid}")
    # 恢复会话与待审批状态
    async def history(request: Request, sid: str) -> dict[str, Any]:
        return await rpc(request, "history", sid=sid)

    @app.post("/api/sessions/{sid}/messages", status_code=202)
    # 持久化占位后立即返回运行编号
    async def submit(request: Request, sid: str, message: Submit) -> dict[str, Any]:
        return await rpc(request, "submit", sid=sid, message=message.model_dump())

    @app.post("/api/runs/{rid}/approvals/{aid}")
    # 只接受本次允许或拒绝，参数由 Core 绑定
    async def approve(request: Request, rid: str, aid: str, decision: Approval) -> dict[str, Any]:
        return await rpc(request, "approve", rid=rid, aid=aid, approval=decision.model_dump())

    @app.websocket("/ws/runs/{rid}")
    # 使用服务端当前待办校准回放，发送端只持有一个限长批次
    async def watch(ws: WebSocket, rid: str, after: int = 0) -> None:
        token = ws.cookies.get(COOKIE)
        if not token or ws.headers.get("origin") != ORIGIN or not 0 <= after <= 2147483647:
            await ws.close(code=1008)
            return
        await ws.accept()
        # 只允许下行事件；监听断开，避免审批等待期间遗留轮询连接
        incoming = asyncio.create_task(ws.receive())
        try:
            async with connect() as client:
                last_pending: Any = None
                while not incoming.done():
                    async with asyncio.timeout(5):
                        result = await client.send_command(
                            "demo.request",
                            {
                                "op": "watch",
                                "rid": rid,
                                "after": after,
                                "key": key,
                                "token": token,
                            },
                        )
                        if incoming.done():
                            break
                        if result["events"] or result["done"] or result["pending"] != last_pending:
                            await ws.send_json(result)
                            last_pending = result["pending"]
                            if result["events"]:
                                after = result["events"][-1]["seq"]
                        if result["done"]:
                            await ws.close()
                            return
                if incoming.result()["type"] != "websocket.disconnect":
                    await ws.close(code=1008)
        except IpcError:
            await ws.close(code=1008)
        except (OSError, WebSocketDisconnect):
            return
        finally:
            incoming.cancel()
            await asyncio.gather(incoming, return_exceptions=True)

    dist = Path("web/dist")
    if dist.is_dir():
        app.mount("/", StaticFiles(directory=dist, html=True))
    return app
