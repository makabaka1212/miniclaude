from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mini_claude.web.app import SECURE_COOKIE, create_app, validate_origin
from mini_claude.web.store import DemoStore, digest

ORIGIN = "https://mini.example.test:9443"
WS = "wss://mini.example.test:9443"
HEADERS = {"Origin": ORIGIN, "X-Mini-Request": "web"}


@pytest.mark.parametrize(
    "bad",
    [
        "http://mini.example.test",
        "https://*.example.test",
        "https://a@mini.example.test",
        "https://mini.example.test/",
        "https://mini.example.test?x",
        "https://mini.example.test:0",
        "https://mini.example.test#x",
        "https://mini.example.test:99999",
        "https://",
    ],
)
# 功能：禁止将错误的部署来源当成允许任意站点的规则
# 设计：逐个构造明文协议、通配符、用户名、路径和端口异常
def test_invalid_origin(bad: str) -> None:
    with pytest.raises(ValueError):
        validate_origin(bad)


# 功能：页面加载不发起推理，续期保持身份，清除凭证后不能从已知编号恢复历史
# 设计：走带随机内部密钥的真实 TCP 网关，校验 Cookie 属性、公开字段与同源限制
def test_public_gateway(tmp_path: Path, free_port: int) -> None:
    app = create_app(tmp_path, port=free_port, origin=ORIGIN, delay=0)
    with TestClient(app, base_url=ORIGIN, headers=HEADERS) as client:
        info = client.get("/api/model")
        assert info.json() == {"mode": "mock", "model": "模拟模型"}
        assert WS in info.headers["content-security-policy"]
        assert "127.0.0.1" not in info.headers["content-security-policy"]
        assert client.get("/api/model", headers={"Host": "mini.example.test"}).status_code == 400
        assert (
            client.post("/api/guest", headers={"Origin": "https://other.test"}).status_code == 403
        )
        assert client.post("/api/guest", headers={"X-Mini-Request": ""}).status_code == 403
        issued = client.post("/api/guest")
        assert issued.json() == {"ok": True}
        cookie = issued.headers["set-cookie"].lower()
        assert all(k in cookie for k in ("secure", "httponly", "samesite=strict", "path=/"))
        assert "domain=" not in cookie
        token = client.cookies[SECURE_COOKIE]
        sid = client.post("/api/sessions").json()["session_id"]
        url = "/api/sessions/" + sid
        assert client.get(url).json() == {"runs": [], "pending": None}
        assert client.post("/api/guest").is_success and client.cookies[SECURE_COOKIE] == token
        assert client.get("/api/sessions").json()["sessions"][0]["sid"] == sid
        msg = {"client_msg_id": "one", "content": "test"}
        rid = client.post(url + "/messages", json=msg).json()["run_id"]
        endpoint = WS + "/ws/runs/" + rid
        for bad_headers in (
            {"Origin": "https://other.test"},
            {"Host": "other.test", "Origin": ORIGIN},
        ):
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(endpoint, headers=bad_headers) as ws:
                    ws.receive_json()
        with client.websocket_connect(endpoint, headers=HEADERS) as ws:
            while not (batch := ws.receive_json())["pending"]:
                assert not batch["done"]
            pending = batch["pending"]
        assert client.post("/api/guest").is_success
        with client.websocket_connect(endpoint, headers=HEADERS) as ws:
            assert ws.receive_json()["pending"] == pending
        history = client.get(url).json()
        assert len(history["runs"]) == 1
        assert history["pending"] == pending
        approval = f"/api/runs/{rid}/approvals/{pending['aid']}"
        decision = {"decision": "deny_once"}
        assert client.post(approval, json=decision, headers={"Origin": "null"}).status_code == 403
        client.cookies.clear()
        assert client.get(url).status_code == 401
        client.post("/api/guest")
        assert client.cookies[SECURE_COOKIE] != token
        assert (
            client.get(url).status_code == client.post(approval, json=decision).status_code == 404
        )
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(endpoint, headers=HEADERS) as ws:
                ws.receive_json()
    database = tmp_path / "demo.sqlite3"
    assert token.encode() not in database.read_bytes()
    db = sqlite3.connect(database)
    assert db.execute("SELECT 1 FROM guests WHERE owner=?", (digest(token),)).fetchone()
    assert db.execute("SELECT count(*) FROM runs").fetchone() == (1,)
    db.close()


# 功能：匿名凭证可以延期，伪造或过期凭证不能重新注册同一身份
# 设计：缩短有效期后重新签发，再强制过期并检查新访客的可见会话
def test_renewal(tmp_path: Path) -> None:
    store = DemoStore(tmp_path)
    token = store.guest()
    owner = store.owner(token)
    store.create(owner)
    with store.db:
        store.db.execute("UPDATE guests SET expires=expires-1000")
    before = store.db.execute("SELECT expires FROM guests").fetchone()[0]
    assert store.guest(token) == token
    assert store.db.execute("SELECT expires FROM guests").fetchone()[0] > before
    with store.db:
        store.db.execute("UPDATE guests SET expires=0")
    fresh = store.guest(token)
    assert fresh != token and store.sessions(store.owner(fresh)) == []
    assert store.guest("x" * 43) != "x" * 43
    store.db.close()
