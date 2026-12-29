from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from deploy.sandbox_service import Broker, Limits
from tests.web.test_sandbox import docker
from tests.web.test_write import OneOperation, start

from mini_claude.core.bus.envelope import HandlerError
from mini_claude.web.core import DemoCore
from mini_claude.web.model import RuntimeModel
from mini_claude.web.quota import Quota, usage
from mini_claude.web.store import DemoStore
from mini_claude.web.workspace import Workspace
from mini_claude.web.write import WriteFile

BLOCK = 4096


# 经完整提案和版本检查提交定长文件
async def write(project: Workspace, name: str, size: int):
    writer = WriteFile(project)
    params = dict(path=name, content="x" * size)
    writer.prepare(params)
    writer.approved = True
    return await writer.invoke(params)


# 功能：默认额度、模板回滚与净增长控制在同一存储层生效
# 设计：缩小配置，逐个填满两层容量，确认失败写入不替换原内容
async def test_templates_and_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert Quota() == Quota(1024**3, 10 * 1024**3)
    monkeypatch.setenv("MINI_WORKSPACE_BYTES", str(2 * BLOCK))
    monkeypatch.setenv("MINI_SITE_BYTES", str(3 * BLOCK))
    store = DemoStore(tmp_path)
    owner = store.owner(store.guest())
    try:
        a, b = [store.check_session(owner, store.create(owner, "blank")) for _ in range(2)]
        assert usage(a.root) == usage(b.root) == 0
        assert not (await write(a, "app.py", BLOCK)).is_error
        assert (await write(a, "app.py", 3 * BLOCK)).error_type == "workspace_quota"
        assert a.view("app.py")["size"] == BLOCK
        assert not (await write(b, "bundle", 2 * BLOCK)).is_error
        assert (await write(a, "extra", 1)).error_type == "site_quota"
        with pytest.raises(HandlerError, match="SITE_QUOTA"):
            store.create(owner, "cart")
        assert len(list(a.root.parent.iterdir())) == len(store.sessions(owner)) == 2
        assert not (await write(a, "app.py", BLOCK)).is_error
        (b.root / "bundle").unlink()
        assert not (await write(a, "extra", BLOCK)).is_error
    finally:
        store.db.close()


class Concurrent:
    # 确保两条命令都收到最后一块可用空间，再同时回传各自的文件
    def __init__(self) -> None:
        self.barrier = asyncio.Barrier(2)

    # 两条命令的临时副本均成功，正式提交必须串行复核总量
    async def run(self, job: dict[str, Any]) -> dict[str, Any]:
        import base64

        await self.barrier.wait()
        return dict(
            exit_code=0,
            timeout=False,
            truncated=False,
            elapsed_ms=5,
            output="done",
            files={"built": base64.b64encode(b"x" * BLOCK).decode()},
        )


# 功能：并发构建不会将全站剩余空间重复分配，失败仍写入历史
# 设计：通过屏障控制两笔事务的顺序，断言一笔成功且另一笔收到明确的全站错误
async def test_parallel_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINI_WEB_MAX_CONCURRENT_RUNS", "2")
    core = DemoCore(
        tmp_path,
        "key",
        runtime=RuntimeModel(OneOperation("bash", {"command": "build"}), "test", "mock"),
        executor=Concurrent(),
    )
    core.store.quota = Quota(4 * BLOCK, BLOCK)
    token = core.store.guest()
    owner = core.store.owner(token)
    try:
        ids = []
        for n in range(2):
            sid = core.store.create(owner, "blank")
            core.store.remember(sid, "bash", "always_allow")
            ids.append(await start(core, dict(key="key", token=token, sid=sid), str(n)))
        await asyncio.wait_for(asyncio.gather(*(core.tasks[rid] for rid in ids)), 5)
        events = [event for rid in ids for event in core.store.batch(rid, 0)]
        assert sum(e["type"] == "tool.call_finished" for e in events) == 1
        failed = next(e["data"] for e in events if e["type"] == "tool.call_failed")
        assert failed["error_class"] == "site_quota" and "全站" in failed["notice"]
        assert usage(tmp_path / "workspaces") == BLOCK
    finally:
        await core.close()


@docker
# 功能：内核拒绝超限构建，停机不释放磁盘额度，删除后可以重新构建
# 设计：以两个会话共用三个块，分别触发工作区与全站上限，比较实际退出与回写结果
async def test_kernel_limits(tmp_path: Path) -> None:
    core = DemoCore(
        tmp_path,
        "key",
        runtime=RuntimeModel(OneOperation("bash", {}), "test", "mock"),
        executor=Broker(Limits()),
    )
    core.store.quota = Quota(2 * BLOCK, 3 * BLOCK)
    owner = core.store.owner(core.store.guest())
    a, b = [core.store.check_session(owner, core.store.create(owner, "blank")) for _ in range(2)]
    assert core.pool

    # 按会话持有实例，调用与真实审批后完全相同的工具
    async def command(project: Workspace, cmd: str):
        from mini_claude.web.sandbox import Bash

        sid = project.root.name
        assert core.pool
        core.pool.pin(sid)
        try:
            return await Bash(project, core.pool.bind(sid)).invoke(dict(command=cmd))
        finally:
            core.pool.release(sid)

    try:
        build = "mkdir -p dist && dd if=/dev/zero of=dist/bundle bs=4096 count="
        failed = await command(a, build + "3")
        assert (
            failed.error_type == "workspace_quota" and json.loads(failed.content)["exit_code"] != 0
        ), failed
        assert not (a.root / "dist").exists()
        assert not (await command(a, build + "2")).is_error
        await core.pool.close()
        assert usage(a.root) == 2 * BLOCK
        assert (await command(b, build + "2")).error_type == "site_quota"
        assert a.view("dist/bundle")["size"] == 2 * BLOCK
        assert not (await command(a, "rm dist/bundle")).is_error
        assert not (await command(b, build + "2")).is_error
        assert b.view("dist/bundle")["size"] == 2 * BLOCK
    finally:
        await core.close()


@docker
# 功能：超过原快照上限的构建产物可分片持久化并在新实例中使用
# 设计：写入三兆字节的二进制文件，停止后逐字节核对并验证未变动文件不重复回写
async def test_chunked_build(tmp_path: Path) -> None:
    from mini_claude.web.lifecycle import SandboxPool
    from mini_claude.web.sandbox import Bash

    project = Workspace(tmp_path, "b" * 32, "blank", Quota(4 * 1024**2, 10 * 1024**2))
    pool = SandboxPool(Broker(Limits()), 1)
    with project.provision():
        for command in (
            "python -c \"open('bundle','wb').write(b'ab'*1572864)\"",
            "python -c \"assert open('bundle','rb').read()==b'ab'*1572864\"",
        ):
            pool.pin("a")
            try:
                result = await Bash(project, pool.bind("a")).invoke({"command": command})
                assert not result.is_error, result
                assert project.view("bundle")["size"] == 3 * 1024**2
            finally:
                pool.release("a")
                await pool.close()
