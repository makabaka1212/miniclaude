from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from deploy.sandbox_service import Broker, Limits
from fastapi.testclient import TestClient
from tests.web.test_demo import HEADERS, MSG, collect, waiting
from tests.web.test_retention import ManagedFleet
from tests.web.test_sandbox import docker, running
from tests.web.test_write import OneOperation, decide, pending, start

from mini_claude.core.bus.envelope import HandlerError
from mini_claude.core.transport.socket_server import SocketServer
from mini_claude.web.app import COOKIE, ORIGIN, create_app
from mini_claude.web.core import DemoCore
from mini_claude.web.model import RuntimeModel, mock_model
from mini_claude.web.store import DemoStore

CONTENT = {"path": "result.txt", "content": "one write"}
COMMAND = "echo once >> count.txt; sleep 60"


# 在独立进程中运行真实调度、事件和工具循环，只用可暂停的模型控制中断点
async def serve(root: Path, port: int, stage: str) -> None:
    class Paused(OneOperation):
        # 工具已有回执时等待网关重建或进程被测试方关闭
        async def chat(self, *args: Any, **kwargs: Any):
            if kwargs.get("step") == 2:
                (root / "answered-tool").touch()
                while not (root / "continue").exists():
                    await asyncio.sleep(0.02)
            return await super().chat(*args, **kwargs)

    class PausedCore(DemoCore):
        # 在写入落盘和记录成功回执之间模拟异常中止
        def record(self, rid, permissions, event):
            if stage == "unconfirmed" and event.type == "tool.call_finished":
                (root / "written").touch()
                Event().wait(30)
            super().record(rid, permissions, event)

    command = stage == "command"
    op = Paused("bash", {"command": COMMAND}) if command else Paused("write_file", CONTENT)
    core = PausedCore(
        root,
        "key",
        runtime=RuntimeModel(op, "test", "mock"),
        executor=Broker(Limits()) if command else None,
    )
    server = SocketServer("127.0.0.1", port)
    server.register("demo.request", core.dispatch)
    await server.start()
    print("ready", flush=True)
    await asyncio.Event().wait()


# 通过真实内部套接字连接同一个独立 Core，重建网关时只携带原凭证
def gateway(root: Path, port: int, token: str = "") -> TestClient:
    client = TestClient(
        create_app(root, remote_host="127.0.0.1", key_file=root / "key", port=port),
        base_url=ORIGIN,
        headers=HEADERS,
    )
    if token:
        client.cookies.set(COOKIE, token, domain="127.0.0.1", path="/")
    return client


# 等待指定运行点，不依赖模拟模型或容器的启动速度
async def wait_for(path: Path) -> None:
    async with asyncio.timeout(12):
        while not path.exists():
            await asyncio.sleep(0.02)


