from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from kama_claude.core.bus.envelope import HandlerError
from kama_claude.core.task.manager import TaskManager
from kama_claude.web.app import COOKIE, ORIGIN, create_app
from kama_claude.web.demo import DemoRead, demo_tools
from kama_claude.web.store import DemoStore

HEADERS = {"Origin": ORIGIN, "X-Kama-Request": "local"}
WS = ORIGIN.replace("http://", "ws://")
MSG = {"content": "如何启动？", "client_msg_id": "one"}


# 打开带真实 TCP 内部连接的测试网关
def gateway(root: Path, port: int, timeout: float = 15) -> TestClient:
    return TestClient(
        create_app(root, port=port, delay=0, timeout=timeout),
        base_url=ORIGIN,
        headers=HEADERS,
    )


# 等待收到审批事件，返回游标与本次审批编号
def waiting(c: TestClient, rid: str) -> tuple[int, str]:
    with c.websocket_connect(f"{WS}/ws/runs/{rid}", headers=HEADERS) as ws:
        for _ in range(20):
            batch = ws.receive_json()
            if batch["pending"]:
                return batch["events"][-1]["seq"], batch["pending"]["aid"]
        raise AssertionError("没有收到审批请求")


# 读到运行终态，同时校验补发序号和事件公开字段
def collect(c: TestClient, rid: str, after: int = 0) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    with c.websocket_connect(f"{WS}/ws/runs/{rid}?after={after}", headers=HEADERS) as ws:
        for _ in range(100):
            batch = ws.receive_json()
            events.extend(batch["events"])
            if batch["done"]:
                break
    assert [e["seq"] for e in events] == list(range(after + 1, after + len(events) + 1))
    assert events[-1]["type"] == "run.committed"
    assert all(e["run_id"] == rid for e in events)
    assert all("params" not in e["data"] and "output" not in e["data"] for e in events)
    return events


# 功能：双访客并发审批、断线恢复、越权拒绝与提交幂等
# 设计：两个凭证同时运行，分别同意和拒绝同名文件，交换运行编号以检查各入口
def test_two_guests(tmp_path: Path, free_port: int) -> None:
    with gateway(tmp_path, free_port) as c:
        assert c.get("/api/sessions").status_code == 401
        assert c.post("/api/guest", headers={"Origin": "https://other.example"}).status_code == 403
        assert c.post("/api/guest").status_code == 200
        guest_a = c.cookies[COOKIE]
        sid = c.post("/api/sessions").json()["session_id"]
        url = f"/api/sessions/{sid}"
        send = url + "/messages"
        first = c.post(send, json=MSG)
        assert first.status_code == 202
        rid = first.json()["run_id"]
        cursor, aid = waiting(c, rid)
        assert c.get(url).json()["pending"]["aid"] == aid
        assert c.post(send, json=MSG).json() == first.json()
        assert c.post(send, json=dict(MSG, content="改写")).status_code == 409
        assert c.post(send, json=dict(MSG, client_msg_id="busy")).status_code == 409
        approval = f"/api/runs/{rid}/approvals/{aid}"
        yes = {"decision": "allow_once"}
        c.post("/api/guest")
        assert c.get("/api/sessions").json()["sessions"] == []
        assert c.get(url).status_code == 404
        assert c.post(approval, json=yes).status_code == 404
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect(f"{WS}/ws/runs/{rid}", headers=HEADERS) as ws:
                ws.receive_json()
        b = c.post("/api/sessions").json()["session_id"]
        b_url = f"/api/sessions/{b}"
        br = c.post(b_url + "/messages", json=MSG).json()["run_id"]
        _, ba = waiting(c, br)
        assert c.post(f"/api/runs/{br}/approvals/{ba}", json={"decision": "deny_once"}).is_success
        collect(c, br)
        assert "版本待确认" in c.get(b_url).json()["runs"][0]["answer"]
        c.cookies.clear()
        c.cookies.set(COOKIE, guest_a)
        assert c.post(approval, json={"decision": "always_allow"}).status_code == 422
        assert c.post(approval, json=yes).is_success
        assert c.post(approval, json=yes).status_code == 409
        events = collect(c, rid, cursor)
        assert not any(e["type"] == "permission.requested" for e in events)
        assert "3.12" in c.get(url).json()["runs"][0]["answer"]
        assert c.get(url).json()["pending"] is None
    with gateway(tmp_path, free_port) as c:
        c.cookies.set(COOKIE, guest_a)
        assert c.post(send, json=MSG).json()["run_id"] == rid
        follow = c.post(send, json={"client_msg_id": "two", "content": "压缩为三行"}).json()[
            "run_id"
        ]
        collect(c, follow)
        runs = c.get(url).json()["runs"]
        assert len(runs) == 2 and len(runs[1]["answer"].splitlines()) == 3
        assert "3.12" in runs[1]["answer"]
        for file in tmp_path.rglob("events.jsonl"):
            assert {
                json.loads(line)["run_id"] for line in file.read_text(encoding="utf8").splitlines()
            } == {file.parent.name}


