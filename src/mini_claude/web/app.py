from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles

from mini_claude.core.transport.socket_client import IpcError, SocketClient
from mini_claude.core.transport.socket_server import SocketServer
from mini_claude.web.core import Approval, CreateSession, DemoCore, Submit, renew_guest
from mini_claude.web.lifecycle import Executor
from mini_claude.web.model import open_model
from mini_claude.web.store import GUEST_TTL

HOST = "127.0.0.1"
ORIGIN = "http://127.0.0.1:8000"
COOKIE = "mini_local_guest"
SECURE_COOKIE = "__Host-mini_guest"
LOCAL_ORIGINS = (ORIGIN, "http://127.0.0.1:8080")


# 只接受单个规范 HTTPS 来源和既有回环入口，禁止路径、通配符和内嵌凭证
def validate_origin(origin: str) -> str:
    url = urlsplit(origin)
    if origin in LOCAL_ORIGINS:
        return url.netloc
    host = url.hostname or ""
    port = url.port
    authority = host if port in (None, 443) else f"{host}:{port}"
    if (
        origin != f"https://{authority}"
        or port == 0
        or len(host) > 253
        or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        )
    ):
        raise ValueError("MINI_WEB_ORIGIN must be a canonical HTTPS origin")
    return authority


# 原生启动内置 Core，容器模式通过独立内部网络访问 Core
def create_app(
    root: Path,
    *,
    port: int = 17437,
    delay: float = 0.07,
    timeout: float = 60,
    mode: str = "mock",
    env_file: Path | None = None,
    remote_host: str | None = None,
    key_file: Path | None = None,
    origin: str = ORIGIN,
    executor: Executor | None = None,
) -> FastAPI:
    if remote_host and not key_file:
        raise ValueError("remote Core requires an RPC key file")
    authority = validate_origin(origin)
    secure = origin not in LOCAL_ORIGINS
    cookie = SECURE_COOKIE if secure else COOKIE
    websocket_origin = ("wss://" if secure else "ws://") + authority
    key = secrets.token_urlsafe(32)

    # 每次新建连接时读取当前密钥，支持独立重启 Core
    def rpc_key() -> str:
        return key_file.read_text(encoding="ascii").strip() if key_file else key

    @asynccontextmanager
    # 先占用独立端口，再对数据库执行启动恢复，避免重复启动时打断已有运行
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if remote_host:
            yield
            return
        server = SocketServer(HOST, port)
        await server.start()
        try:
            async with open_model(mode, env_file, delay=delay) as runtime:
                core = DemoCore(root, key, timeout=timeout, runtime=runtime, executor=executor)
                server.register("demo.request", core.dispatch)
                try:
                    yield
                finally:
                    await core.close()
        finally:
            await server.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    # 校验原始 Host 和完整来源，不信任客户端自行填写的转发头
    async def same_origin(request: Request, call_next: Any) -> Response:
        local_health = (
            not secure
            and request.method == "GET"
            and request.scope["path"] == "/api/model"
            and request.headers.getlist("host") == ["127.0.0.1:8000"]
        )
        if request.headers.getlist("host") != [authority] and not local_health:
            return Response(status_code=400)
        if request.method == "POST" and (
            request.headers.getlist("origin") != [origin]
            or request.headers.get("x-mini-request") not in {"local", "web"}
        ):
            return Response(status_code=403)
        response: Response = await call_next(request)
        if getattr(request.state, "renew", False) and response.status_code < 300:
            set_guest(response, request.cookies[cookie])
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            f"default-src 'self'; connect-src 'self' {websocket_origin}; "
            "object-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    @asynccontextmanager
    # 让 RPC 读循环独立运行，浏览器断开时只释放该连接
    async def connect() -> AsyncIterator[SocketClient]:
        client = SocketClient(remote_host or HOST, port)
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
        request.state.renew = op != "renew" and renew_guest(op, data.get("passive", False))
        try:
            async with asyncio.timeout(5), connect() as client:
                return await client.send_command(
                    "demo.request",
                    {
                        "key": rpc_key(),
                        "op": op,
                        "token": request.cookies.get(cookie, ""),
                        **data,
                    },
                )
        except IpcError as exc:
            if exc.code in {400, 401, 403, 404, 409, 410, 422, 429, 503}:
                raise HTTPException(exc.code, str(exc).split("] ", 1)[-1]) from None
        except OSError:
            pass
        raise HTTPException(503, "CORE_UNAVAILABLE")

    @app.get("/api/model")
    # 返回实际接入模式和模型名称，不返回 API 地址和密钥
    async def model(request: Request) -> dict[str, Any]:
        return await rpc(request, "model")

    # 写入匿名凭证时始终使用相同的浏览器限制
    def set_guest(response: Response, token: str) -> None:
        response.set_cookie(
            cookie,
            token,
            secure=secure,
            httponly=True,
            samesite="strict",
            max_age=GUEST_TTL,
            path="/",
        )

    @app.post("/api/guest")
    # 默认续期，只有主动切换访客才丢弃当前身份
    async def guest(
        request: Request, response: Response, fresh: bool = False, renew: bool = False
    ) -> dict[str, bool]:
        data = await rpc(
            request,
            "renew" if renew else "guest",
            token="" if fresh else request.cookies.get(cookie, ""),
        )
        set_guest(response, data["token"])
        return {"ok": True}

    @app.get("/api/sessions")
    # 读取本人会话列表
    async def sessions(request: Request) -> dict[str, Any]:
        return await rpc(request, "sessions")

    @app.get("/api/templates")
    # 列出服务端可选模板，不创建会话
    async def templates(request: Request) -> dict[str, Any]:
        return await rpc(request, "templates")

    @app.post("/api/sessions")
    # 旧客户端不带请求体时仍获得原示例
    async def create(request: Request, project: CreateSession = CreateSession()) -> dict[str, Any]:
        return await rpc(request, "create", template=project.template)

    @app.get("/api/sessions/{sid}/sandbox")
    # 只返回当前访客所属会话的执行状态，不访问容器或续期
    async def sandbox(request: Request, sid: str) -> dict[str, Any]:
        return await rpc(request, "sandbox", sid=sid)

    @app.get("/api/sessions/{sid}/files")
    # 直接只读浏览会话工作区，不占用运行名额
    async def files(
        request: Request, sid: str, path: str = ".", passive: bool = False
    ) -> dict[str, Any]:
        return await rpc(request, "files", sid=sid, path=path, passive=passive)

    @app.post("/api/sessions/{sid}/open")
    # 主动选择会话与自动恢复历史使用不同入口
    async def open_session(request: Request, sid: str) -> dict[str, Any]:
        return await rpc(request, "open", sid=sid)

    @app.get("/api/sessions/{sid}")
    # 恢复会话与待审批状态
    async def history(request: Request, sid: str) -> dict[str, Any]:
        return await rpc(request, "history", sid=sid)

    @app.post("/api/sessions/{sid}/messages", status_code=202)
    # 持久化占位后立即返回运行编号
    async def submit(request: Request, sid: str, message: Submit) -> dict[str, Any]:
        return await rpc(request, "submit", sid=sid, message=message.model_dump())

    @app.post("/api/runs/{rid}/approvals/{aid}")
    # 浏览器只提交决定，作用域和操作参数由 Core 绑定
    async def approve(request: Request, rid: str, aid: str, decision: Approval) -> dict[str, Any]:
        return await rpc(request, "approve", rid=rid, aid=aid, approval=decision.model_dump())

    @app.websocket("/ws/runs/{rid}")
    # 使用服务端当前待办校准回放，发送端只持有一个限长批次
    async def watch(ws: WebSocket, rid: str, after: int = 0) -> None:
        token = ws.cookies.get(cookie)
        if (
            not token
            or ws.headers.getlist("host") != [authority]
            or ws.headers.getlist("origin") != [origin]
            or not 0 <= after <= 2147483647
        ):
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
                                "key": rpc_key(),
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
        except IpcError as exc:
            await ws.close(code=1008 if exc.code in {401, 404, 410} else 1013)
        except (OSError, WebSocketDisconnect):
            return
        finally:
            incoming.cancel()
            await asyncio.gather(incoming, return_exceptions=True)

    dist = Path("web/dist")
    if dist.is_dir():
        app.mount("/", StaticFiles(directory=dist, html=True))
    return app
