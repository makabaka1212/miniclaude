from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import ssl
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from deploy import packages
from deploy.packages import Denied, Package, Registry
from deploy.sandbox_service import Broker, Limits
from tests.web.test_sandbox import docker

from mini_claude.web.lifecycle import SandboxPool
from mini_claude.web.quota import Quota
from mini_claude.web.sandbox import Bash, snapshot
from mini_claude.web.workspace import Workspace


# 创建完全独立的测试 wheel，不依赖本地缓存或公网服务
def wheel() -> bytes:
    out = io.BytesIO()
    folder = "miniprobe-1.0.0.dist-info/"
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("miniprobe.py", "value=42\n")
        archive.writestr(
            folder + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        )
        archive.writestr(
            folder + "METADATA", "Metadata-Version: 2.1\nName: miniprobe\nVersion: 1.0.0\n"
        )
        archive.writestr(
            folder + "RECORD",
            "".join(name + ",,\n" for name in [*archive.namelist(), folder + "RECORD"]),
        )
    return out.getvalue()


# 生成含安装钩子的测试制品，若钩子被执行则安装直接失败
def node_archive() -> bytes:
    out = io.BytesIO()
    manifest = {
        "name": "miniprobenode",
        "version": "1.0.0",
        "main": "index.js",
        "scripts": {"install": 'node -e "process.exit(9)"'},
    }
    with tarfile.open(mode="w:gz", fileobj=out) as archive:
        for name, data in {
            "package.json": json.dumps(manifest).encode(),
            "index.js": b"module.exports=43;\n",
        }.items():
            entry = tarfile.TarInfo("package/" + name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    return out.getvalue()


class TestSource(Registry):
    __test__ = False

    # 使用仅存在于本测试的受控目录，保留实际来源解析、限额和摘要校验
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.data = {
            "miniprobe": wheel(),
            "miniprobenode": node_archive(),
            "broken": b"invalid wheel",
        }
        self.calls: list[str] = []
        self.online = True
        catalog = []
        for name, content in self.data.items():
            manager = "npm" if name == "miniprobenode" else "pip"
            ext = ".tgz" if manager == "npm" else "-py3-none-any.whl"
            catalog.append(
                Package(
                    manager,
                    name,
                    "1.0.0",
                    "/" + name + "-1.0.0" + ext,
                    hashlib.sha256(content).hexdigest(),
                )
            )
        monkeypatch.setattr(packages, "CATALOG", tuple(catalog))

    # 只替换网络传输，记录每次访问以验证停机恢复不发生下载
    async def fetch(self, package: Package) -> bytes:
        self.calls.append(package.name)
        if not self.online:
            raise OSError
        return self.data[package.name]


# 功能：安装器拒绝直接地址、未准入版本、私有源、命令拼接、错误摘要及过期请求
# 设计：断言违规请求不触及传输层，伪造制品及超时均不会交付容器
async def test_source_policy() -> None:
    source = Registry()
    with patch.object(source, "fetch", new_callable=AsyncMock) as fetch:
        for command in (
            "pip install https://example.test/file.whl",
            "npm i git+https://example.test/x",
            "npm install --registry=http://127.0.0.1 dayjs",
            "pip install six==0",
            "pip install six && echo other",
            "npm install file:./archive",
            "pip install --index-url http://169.254.169.254/ six",
        ):
            with pytest.raises(Denied):
                await source.prepare(command, 3)
        assert not fetch.called
        fetch.return_value = b"wrong"
        with pytest.raises(ValueError):
            await source.prepare("pip install six", 1)
        fetch.side_effect = TimeoutError()
        with pytest.raises(TimeoutError):
            await source.prepare("npm i dayjs", 1)
    for ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254"):
        with (
            patch.object(
                asyncio.get_running_loop(), "getaddrinfo", return_value=[(0, 0, 0, 0, (ip, 443))]
            ),
            patch.object(asyncio, "open_connection") as connect,
        ):
            with pytest.raises(Denied):
                await source.prepare("python -m pip install six", 1)
            assert not connect.called


# 功能：只读制品下载遇到传输中断时切换已核验地址，证书异常或内容不符时直接拒绝
# 设计：模拟重复解析、首地址超时和次地址成功，并逐个验证不可重试的失败路径
async def test_registry_interruption(monkeypatch: pytest.MonkeyPatch) -> None:
    content = b"fixture"
    pkg = Package("npm", "fixture", "1.0.0", "/fixture.tgz", hashlib.sha256(content).hexdigest())
    monkeypatch.setattr(packages, "CATALOG", (pkg,))
    source = Registry()
    addresses = [(0, 0, 0, 0, (ip, 443)) for ip in ("1.1.1.1", "1.1.1.1", "8.8.8.8")]
    with (
        patch.object(asyncio.get_running_loop(), "getaddrinfo", return_value=addresses),
        patch.object(source, "download", new_callable=AsyncMock) as download,
    ):
        download.side_effect = [TimeoutError(), content]
        assert (await source.prepare("npm i fixture", 12))["digest"] == pkg.digest
        assert [call.args[1] for call in download.await_args_list] == ["1.1.1.1", "8.8.8.8"]
        for bad, expected in (
            (ssl.SSLCertVerificationError(), ssl.SSLError),
            (ValueError("bad header"), ValueError),
            (b"tampered", ValueError),
        ):
            download.reset_mock()
            download.side_effect = [bad, content]
            with pytest.raises(expected):
                await source.prepare("npm i fixture", 12)
            assert download.await_count == 1


# 功能：只接收成功、长度确定且不超限的下载
# 设计：向真实帧解析函数注入重定向、伪造长度和超限响应，无需连接外部服务器
async def test_source_response() -> None:
    for raw in (
        "302 Found\r\nLocation: https://example.test/\r\nContent-Length: 1",
        "200 OK\r\nContent-Length: 99999999",
        "200 OK\r\nContent-Length: 1\r\nContent-Length: 2",
        "200 OK\r\nTransfer-Encoding: chunked",
    ):
        reader = asyncio.StreamReader()
        reader.feed_data(f"HTTP/1.1 {raw}\r\n\r\nx".encode())
        reader.feed_eof()
        with pytest.raises(ValueError):
            await packages.body(reader)


@docker
# 功能：受控依赖离线安装、隔离、停机重启、安装失败和下载失败均遵守项目边界
# 设计：只替换制品下载端，在真实容器调用 pip、npm 和解释器，核对项目锁、导入输出与下载次数
async def test_offline_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = TestSource(monkeypatch)
    pool = SandboxPool(Broker(Limits(), registry=source), 1)
    a, b = (Workspace(tmp_path, ch * 32, "blank") for ch in ("a", "b"))

    # 共享单实例容量使切换项目必然停止旧实例
    async def execute(project: Workspace, command: str):
        sid = project.root.name
        pool.pin(sid)
        try:
            return await Bash(project, pool.bind(sid)).invoke({"command": command})
        finally:
            pool.release(sid)

    with a.provision(), b.provision():
        try:
            for cmd in ("pip install miniprobe==1.0.0", "npm install miniprobenode@1.0.0"):
                result = await execute(a, cmd)
                assert not result.is_error, result
            assert "miniprobe==1.0.0" in a.view("requirements.lock")["content"]
            assert "node_modules/miniprobenode" in a.view("package-lock.json")["content"]
            before = snapshot(a)
            assert (await execute(a, "pip install broken")).error_type == "install_failed"
            assert (
                await execute(a, "npm install https://example.test/test")
            ).error_type == "source_denied"
            source.online = False
            assert (await execute(a, "pip install miniprobe")).error_type == "source_failed"
            assert snapshot(a) == before
            count = len(source.calls)
            other = await execute(
                b, "test ! -e node_modules && test ! -e python_packages && echo isolated > own"
            )
            assert not other.is_error
            assert snapshot(a) == before
            result = await execute(
                a,
                "python -c 'import miniprobe;print(miniprobe.value)' && node -p \"require('miniprobenode')\"",
            )
            assert not result.is_error and json.loads(result.content)["output"] == "42\n43\n", (
                result
            )
            assert len(source.calls) == count
            assert snapshot(a) == before and not (a.root / "own").exists()
            source.online = True
            b.quota = Quota(8192, 1024**3)
            failed = await execute(b, "pip install miniprobe")
            assert failed.is_error and failed.error_type == "workspace_quota", failed
            assert not (b.root / "requirements.lock").exists()
            assert b.view("own")["content"] == "isolated\n"
        finally:
            await pool.close()


@docker
@pytest.mark.skipif(os.getenv("MINI_TEST_REGISTRY") != "1", reason="仅在显式启用时访问固定官方制品")
# 功能：核验真实目录的全部制品、锁文件和跨实例导入
# 设计：不替换下载器或包管理器，销毁实例后重新加载两种生态的四个包
async def test_public_catalog(tmp_path: Path) -> None:
    pool = SandboxPool(Broker(Limits()), 1)
    project = Workspace(tmp_path, "a" * 32, "blank")
    with project.provision():
        tool = Bash(project, pool.bind("test"))
        try:
            pool.pin("test")
            for pkg in packages.CATALOG:
                result = await tool.invoke({"command": pkg.manager + " install " + pkg.name})
                assert not result.is_error, result
            pool.release("test")
            await pool.close()
            pool.pin("test")
            cmd = """python -c 'import six,idna;print(six.__version__,idna.__version__)' && node -p "require('is-number')(42) && require('dayjs/package.json').version" """
            result = await tool.invoke({"command": cmd})
            assert (
                not result.is_error
                and json.loads(result.content)["output"] == "1.17.0 3.10\n1.11.13\n"
            ), result
        finally:
            pool.release("test")
            await pool.close()