# 功能：超时默认拒绝，未完成的运行重启后不自动执行
# 设计：短等待验证超时决定；再通过直接关闭数据库模拟异常退出
def test_timeout_and_restart(tmp_path: Path, free_port: int) -> None:
    with gateway(tmp_path, free_port, timeout=0.05) as c:
        c.post("/api/guest")
        token = c.cookies[COOKIE]
        sid = c.post("/api/sessions").json()["session_id"]
        rid = c.post(f"/api/sessions/{sid}/messages", json=MSG).json()["run_id"]
        events = collect(c, rid)
        assert any(e["data"].get("decision") == "timeout" for e in events)
    store = DemoStore(tmp_path)
    owner = store.owner(token)
    failed, _ = store.reserve(owner, sid, "new", "待中断")
    store.db.close()
    store = DemoStore(tmp_path)
    assert store.check_run(owner, failed) == "interrupted"
    assert store.check_run(owner, rid) == "committed"
    assert store.reserve(owner, sid, "new", "待中断") == (failed, False)
    for n in range(3):
        run, _ = store.reserve(owner, sid, str(n), "test")
        store.finish(run, "failed")
    with pytest.raises(HandlerError, match="ROUND_LIMIT"):
        store.reserve(owner, sid, "limit", "test")
    store.db.close()


# 功能：受限工具不允许读取固定清单外的文件
# 设计：绕过模型直接调用并核对工具清单，保证路径校验独立于提示词
async def test_tool_boundary(tmp_path: Path) -> None:
    tools = demo_tools(TaskManager(tmp_path))
    assert {s["name"] for s in tools.tool_schemas()} == {
        "task_create",
        "task_list",
        "task_get",
        "task_update",
        "read_file",
        "list_dir",
    }
    for path in (".env", "../README.md", "/tmp/README.md", "C:/README.md"):
        with pytest.raises(ValidationError):
            await DemoRead().invoke({"path": path})


# 功能：终态事件写入失败时，回答与状态必须随同回滚
# 设计：通过临时数据库触发器模拟事件表写入错误，检查上轮上下文和新运行占位
def test_commit_is_atomic(tmp_path: Path) -> None:
    store = DemoStore(tmp_path)
    owner = store.owner(store.guest())
    sid = store.create(owner)
    first, _ = store.reserve(owner, sid, "1", "first")
    saved = [{"role": "user", "content": "first"}]
    store.finish(first, "committed", "ok", saved)
    current, _ = store.reserve(owner, sid, "2", "next")
    store.db.execute(
        """CREATE TEMP TRIGGER fail_commit BEFORE INSERT ON events
           WHEN NEW.kind='run.committed' BEGIN SELECT RAISE(ABORT,'write failed'); END"""
    )
    with pytest.raises(sqlite3.IntegrityError, match="write failed"):
        store.finish(current, "committed", "must roll back", saved)
    assert store.check_run(owner, current) == "running"
    assert store.history(owner, sid)[-1]["answer"] == ""
    assert store.batch(current, 0) == []
    assert store.context(sid) == saved
    store.db.close()


# 功能：过期凭证失效、全站并发限额和跨会话占位独立生效
# 设计：使用三个独立访客，先占满再释放，验证拒绝的请求没有计入运行记录
def test_quota_and_expiry(tmp_path: Path) -> None:
    store = DemoStore(tmp_path)
    tokens = [store.guest() for _ in range(3)]
    owners = [store.owner(token) for token in tokens]
    sessions = [store.create(owner) for owner in owners]
    a, _ = store.reserve(owners[0], sessions[0], "a", "first")
    with pytest.raises(HandlerError, match="SESSION_BUSY"):
        store.reserve(owners[0], store.create(owners[0]), "aa", "second")
    store.reserve(owners[1], sessions[1], "b", "second")
    with pytest.raises(HandlerError, match="SITE_BUSY"):
        store.reserve(owners[2], sessions[2], "c", "third")
    assert not store.history(owners[2], sessions[2])
    store.finish(a, "failed")
    assert store.reserve(owners[2], sessions[2], "c", "third")[1]
    with store.db:
        store.db.execute("UPDATE guests SET expires=0 WHERE owner=?", (owners[2],))
    with pytest.raises(HandlerError, match="LOGIN_REQUIRED"):
        store.owner(tokens[2])
    store.db.close()
