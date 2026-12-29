from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from mini_claude.core.bus.envelope import HandlerError
from mini_claude.core.task.manager import TaskManager
from mini_claude.web.app import COOKIE, ORIGIN, create_app
from mini_claude.web.demo import DemoModel, DemoPermissions, DemoRead, demo_tools
from mini_claude.web.store import DemoStore
from mini_claude.web.workspace import Workspace
from mini_claude.web.write import WriteFile

HEADERS = {"Origin": ORIGIN, "X-Mini-Request": "local"}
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
def test_two_guests(tmp_path: Path, free_port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINI_WEB_MAX_CONCURRENT_RUNS", "2")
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
        other = c.post("/api/sessions").json()["session_id"]
        other_url = f"/api/sessions/{other}"
        other_rid = c.post(other_url + "/messages", json=MSG).json()["run_id"]
        _, other_aid = waiting(c, other_rid)
        assert c.get(url).json()["pending"]["aid"] == aid != other_aid
        assert c.post(f"/api/runs/{rid}/approvals/{other_aid}", json=yes).status_code == 409
        assert c.post(f"/api/runs/{other_rid}/approvals/{other_aid}", json=yes).is_success
        other_events = collect(c, other_rid)
        assert [
            e["data"]["summary"]
            for e in other_events
            if e["type"] == "tool.call_finished" and e["data"]["tool_name"] == "read_file"
        ] == [
            "2 行",
            "3 行",
            "2 行",
        ]
        assert c.get(other_url).json()["pending"] is None
        assert c.get(url).json()["pending"]["aid"] == aid
        c.post("/api/guest?fresh=true")
        assert c.get("/api/sessions").json()["sessions"] == []
        assert c.get(url).status_code == 404
        assert c.get(other_url).json() == c.get("/api/sessions/unknown").json()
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
        assert "未完成配置检查" in c.get(b_url).json()["runs"][0]["answer"]
        c.cookies.clear()
        c.cookies.set(COOKIE, guest_a)
        assert c.post(approval, json={"decision": "allow_forever"}).status_code == 422
        assert c.post(approval, json={**yes, "path": "other"}).status_code == 422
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
            records = [json.loads(line) for line in file.read_text(encoding="utf8").splitlines()]
            assert {event["run_id"] for event in records} == {file.parent.name}
            if file.parent.name in (rid, other_rid, br):
                requests = [e for e in records if e["type"] == "permission.requested"]
                assert [e["session_id"] for e in requests] == [file.parents[2].name]
                assert (file.parent / ".tasks").is_dir()


# 功能：拒绝缺少会话或错配到另一会话的工具请求
# 设计：直接传入本应自动允许的操作，确认身份检查先于工具策略执行
async def test_permission_binding(tmp_path: Path) -> None:
    store = DemoStore(tmp_path)
    with pytest.raises(ValueError):
        DemoPermissions("", 60, store)

    # 错配请求不应产生可供操作的审批
    async def unexpected(event: dict[str, Any]) -> None:
        pytest.fail(str(event))

    manager = DemoPermissions("first", 60, store)
    for sid in ("", "second"):
        allowed, _ = await manager.check_and_wait("tool", "list_dir", {}, sid, unexpected)
        assert not allowed
    store.db.close()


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
    for n in range(6):
        run, _ = store.reserve(owner, sid, str(n), "test")
        store.finish(run, "failed")
    assert len(store.history(owner, sid)) == 8
    store.db.close()


# 功能：受限工具不允许读取固定清单外的文件
# 设计：绕过模型直接调用并核对工具清单，保证路径校验独立于提示词
async def test_tool_boundary(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path, "a" * 32, "ember")
    tools = demo_tools(TaskManager(tmp_path), workspace=workspace, writer=WriteFile(workspace))
    assert {s["name"] for s in tools.tool_schemas()} == {
        "task_create",
        "task_list",
        "task_get",
        "task_update",
        "read_file",
        "list_dir",
        "check_project",
        "write_file",
        "bash",
    }
    for path in (".env", "../README.md", "/tmp/README.md", "C:/README.md"):
        with pytest.raises(ValidationError):
            await DemoRead(workspace).invoke({"path": path})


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


# 功能：过期凭证无法查询原会话，同一访客的不同会话可独立运行
# 设计：分别登记两个运行，再使同一个 cookie 过期，校验身份和并发边界
def test_independent_sessions_and_expiry(tmp_path: Path) -> None:
    store = DemoStore(tmp_path, max_concurrent_runs=2)
    token = store.guest()
    owner = store.owner(token)
    a, b = store.create(owner), store.create(owner)
    assert store.reserve(owner, a, "first", "question")[1]
    assert store.reserve(owner, b, "first", "question")[1]
    with store.db:
        store.db.execute("UPDATE guests SET expires=0 WHERE owner=?", (owner,))
    with pytest.raises(HandlerError, match="LOGIN_REQUIRED"):
        store.owner(token)
    store.db.close()


# 功能：默认全站仅一个运行，丢失响应后重发不重复调用工具，竞争失败不排队
# 设计：两个会话并发提交，获胜者等待审批，再分别验证重发、冲突与手动重试
def test_contended_slot(tmp_path: Path, free_port: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MINI_WEB_MAX_CONCURRENT_RUNS", raising=False)
    with gateway(tmp_path, free_port) as c:
        c.post("/api/guest")
        urls = ["/api/sessions/" + c.post("/api/sessions").json()["session_id"] for _ in range(2)]
        with ThreadPoolExecutor(2) as pool:
            results = [pool.submit(c.post, url + "/messages", json=MSG) for url in urls]
            responses = [result.result() for result in results]
        assert sorted(r.status_code for r in responses) == [202, 429]
        winner = next(i for i, r in enumerate(responses) if r.status_code == 202)
        first, other = urls[winner], urls[1 - winner]
        rid = responses[winner].json()["run_id"]
        _, aid = waiting(c, rid)
        assert c.post(first + "/messages", json=MSG).json() == {"run_id": rid}
        conflict = c.post(first + "/messages", json=dict(MSG, content="变更"))
        assert conflict.json()["detail"] == "REQUEST_CONFLICT"
        assert c.post(other + "/messages", json=MSG).json()["detail"] == "GLOBAL_BUSY"
        assert c.post(
            f"/api/runs/{rid}/approvals/{aid}", json={"decision": "allow_once"}
        ).is_success
        events = collect(c, rid)
        assert sum(e["type"] == "step.started" for e in events) == 5
        assert sum(e["type"] == "tool.call_started" for e in events) == 8
        assert len(c.get(first).json()["runs"]) == 1
        assert c.get(other).json()["runs"] == []
        second = c.post(other + "/messages", json=MSG).json()["run_id"]
        assert second != rid
        _, aid = waiting(c, second)
        c.post(f"/api/runs/{second}/approvals/{aid}", json={"decision": "deny_once"})
        collect(c, second)


# 功能：审批超时后仍占名额，模型随后失败才释放
# 设计：暂停超时后的模型步骤，切换访客尝试提交，再触发异常并重新提交
def test_timeout_holds_slot_until_failure(
    tmp_path: Path, free_port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINI_WEB_MAX_CONCURRENT_RUNS", "1")
    original = DemoModel.chat
    entered, resume = Event(), Event()

    # 等待主测试线程验证此时其他访客无法运行
    async def fail_after_timeout(self: DemoModel, *args: Any, **kwargs: Any) -> Any:
        if kwargs["step"] == 4:
            entered.set()
            await asyncio.to_thread(resume.wait, 10)
            raise RuntimeError("offline failure")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(DemoModel, "chat", fail_after_timeout)
    with gateway(tmp_path, free_port, timeout=0.05) as c:
        c.post("/api/guest")
        token = c.cookies[COOKIE]
        sid = c.post("/api/sessions").json()["session_id"]
        rid = c.post(f"/api/sessions/{sid}/messages", json=MSG).json()["run_id"]
        assert entered.wait(10)
        c.cookies.clear()
        c.post("/api/guest")
        other = c.post("/api/sessions").json()["session_id"]
        url = f"/api/sessions/{other}/messages"
        assert c.post(url, json=MSG).status_code == 429
        resume.set()
        other_token = c.cookies[COOKIE]
        c.cookies.clear()
        c.cookies.set(COOKIE, token)
        with c.websocket_connect(f"{WS}/ws/runs/{rid}", headers=HEADERS) as ws:
            while not (batch := ws.receive_json())["done"]:
                pass
            assert batch["events"][-1]["type"] == "run.failed"
        c.cookies.clear()
        c.cookies.set(COOKIE, other_token)
        assert c.post(url, json=MSG).status_code == 202
