from __future__ import annotations

import asyncio
import json
import os
import secrets
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from deploy.sandbox_service import Broker, Limits
from pydantic import ValidationError
from tests.web.test_write import OneOperation, decide, pending, start

from mini_claude.web.core import DemoCore
from mini_claude.web.demo import DemoRead
from mini_claude.web.model import RuntimeModel
from mini_claude.web.sandbox import Bash, BashParams, SandboxClient, reconcile, snapshot
from mini_claude.web.workspace import EMBER, Workspace

docker = pytest.mark.skipif(
    os.getenv("MINI_TEST_SANDBOX") != "1", reason="需要预构建的隔离测试镜像"
)


# 功能：拒绝越权字段、误导命令和不可安全导入的文件树
# 设计：直接向协议两端提交伪造请求并核对写回失败时保留原文件
async def test_untrusted_job(tmp_path: Path) -> None:
    for params in (
        {"mount": "/"},
        {"timeout": 121},
        {"runtime": "runc"},
        {"command": "echo \u202eX"},
    ):
        with pytest.raises(ValidationError):
            BashParams.model_validate({"command": "ls", **params})
    with pytest.raises(ValueError):
        await Broker(Limits()).run(dict(command="ls", timeout=10, files={}, mount="/"))
    project = Workspace(tmp_path, "a" * 32, "ember")
    with project.provision():
        before = snapshot(project)
        for bad in ("../other", "/file", "a/./x", "C:/x", "x\\y", ".env", "README.md/child"):
            with pytest.raises((OSError, ValueError)):
                reconcile(project, before, {**before, bad: ""})
            assert snapshot(project) == before
        (project.root / "README.md").write_text("new")
        with pytest.raises(ValueError, match="workspace changed"):
            reconcile(project, before, {})
        assert project.view("README.md")["content"] == "new"
        outside = tmp_path / "outside"
        outside.write_text("untouched")
        (project.root / "alias").hardlink_to(outside)
        with pytest.raises(ValueError):
            snapshot(project)


# 功能：执行服务缺失、丢失回执和同步失败均不重试、不在本机运行命令
# 设计：用真实运行循环消费断线与无效快照，核对调用次数、终态事件和文件内容
async def test_fail_closed(tmp_path: Path) -> None:
    op = OneOperation("bash", {"command": "printf test > marker"})
    broker = AsyncMock()
    core = DemoCore(tmp_path, "key", runtime=RuntimeModel(op, "mock", "mock"), executor=broker)
    token = core.store.guest()
    owner = core.store.owner(token)
    sid = core.store.create(owner)
    base = dict(key="key", token=token, sid=sid)
    project = core.store.check_session(owner, sid)
    try:
        assert (await Bash(project, None).invoke(op.params)).error_type == "unavailable"
        core.store.remember(sid, "bash", "always_allow")
        broker.run.side_effect = [
            ConnectionResetError(),
            {
                "exit_code": 0,
                "elapsed_ms": 1,
                "files": {"../marker": ""},
                "output": "",
                "timeout": False,
                "truncated": False,
            },
        ]
        for reason in ("unknown_result", "sync_failed"):
            rid = await start(core, base, reason)
            await core.tasks[rid]
            assert [
                e["data"]["error_class"]
                for e in core.store.batch(rid, 0)
                if e["type"] == "tool.call_failed"
            ] == [reason]
        assert broker.run.await_count == 2
        op.params = {"command": "echo secret=mock-value"}
        rid = await start(core, base, "sensitive")
        await core.tasks[rid]
        assert broker.run.await_count == 2
        trace = json.dumps(core.store.batch(rid, 0))
        assert "mock-value" not in trace and "sensitive_review" in trace
        assert project.view("README.md")["content"] == EMBER["README.md"]
    finally:
        await core.close()


# 功能：执行服务和客户端按单帧协议交换大于默认行长度的快照
# 设计：仅在测试中用临时本地回环连接替代 Unix 连接，复用实际收发逻辑
async def test_service_frame() -> None:
    from deploy.sandbox_service import FRAME

    broker = Broker(Limits())
    job = dict(command="echo hello", files={"text": "A" * 70000}, timeout=10)
    result = dict(output="hello", files=job["files"])
    server = await asyncio.start_server(broker.serve, "127.0.0.1", 0, limit=FRAME)
    async with server:
        address = server.sockets[0].getsockname()
        pair = await asyncio.open_connection(*address, limit=FRAME)
        with (
            patch.object(broker, "run", return_value=result) as run,
            patch("mini_claude.web.sandbox.sys"),
            patch.object(
                asyncio, "open_unix_connection", AsyncMock(return_value=pair), create=True
            ),
        ):
            assert await SandboxClient("test").run(job) == result
            run.assert_awaited_once_with(job)


