"""由部署方维护制品目录。只下载已核准的文件，不接收来自沙箱的地址。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import re
import socket
import ssl
from dataclasses import dataclass

LIMIT = 2 * 1024 * 1024


@dataclass(frozen=True)
class Package:
    manager: str
    name: str
    version: str
    path: str
    digest: str

    @property
    # 根据包管理器选择唯一的官方制品主机
    def host(self) -> str:
        return {"pip": "files.pythonhosted.org", "npm": "registry.npmjs.org"}[self.manager]


CATALOG = (
    Package(
        "pip",
        "six",
        "1.17.0",
        "/packages/b7/ce/149a00dd41f10bc29e5921b496af8b574d8413afcd5e30dfa0ed46c2cc5e/"
        "six-1.17.0-py2.py3-none-any.whl",
        "4721f391ed90541fddacab5acf947aa0d3dc7d27b2e1e8eda2be8970586c3274",
    ),
    Package(
        "pip",
        "idna",
        "3.10",
        "/packages/76/c6/c88e154df9c4e1a2a66ccf0005a88dfb2650c1dffb6f5ce603dfbd452ce3/"
        "idna-3.10-py3-none-any.whl",
        "946d195a0d259cbba61165e88e65941f16e9b36ea6ddb97f00452bae8b1287d3",
    ),
    Package(
        "npm",
        "is-number",
        "7.0.0",
        "/is-number/-/is-number-7.0.0.tgz",
        "7b75c1057198cf97696909a9bee176c9c5e9bcb5b03bf3ecef2f484defadd51e",
    ),
    Package(
        "npm",
        "dayjs",
        "1.11.13",
        "/dayjs/-/dayjs-1.11.13.tgz",
        "be0396c0f91583421b68f9a034227fb552eb87d93e59add775d533a65f70e47e",
    ),
)


class Denied(ValueError):
    pass


# 只接受独立的、可逐字审阅的安装命令，任意 Bash 组合命令都无法开启网络
def select(command: str) -> Package | None:
    match = re.match(
        r"(?:(?:python3?\s+-m\s+)?pip3?\s+install|npm\s+(?:install|i|add))\b", command.strip()
    )
    if not match:
        return None
    manager = "npm" if match.group().startswith("npm") else "pip"
    spec = command.strip()[match.end() :].strip()
    for package in CATALOG:
        version = ("==" if manager == "pip" else "@") + package.version
        if manager == package.manager and spec in (package.name, package.name + version):
            return package
    raise Denied


# 只接受已知长度的成功响应，拒绝所有重定向、压缩传输和非预期大小
async def body(reader: asyncio.StreamReader) -> bytes:
    header = await reader.readuntil(b"\r\n\r\n")
    lines = header.lower().split(b"\r\n")
    if len(header) > 16384 or not re.fullmatch(rb"http/1\.[01] 200(?: .*|)", lines[0]):
        raise ValueError("registry response")
    sizes = []
    for line in lines[1:]:
        field, _, value = line.partition(b":")
        if field in (b"transfer-encoding", b"content-encoding", b"location"):
            raise ValueError("registry transport")
        if field == b"content-length":
            sizes.append(int(value.strip()))
    if len(sizes) != 1 or not 0 < sizes[0] <= LIMIT:
        raise ValueError("artifact size")
    return await reader.readexactly(sizes[0])


class Registry:
    # 核对全部解析结果，直接连接已验证的公网地址，TLS 仍校验原始域名
    async def fetch(self, package: Package) -> bytes:
        host = package.host
        addresses = await asyncio.get_running_loop().getaddrinfo(
            host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM
        )
        ips = [ipaddress.ip_address(row[4][0]) for row in addresses]
        if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
            raise Denied
        candidates = list(dict.fromkeys(map(str, ips)))[:3]
        for address in candidates[:-1]:
            try:
                async with asyncio.timeout(4):
                    return await self.download(package, address)
            except ssl.SSLError:
                raise
            except (OSError, asyncio.IncompleteReadError):
                continue
        return await self.download(package, candidates[-1])

    # 仅在命令下发前对已验证的地址发起只读下载，所有尝试共用外层截止时间
    async def download(self, package: Package, address: str) -> bytes:
        host = package.host
        reader, writer = await asyncio.open_connection(
            address, 443, ssl=ssl.create_default_context(), server_hostname=host, limit=16384
        )
        try:
            writer.write(
                (
                    f"GET {package.path} HTTP/1.1\r\nHost: {host}\r\n"
                    "User-Agent: MiniClaude/1\r\nAccept-Encoding: identity\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
            )
            await writer.drain()
            return await body(reader)
        finally:
            writer.close()

    # 下载严格限时，校验大小和固定摘要，执行服务从不解包或运行外部制品
    async def prepare(self, command: str, timeout: int) -> dict[str, str] | None:
        package = select(command)
        if not package:
            return None
        async with asyncio.timeout(min(12, timeout)):
            data = await self.fetch(package)
        if not 0 < len(data) <= LIMIT or hashlib.sha256(data).hexdigest() != package.digest:
            raise ValueError("artifact mismatch")
        return dict(
            manager=package.manager,
            name=package.name,
            version=package.version,
            filename=package.path.split("/")[-1],
            digest=package.digest,
            data=base64.b64encode(data).decode("ascii"),
        )
