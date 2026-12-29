from __future__ import annotations

import asyncio
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from tests.web.test_demo import gateway
from tests.web.test_lifecycle import Fleet
from tests.web.test_write import decide, pending, start

from mini_claude.core.bus.envelope import HandlerError
from mini_claude.core.llm.types import UsageStats
from mini_claude.web import usage
from mini_claude.web.core import DemoCore
from mini_claude.web.model import mock_model
from mini_claude.web.store import GUEST_TTL, SESSION_TTL


# 功能：同一访客仅为主动访问的会话续期，过期后不可通过迟到请求恢复
# 设计：模拟首屏恢复、重连、凭证续期、无效路径、重复发送和精确到期时刻
async def test_activity(tmp_path: Path) -> None:
    now = 1000.0
    core = DemoCore(tmp_path, "key", runtime=mock_model(0), clock=lambda: now)
    store = core.store
    token = store.guest()
    owner = store.owner(token)
    a, b = store.create(owner), store.create(owner)
    rid, _ = store.reserve(owner, b, "id", "q")
    store.finish(rid, "committed")
    base = dict(key="key", token=token)
    try:
        await asyncio.sleep(0)
        now += SESSION_TTL - 1
        await core.dispatch(dict(base, op="renew"))
        assert store.db.execute("SELECT expires FROM guests").fetchone()[0] == now + GUEST_TTL
        for op in ("history", "sessions", "sandbox", "watch", "files"):
            await core.dispatch(dict(base, op=op, sid=b, rid=rid, passive=True))
        assert store.reserve(owner, b, "id", "q") == (rid, False)
        with pytest.raises(HandlerError):
            await core.dispatch(dict(base, op="files", sid=b, path="../"))
        await core.dispatch(dict(base, op="open", sid=a))
        now += 1
        assert [s["sid"] for s in store.sessions(owner)] == [a]
        for op in ("open", "history", "watch", "files"):
            with pytest.raises(HandlerError, match="SESSION_EXPIRED"):
                await core.dispatch(dict(base, op=op, sid=b, rid=rid))
        with pytest.raises(HandlerError, match="NOT_FOUND"):
            await core.dispatch(dict(key="key", token=store.guest(), op="open", sid=b))
        with pytest.raises(HandlerError, match="SESSION_EXPIRED"):
            store.reserve(owner, b, "retry", "q")
        now += 100
        await core.dispatch(dict(base, op="files", sid=a, path="README.md"))
        await core.cleanup_expired()
        now += SESSION_TTL - 1
        assert store.history(owner, a) == [] and not (tmp_path / "workspaces" / b).exists()
        now += 1
        assert store.sessions(owner) == []
    finally:
        await core.close()


# 功能：过期检查不能中断运行或审批，审批通过和轮次结束分别续期
# 设计：冻结时间后把运行推过会话截止线，随后提交工具决定并验证结束时刻
async def test_running_and_approval(tmp_path: Path) -> None:
    now = 0.0
    core = DemoCore(
        tmp_path, "key", runtime=mock_model(0), clock=lambda: now, timeout=2 * SESSION_TTL
    )
    store = core.store
    token = store.guest()
    owner = store.owner(token)
    sid = store.create(owner)
    base = dict(key="key", token=token, sid=sid)
    try:
        now = 100
        rid = await start(core, base, "id")
        item = await pending(core, base, rid)
        assert store.sessions(owner)[0]["updated"] == 100
        now += SESSION_TTL
        await core.cleanup_expired()
        assert store.sessions(owner)[0]["updated"] == 100
        await decide(core, base, rid, item["aid"], "allow_once")
        assert store.sessions(owner)[0]["updated"] == now
        now += 12
        await asyncio.gather(core.tasks[rid], core.cleanup_expired())
        assert store.sessions(owner)[0]["updated"] == now
        assert store.check_run(owner, rid) == "committed"
        snapshot = store.sessions(owner)[0]
        later, _ = store.reserve(owner, sid, "new", "q")
        now += SESSION_TTL
        assert not store.claim((sid, owner, snapshot["updated"]))
        store.finish(later, "failed")
        assert not store.claim((sid, owner, snapshot["updated"]))
        await core.cleanup_expired()
        assert store.sessions(owner)[0]["updated"] == now
    finally:
        await core.close()