@docker
# 功能：命令与文件权限独立，批准后真实执行并同步当前项目，非零退出也保留输出
# 设计：两个同名副本分别验证拒绝、会话批准、后续读取、截断和退出状态
async def test_approved_bash(tmp_path: Path) -> None:
    command = "printf 'formatted\\n' > README.md\ncat README.md"
    op = OneOperation("bash", {"command": command, "timeout": 8})
    core = DemoCore(
        tmp_path,
        "key",
        runtime=RuntimeModel(op, "mock", "mock"),
        executor=Broker(Limits(output_bytes=128)),
    )
    token = core.store.guest()
    owner = core.store.owner(token)
    sid = core.store.create(owner)
    base = dict(key="key", token=token, sid=sid)
    project = core.store.check_session(owner, sid)
    other = core.store.check_session(owner, core.store.create(owner))
    (other.root / "private").write_text("other")
    try:
        core.store.remember(sid, "write_file", "always_deny")
        for choice in ("deny_once", "always_allow"):
            rid = await start(core, base, choice)
            card = await pending(core, base, rid)
            assert card["command"] == command and card["path"] == "." and card["timeout"] == 8
            assert "删除" in card["scope"]
            await decide(core, base, rid, card["aid"], choice)
            await core.tasks[rid]
            expected = EMBER["README.md"] if choice == "deny_once" else "formatted\n"
            assert (await core.dispatch(dict(base, op="files", path="README.md")))[
                "content"
            ] == expected
            assert (await DemoRead(project).invoke({"path": "README.md"})).content == expected
            assert other.view("README.md")["content"] == EMBER["README.md"]
        result = next(
            e["data"] for e in core.store.batch(rid, 0) if e["type"] == "tool.call_finished"
        )
        assert result["exit_code"] == 0 and result["changed"] == ["README.md"]
        assert result["result"] == "formatted\n" and not result["truncated"]
        op.params = {
            "command": "test ! -e private || exit 9; printf '%s=fake-value\\n' secret; "
            "printf '%200s' x; exit 7"
        }
        rid = await start(core, base, "nonzero")
        await core.tasks[rid]
        result = next(
            e["data"] for e in core.store.batch(rid, 0) if e["type"] == "tool.call_failed"
        )
        assert result["exit_code"] == 7 and result["truncated"] and result["elapsed_ms"] >= 0
        assert "fake-value" not in result["result"] and "凭证已隐藏" in result["result"]
    finally:
        await core.close()


@docker
# 功能：验证实际运行身份、断网、最小环境、只读根和资源上限
# 设计：在临时容器里检查内核报告的配额并实际触发临时磁盘超限
async def test_limits_and_isolation() -> None:
    command = """python - <<'PY'
import errno, os
from pathlib import Path
assert os.getuid()==10001 and os.getcwd()=='/work'
assert os.statvfs('/').f_flag & os.ST_RDONLY
assert not Path('/var/run/docker.sock').exists() and not Path('/run/secrets').exists()
assert not any('TOKEN' in k or 'KEY' in k for k in os.environ)
assert os.listdir('/sys/class/net')==['lo']
cg=Path('/sys/fs/cgroup')
assert int((cg/'memory.max').read_text())==256*1024**2
assert int((cg/'pids.max').read_text())==32
quota,period=map(int,(cg/'cpu.max').read_text().split())
assert quota/period==0.5
try:
    Path('/tmp/quota').write_bytes(b'x'*(2*1024*1024))
except OSError as e:
    assert e.errno==errno.ENOSPC
else:
    raise AssertionError('tmpfs')
print('limits OK')
PY"""
    result = await Broker(Limits(cpus=0.5, memory_mb=256, pids=32, tmp_mb=1)).run(
        dict(command=command, files={}, timeout=10)
    )
    assert result["exit_code"] == 0 and result["output"] == "limits OK\n", result


# 按测试生成的唯一名称核对容器是否存活
async def running(name: str) -> bool:
    process = await asyncio.create_subprocess_exec(
        "docker",
        "ps",
        "--filter",
        "name=" + name,
        "--format",
        "{{.Names}}",
        stdout=asyncio.subprocess.PIPE,
    )
    data, _ = await process.communicate()
    assert process.returncode == 0
    return name in data.decode().splitlines()


@docker
@pytest.mark.parametrize("cancel", [False, True])
# 功能：超时或上层取消后，后台子进程随命令容器销毁，临时修改不写回
# 设计：等待带后台进程的专用测试容器，按其随机名称向 Docker 核对清理结果
async def test_cleanup(tmp_path: Path, cancel: bool) -> None:
    project = Workspace(tmp_path, "b" * 32, "blank")
    suffix = secrets.token_hex(16)
    name = "mini-job-" + suffix
    with (
        project.provision(),
        patch("deploy.sandbox_service.secrets.token_hex", return_value=suffix),
    ):
        tool = Bash(project, Broker(Limits()))
        task = asyncio.create_task(
            tool.invoke(
                {"command": "echo test > scratch; sleep 20 & wait", "timeout": 15 if cancel else 1}
            )
        )
        if cancel:
            async with asyncio.timeout(10):
                while not await running(name):
                    await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            assert result.error_type == "command_timeout"
            assert json.loads(result.content)["exit_code"] == 124
        assert not await running(name)
        assert snapshot(project) == {}