@pytest.mark.parametrize(
    "stage,expected",
    [
        ("gateway", "committed"),
        ("pending", "waiting"),
        ("written", "completed"),
        ("unconfirmed", "uncertain"),
        pytest.param("command", "uncertain", marks=docker),
    ],
)
# 功能：隔离进程验证网关重启和调度进程在四个不同阶段被终止的恢复语义
# 设计：跨网关重建核对审批和事件游标，强制退出后核对执行次数、文件、进程、授权与唯一终态
async def test_restart(tmp_path: Path, free_port: int, stage: str, expected: str) -> None:
    (tmp_path / "key").write_text("key")
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-X",
        "utf8",
        "-m",
        "tests.web.test_recovery",
        str(tmp_path),
        str(free_port),
        stage,
        stdout=asyncio.subprocess.PIPE,
    )
    broker = Broker(Limits())
    key = None
    try:
        try:
            assert process.stdout
            assert (await asyncio.wait_for(process.stdout.readline(), 30)).strip() == b"ready"
            with gateway(tmp_path, free_port) as first:
                first.post("/api/guest")
                token = first.cookies[COOKIE]
                sid = first.post("/api/sessions", json={"template": "blank"}).json()["session_id"]
                url = "/api/sessions/" + sid
                rid = first.post(url + "/messages", json=MSG).json()["run_id"]
                cursor, aid = waiting(first, rid)
                card = first.get(url).json()["pending"]
            with pytest.raises(RuntimeError, match="scheduler lock"):
                DemoStore(tmp_path)
            target = tmp_path / "workspaces" / sid / "result.txt"
            with gateway(tmp_path, free_port, token) as second:
                assert second.get(url).json()["pending"] == card
                assert second.post(url + "/messages", json=MSG).json() == {"run_id": rid}
                if stage != "pending":
                    approval = f"/api/runs/{rid}/approvals/{aid}"
                    assert second.post(approval, json={"decision": "allow_once"}).is_success
            if stage in {"written", "gateway"}:
                await wait_for(tmp_path / "answered-tool")
                assert target.read_text() == "one write"
                with gateway(tmp_path, free_port, token) as third:
                    current = third.get(url).json()
                    assert not current["pending"] and current["runs"][0]["status"] == "running"
                    if stage == "gateway":
                        (tmp_path / "continue").touch()
                        events = collect(third, rid, cursor)
                        assert sum(e["type"] == "tool.call_finished" for e in events) == 1
                        assert third.get(url).json()["runs"][0]["status"] == expected
                        return
            elif stage == "unconfirmed":
                await wait_for(tmp_path / "written")
            elif stage == "command":
                db = sqlite3.connect(tmp_path / "demo.sqlite3")
                try:
                    async with asyncio.timeout(20):
                        while True:
                            row = db.execute("SELECT instance FROM sandbox_instances").fetchone()
                            if row:
                                key = row[0]
                                code, out = await broker.docker(
                                    "exec", "mini-job-" + key, "cat", "/work/count.txt"
                                )
                                if not code:
                                    assert out.strip() == b"once"
                                    break
                            await asyncio.sleep(0.1)
                finally:
                    db.close()
                with gateway(tmp_path, free_port, token) as third:
                    assert third.get(url).json()["runs"][0]["status"] == "running"
                    assert third.post(url + "/messages", json=MSG).json() == {"run_id": rid}
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()

        follow = OneOperation("write_file", {"path": "other", "content": "new"})
        core = DemoCore(
            tmp_path, "new-key", runtime=RuntimeModel(follow, "test", "mock"), executor=broker
        )
        store = core.store
        base = dict(key="new-key", token=token, sid=sid)
        try:
            await core.cleanup_expired()
            assert not store.orphans and not broker.workers
            if key:
                assert not await running("mini-job-" + key)
                key = None
            report = await core.dispatch(dict(base, op="history"))
            (run,) = report["runs"]
            assert run["status"] == "interrupted" and run["recovery"] == expected
            assert report["pending"] is None
            assert store.context(sid) == []
            assert (await core.dispatch(dict(base, op="submit", message=MSG)))["run_id"] == rid
            assert not core.tasks
            if stage in {"written", "unconfirmed"}:
                assert target.read_text() == "one write"
            else:
                assert not target.exists()
            assert not (target.parent / "count.txt").exists()
            old = store.batch(rid, 0)
            assert sum(e["type"] == "tool.call_started" for e in old) == 1
            assert sum(e["type"] == "tool.call_finished" for e in old) == (stage == "written")
            assert old[-1]["type"] == "run.interrupted"
            store.finish(rid, "committed", "late")
            assert store.batch(rid, 0) == old
            with pytest.raises(HandlerError, match="NOT_FOUND"):
                await core.dispatch(dict(base, op="watch", rid=rid) | {"token": store.guest()})
            next_id = await start(core, base, "follow-up")
            new = await pending(core, base, next_id)
            for request in (rid, next_id):
                with pytest.raises(HandlerError, match="APPROVAL_EXPIRED"):
                    await decide(core, base, request, aid, "allow_once")
            assert not (target.parent / "other").exists()
            await decide(core, base, next_id, new["aid"], "allow_once")
            await core.tasks[next_id]
            assert (target.parent / "other").read_text() == "new"
            assert store.check_run(store.owner(token), next_id) == "committed"
        finally:
            await core.close()
        reopened = DemoStore(tmp_path)
        try:
            assert reopened.batch(rid, 0) == old
        finally:
            reopened.db.close()
    finally:
        if key:
            assert await broker.stop(key)


# 功能：遗留实例无法确认处置时暂停接单，保留已提交的上下文和幂等结果
# 设计：让执行服务首次拒绝停止，再允许恢复，校验只发停止请求且名额可重新使用
async def test_recovery_barrier(tmp_path: Path) -> None:
    store = DemoStore(tmp_path)
    token = store.guest()
    owner = store.owner(token)
    sid = store.create(owner)
    first, _ = store.reserve(owner, sid, "first", "hello")
    previous = [{"role": "user", "content": "hello"}]
    store.finish(first, "committed", "ok", previous)
    rid, _ = store.reserve(owner, sid, "lost", "unfinished")
    instance = "c" * 32
    store.track_instance(sid, instance, True)
    store.db.close()
    fleet = ManagedFleet()
    fleet.live.add(instance)
    fleet.fail = True
    core = DemoCore(tmp_path, "key", runtime=mock_model(0), executor=fleet)
    try:
        await core.cleanup_expired()
        store = core.store
        assert store.context(sid) == previous
        assert store.reserve(owner, sid, "lost", "unfinished") == (rid, False)
        with pytest.raises(HandlerError, match="RECOVERY_PENDING"):
            store.reserve(owner, sid, "new", "another")
        assert store.orphans == {sid: instance} and fleet.live == {instance}
        fleet.fail = False
        await core.cleanup_expired()
        assert fleet.stops == [instance] and not store.orphans
        assert store.reserve(owner, sid, "new", "another")[1]
    finally:
        await core.close()


@pytest.mark.parametrize("published", [True, False])
# 功能：Bash 发布中断只恢复缺失的正式目录，已经发布的更改不会被旧版覆盖
# 设计：分别停在两次目录改名之间和之后，重开数据库并检查目录内容与遗留暂存
def test_recover_files(tmp_path: Path, published: bool) -> None:
    store = DemoStore(tmp_path)
    owner = store.owner(store.guest())
    sid = store.create(owner, "blank")
    store.reserve(owner, sid, "one", "question")
    target = store.check_session(owner, sid).root
    (target / "data").write_text("old")
    backup = target.parent / (".previous-" + sid)
    temp = target.parent / (".incoming-" + sid + "-tmp")
    temp.mkdir()
    (temp / "data").write_text("new")
    os.replace(target, backup)
    if published:
        os.replace(temp, target)
    store.db.close()
    again = DemoStore(tmp_path)
    try:
        assert (target / "data").read_text() == ("new" if published else "old")
        assert not temp.exists() and not backup.exists()
    finally:
        again.db.close()


if __name__ == "__main__":
    asyncio.run(serve(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]))