class ManagedFleet(Fleet):
    managed = True


# 功能：失败时保留接管记录，重复和并发清理只记账一次，删除诊断、授权和依赖
# 设计：先模拟停机失败，再在工作区删除后打断，最后注入数据库回滚并检查匿名月报
async def test_retry_cleanup(tmp_path: Path) -> None:
    now = 0.0
    fleet = ManagedFleet()
    core = DemoCore(tmp_path, "key", runtime=mock_model(0), clock=lambda: now, executor=fleet)
    store = core.store
    owner = store.owner(store.guest())
    sid = store.create(owner)
    root = store.check_session(owner, sid).root
    (root / "node_modules").mkdir()
    logs = tmp_path / "sessions" / sid
    logs.mkdir(parents=True)
    (logs / "run.log").write_text("private")
    store.remember(sid, "bash", "always_allow")
    rid, _ = store.reserve(owner, sid, "id", "private")
    ledger = usage.UsageLedger(store.db, deepseek=True)
    ledger.start(rid, 1, 1, "deepseek-flash")("secret-provider-id", UsageStats(10, 20))
    ledger.start(rid, 2, 1, "deepseek-flash")
    store.finish(rid, "committed")
    month = store.db.execute("SELECT month FROM model_attempts").fetchone()[0]
    before = usage.monthly(store.db, month)
    try:
        assert core.pool
        await core.pool.acquire(sid, 10000)
        core.pool.release(sid)
        now += SESSION_TTL
        fleet.fail = True
        await core.cleanup_expired()
        assert fleet.live and root.exists() and logs.exists()
        fleet.fail = False
        original = shutil.rmtree

        # 在文件删除一半时模拟权限故障
        def partial(path: Path) -> None:
            if path == logs:
                raise PermissionError()
            original(path)

        with patch("mini_claude.web.workspace.shutil.rmtree", side_effect=partial):
            await core.cleanup_expired()
        assert not fleet.live and not root.exists() and logs.exists()
        store.db.execute("""CREATE TEMP TRIGGER interrupt BEFORE DELETE ON runs
                           BEGIN SELECT RAISE(ABORT,'retry'); END""")
        await core.cleanup_expired()
        assert usage.monthly(store.db, month) == before
        assert not logs.exists() and store.sessions(owner) == []
        store.db.execute("DROP TRIGGER interrupt")
        await asyncio.gather(core.cleanup_expired(), core.cleanup_expired())
        assert len(fleet.stops) == 1
        for table in ("sessions", "events", "runs", "session_rules", "model_attempts"):
            assert not store.db.execute("SELECT 1 FROM " + table).fetchone()
        assert usage.monthly(store.db, month) == before
        row = tuple(store.db.execute("SELECT * FROM retired_months").fetchone())
        assert row[0] == month and all(isinstance(n, int) for n in row[1:])
        other = store.create(owner)
        run, _ = store.reserve(owner, other, "id", "another")
        ledger.start(run, 1, 1, "unknown")(None, UsageStats(10, 10))
        store.finish(run, "failed")
        total = usage.monthly(store.db, month)
        assert total["unpriced"] == 1 and total["estimated_cny"] == before["estimated_cny"]
        now += SESSION_TTL
        await core.cleanup_expired()
        assert usage.monthly(store.db, month) == total
    finally:
        await core.close()


# 功能：过期历史返回明确状态，过期凭证不能靠心跳换取新身份
# 设计：从真实网关访问两个接口，在数据库调整最后活动时间验证被动请求
def test_gateway_expiration(tmp_path: Path, free_port: int) -> None:
    with gateway(tmp_path, free_port) as client:
        assert client.post("/api/guest?renew=true").status_code == 401
        assert f"Max-Age={GUEST_TTL}" in client.post("/api/guest").headers["set-cookie"]
        url = "/api/sessions/" + client.post("/api/sessions").json()["session_id"]
        assert client.post(url + "/open").is_success
        db = sqlite3.connect(tmp_path / "demo.sqlite3")
        with db:
            db.execute("UPDATE sessions SET updated=0")
        assert client.get(url).status_code == 410
        assert client.post(url + "/open").status_code == 410
        assert client.get("/api/sessions").json()["sessions"] == []
        db.close()
